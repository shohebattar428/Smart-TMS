import json
import uuid
from decimal import Decimal
import razorpay
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from accounts.models import ActivityLog, User
from bookings.models import Booking
from finance.models import (
    Invoice,
    Payment,
    RazorpayTransaction,
    RazorpayWebhookLog,
    record_customer_payment_atomic,
)
from notifications.models import Notification
from notifications.services import notify_org_staff, notify_user


def is_razorpay_configured():
    return bool(getattr(settings, 'RAZORPAY_KEY_ID', '') and getattr(settings, 'RAZORPAY_KEY_SECRET', ''))


def is_webhook_configured():
    return bool(getattr(settings, 'RAZORPAY_WEBHOOK_SECRET', ''))


def get_razorpay_client():
    if not is_razorpay_configured():
        raise RuntimeError('Razorpay credentials are not configured in settings.')
    return razorpay.Client(auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET))


def decimal_to_paise(amount: Decimal) -> int:
    """Convert a Decimal INR amount into integer paise without floating-point arithmetic."""
    if amount is None or amount <= Decimal('0.00'):
        raise ValueError('Payment amount must be greater than zero.')
    scaled = amount * Decimal('100')
    if scaled != scaled.to_integral_value():
        raise ValueError('Payment amount cannot have more than two decimal places.')
    paise = int(scaled)
    if paise < 100:
        raise ValueError('Minimum online Razorpay payment amount is Rs.1.00.')
    return paise


def _sanitize_webhook_payload(payload_dict):
    """Extract only safe non-sensitive gateway fields for audit storage."""
    event = payload_dict.get('event', '')
    p_entity = (payload_dict.get('payload') or {}).get('payment', {}).get('entity') or {}
    o_entity = (payload_dict.get('payload') or {}).get('order', {}).get('entity') or {}
    return {
        'event': event,
        'order_id': p_entity.get('order_id') or o_entity.get('id') or '',
        'payment_id': p_entity.get('id') or '',
        'status': p_entity.get('status') or o_entity.get('status') or '',
        'method': p_entity.get('method') or '',
        'amount': p_entity.get('amount') or o_entity.get('amount') or 0,
        'currency': p_entity.get('currency') or o_entity.get('currency') or '',
        'error_code': p_entity.get('error_code') or '',
        'error_description': p_entity.get('error_description') or '',
    }


def create_razorpay_order_for_target(*, user, customer, invoice=None, booking=None, amount: Decimal, notes=''):
    """
    Validate target outstanding balance under DB row lock, create a Razorpay order
    via the official SDK, and persist a local RazorpayTransaction in CREATED state.
    """
    if invoice is None and booking is None:
        raise ValueError('An invoice or booking must be specified for payment.')
    if not is_razorpay_configured():
        raise RuntimeError('Razorpay online payments are currently unavailable (gateway not configured).')

    amount = amount.quantize(Decimal('0.01'))
    amount_paise = decimal_to_paise(amount)
    currency = getattr(settings, 'RAZORPAY_CURRENCY', 'INR') or 'INR'

    with transaction.atomic():
        locked_invoice = None
        locked_booking = None

        if invoice is not None:
            locked_invoice = Invoice.objects.select_for_update().get(pk=invoice.pk, customer=customer)
            if locked_invoice.status == Invoice.Status.CANCELLED:
                raise ValueError('Cannot pay a cancelled invoice.')
            if locked_invoice.pending_amount <= Decimal('0.00'):
                raise ValueError('This invoice is already fully paid.')
            if amount > locked_invoice.pending_amount:
                raise ValueError(
                    f'Amount Rs.{amount} exceeds pending invoice balance Rs.{locked_invoice.pending_amount}.'
                )
            organization = locked_invoice.organization
            branch = locked_invoice.branch
            if locked_invoice.booking_id:
                locked_booking = Booking.objects.select_for_update().get(pk=locked_invoice.booking_id)

            if amount == locked_invoice.pending_amount and locked_invoice.paid_amount == Decimal('0.00'):
                pay_category = Payment.Category.FULL
            elif amount < locked_invoice.pending_amount:
                pay_category = Payment.Category.PARTIAL
            else:
                pay_category = Payment.Category.INVOICE_PAYMENT

            receipt_ref = f"INV{locked_invoice.pk}-{uuid.uuid4().hex[:8].upper()}"
            order_notes = {
                'target_type': 'invoice',
                'invoice_number': locked_invoice.invoice_number,
                'organization_code': organization.code,
                'customer_name': customer.name[:80],
            }
        else:
            locked_booking = Booking.objects.select_for_update().get(pk=booking.pk, customer=customer)
            if locked_booking.status == Booking.Status.CANCELLED:
                raise ValueError('Cannot pay a cancelled booking.')
            if locked_booking.remaining_balance <= Decimal('0.00'):
                raise ValueError('This booking has no remaining payable balance.')
            if amount > locked_booking.remaining_balance:
                raise ValueError(
                    f'Amount Rs.{amount} exceeds remaining booking balance Rs.{locked_booking.remaining_balance}.'
                )
            organization = locked_booking.organization
            branch = locked_booking.branch

            if amount == locked_booking.remaining_balance and locked_booking.advance_amount == Decimal('0.00'):
                pay_category = Payment.Category.FULL
            elif locked_booking.advance_amount == Decimal('0.00'):
                pay_category = Payment.Category.ADVANCE
            else:
                pay_category = Payment.Category.PARTIAL

            receipt_ref = f"BK{locked_booking.pk}-{uuid.uuid4().hex[:8].upper()}"
            order_notes = {
                'target_type': 'booking',
                'booking_id': locked_booking.booking_id,
                'organization_code': organization.code,
                'customer_name': customer.name[:80],
            }

        client = get_razorpay_client()
        order_payload = client.order.create({
            'amount': amount_paise,
            'currency': currency,
            'receipt': receipt_ref[:40],
            'payment_capture': 1,
            'notes': order_notes,
        })

        order_id = order_payload.get('id')
        if not order_id:
            raise RuntimeError('Razorpay did not return a valid order identifier.')

        rzp_tx = RazorpayTransaction.objects.create(
            organization=organization,
            branch=branch,
            customer=customer,
            booking=locked_booking,
            invoice=locked_invoice,
            razorpay_order_id=order_id,
            amount=amount,
            amount_paise=amount_paise,
            currency=currency,
            payment_category=pay_category,
            gateway_status=RazorpayTransaction.GatewayStatus.CREATED,
            receipt_ref=receipt_ref[:60],
            notes=notes or f'Online payment order for {locked_invoice.invoice_number if locked_invoice else locked_booking.booking_id}',
            initiated_by=user,
        )
        return rzp_tx


def finalize_captured_transaction(
    rzp_tx: RazorpayTransaction,
    *,
    razorpay_payment_id: str,
    razorpay_signature: str = '',
    gateway_method: str = '',
    actor_user=None,
):
    """
    Idempotently transition a RazorpayTransaction to CAPTURED, create its completed
    Payment row, and atomically synchronize Invoice & Booking balances.
    """
    with transaction.atomic():
        tx = RazorpayTransaction.objects.select_for_update().get(pk=rzp_tx.pk)

        if tx.gateway_status == RazorpayTransaction.GatewayStatus.CAPTURED and tx.payment_id:
            return tx, tx.payment, False

        existing_pay = Payment.objects.filter(
            gateway_payment_id=razorpay_payment_id,
            status=Payment.Status.COMPLETED,
        ).first()
        if existing_pay:
            tx.payment = existing_pay
            tx.razorpay_payment_id = razorpay_payment_id
            if razorpay_signature:
                tx.razorpay_signature = razorpay_signature
            if gateway_method:
                tx.gateway_method = gateway_method
            tx.gateway_status = RazorpayTransaction.GatewayStatus.CAPTURED
            tx.verified_at = tx.verified_at or timezone.now()
            tx.save()
            return tx, existing_pay, False

        method_suffix = f' via {gateway_method.upper()}' if gateway_method else ''
        payment = record_customer_payment_atomic(
            invoice=tx.invoice,
            booking=tx.booking,
            customer=tx.customer,
            organization=tx.organization,
            branch=tx.branch,
            amount=tx.amount,
            payment_date=timezone.localdate(),
            payment_method=Payment.PaymentMethod.RAZORPAY,
            payment_category=tx.payment_category,
            reference_number=razorpay_payment_id,
            gateway_order_id=tx.razorpay_order_id,
            gateway_payment_id=razorpay_payment_id,
            notes=f'Verified Razorpay payment ({tx.razorpay_order_id}{method_suffix})',
            user=actor_user or tx.initiated_by,
        )

        tx.payment = payment
        tx.razorpay_payment_id = razorpay_payment_id
        if razorpay_signature:
            tx.razorpay_signature = razorpay_signature
        if gateway_method:
            tx.gateway_method = gateway_method
        tx.gateway_status = RazorpayTransaction.GatewayStatus.CAPTURED
        tx.failure_code = ''
        tx.failure_reason = ''
        tx.verified_at = timezone.now()
        tx.save()

        target_name = tx.invoice.invoice_number if tx.invoice else (tx.booking.booking_id if tx.booking else tx.receipt_ref)
        ActivityLog.objects.create(
            user=actor_user or tx.initiated_by,
            organization=tx.organization,
            action=ActivityLog.Action.PAYMENT,
            module='finance',
            object_id=str(payment.pk),
            object_repr=str(payment),
            description=f'Razorpay payment captured: {payment.receipt_number} ({razorpay_payment_id}) Rs.{tx.amount} for {target_name}',
        )

        if tx.customer.user:
            notify_user(
                tx.customer.user,
                f'Payment Successful: {payment.receipt_number}',
                f'Your online Razorpay payment of Rs.{tx.amount} for {target_name} is confirmed.',
                category=Notification.Category.PAYMENT,
                link=f'/customer-portal/payments/{payment.pk}/receipt/',
                organization=tx.organization,
                send_email=True,
                email_context={
                    'details': [
                        ('Receipt Number', payment.receipt_number),
                        ('Amount Paid', f'Rs.{tx.amount}'),
                        ('Order ID', tx.razorpay_order_id),
                        ('Target', target_name),
                    ],
                },
            )
        notify_org_staff(
            tx.organization,
            f'Online Payment Captured: {payment.receipt_number}',
            f'{tx.customer.name} paid Rs.{tx.amount} via Razorpay ({target_name}). Receipt: {payment.receipt_number}.',
            category=Notification.Category.PAYMENT,
            link=f'/finance/payments/{payment.pk}/receipt/',
            roles=(User.Role.ADMIN, User.Role.ACCOUNTANT),
        )
        return tx, payment, True


def verify_and_capture_checkout_payment(
    *,
    rzp_tx: RazorpayTransaction,
    razorpay_order_id: str,
    razorpay_payment_id: str,
    razorpay_signature: str,
    actor_user=None,
):
    """
    Verify Razorpay Checkout callback signature using the official SDK, cross-check
    gateway payment state when available, and atomically record completion.
    """
    if not razorpay_order_id or not razorpay_payment_id or not razorpay_signature:
        raise ValueError('Missing Razorpay order ID, payment ID, or signature.')
    if rzp_tx.razorpay_order_id != razorpay_order_id:
        raise ValueError('Order ID mismatch for this transaction.')

    client = get_razorpay_client()
    client.utility.verify_payment_signature({
        'razorpay_order_id': razorpay_order_id,
        'razorpay_payment_id': razorpay_payment_id,
        'razorpay_signature': razorpay_signature,
    })

    gateway_method = ''
    try:
        gw_payment = client.payment.fetch(razorpay_payment_id)
        if isinstance(gw_payment, dict):
            gw_order_id = gw_payment.get('order_id')
            gw_amount = gw_payment.get('amount')
            gw_status = gw_payment.get('status')
            gateway_method = gw_payment.get('method', '') or ''
            if gw_order_id and gw_order_id != razorpay_order_id:
                raise ValueError('Gateway payment order mismatch.')
            if gw_amount is not None and int(gw_amount) != rzp_tx.amount_paise:
                raise ValueError('Gateway payment amount mismatch.')
            if gw_status == 'failed':
                err_desc = gw_payment.get('error_description') or 'Payment failed at gateway.'
                record_failed_razorpay_payment(
                    rzp_tx,
                    razorpay_payment_id=razorpay_payment_id,
                    failure_code=gw_payment.get('error_code') or 'PAYMENT_FAILED',
                    failure_reason=err_desc,
                )
                raise ValueError(err_desc)
            if gw_status and gw_status != 'captured':
                raise ValueError(f'Payment is not captured yet (gateway status: {gw_status}).')
    except razorpay.errors.BadRequestError as exc:
        raise ValueError(f'Razorpay gateway rejected payment verification: {exc}')

    return finalize_captured_transaction(
        rzp_tx,
        razorpay_payment_id=razorpay_payment_id,
        razorpay_signature=razorpay_signature,
        gateway_method=gateway_method,
        actor_user=actor_user,
    )


def record_failed_razorpay_payment(
    rzp_tx: RazorpayTransaction,
    *,
    razorpay_payment_id: str = '',
    failure_code: str = '',
    failure_reason: str = '',
):
    """Record a failed gateway attempt safely without marking captured payments failed."""
    with transaction.atomic():
        tx = RazorpayTransaction.objects.select_for_update().get(pk=rzp_tx.pk)
        if tx.gateway_status in (
            RazorpayTransaction.GatewayStatus.CAPTURED,
            RazorpayTransaction.GatewayStatus.REFUNDED,
        ):
            return tx
        tx.gateway_status = RazorpayTransaction.GatewayStatus.FAILED
        if razorpay_payment_id:
            tx.razorpay_payment_id = razorpay_payment_id
        tx.failure_code = (failure_code or 'GATEWAY_FAILED')[:100]
        tx.failure_reason = failure_reason or 'Payment was not completed at Razorpay.'
        tx.save()
        if tx.customer.user:
            notify_user(
                tx.customer.user,
                'Online Payment Failed',
                f'Your Razorpay payment attempt of Rs.{tx.amount} did not complete ({tx.failure_reason}). You may retry safely from your portal.',
                category=Notification.Category.PAYMENT,
                link='/customer-portal/payments/',
                organization=tx.organization,
                unique_key=f'rzpfail:{tx.pk}:{tx.failure_code}',
                send_email=True,
            )
        return tx


def reconcile_razorpay_transaction(rzp_tx: RazorpayTransaction, actor_user=None):
    """Fetch authoritative order & payments state from Razorpay API for accounts reconciliation."""
    client = get_razorpay_client()
    payments_resp = client.order.payments(rzp_tx.razorpay_order_id)
    items = payments_resp.get('items', []) if isinstance(payments_resp, dict) else []

    captured_item = next((i for i in items if i.get('status') == 'captured'), None)
    if captured_item:
        if captured_item.get('amount') is not None and int(captured_item['amount']) != rzp_tx.amount_paise:
            raise ValueError('Captured amount on Razorpay does not match local order amount.')
        return finalize_captured_transaction(
            rzp_tx,
            razorpay_payment_id=captured_item['id'],
            gateway_method=captured_item.get('method', '') or '',
            actor_user=actor_user,
        )

    authorized_item = next((i for i in items if i.get('status') == 'authorized'), None)
    if authorized_item:
        with transaction.atomic():
            tx = RazorpayTransaction.objects.select_for_update().get(pk=rzp_tx.pk)
            if tx.gateway_status != RazorpayTransaction.GatewayStatus.CAPTURED:
                tx.gateway_status = RazorpayTransaction.GatewayStatus.AUTHORIZED
                tx.razorpay_payment_id = authorized_item.get('id', '')
                tx.gateway_method = authorized_item.get('method', '') or ''
                tx.save()
            return tx, tx.payment, False

    failed_item = next((i for i in items if i.get('status') == 'failed'), None)
    if failed_item:
        tx = record_failed_razorpay_payment(
            rzp_tx,
            razorpay_payment_id=failed_item.get('id', ''),
            failure_code=failed_item.get('error_code', '') or 'PAYMENT_FAILED',
            failure_reason=failed_item.get('error_description', '') or 'Payment failed at gateway.',
        )
        return tx, None, False

    return rzp_tx, rzp_tx.payment, False


def process_razorpay_webhook_event(raw_body: bytes, signature: str, event_id_header: str = ''):
    """
    Verify Razorpay webhook signature using RAZORPAY_WEBHOOK_SECRET, deduplicate
    repeated deliveries, handle out-of-order events, and update state atomically.
    Returns (http_status_code, response_dict).
    """
    if not is_webhook_configured():
        RazorpayWebhookLog.objects.create(
            event_id=event_id_header[:120],
            signature_verified=False,
            processing_status='rejected_unconfigured',
            error_message='RAZORPAY_WEBHOOK_SECRET is not configured.',
        )
        return 503, {'status': 'error', 'detail': 'Webhook verification secret is not configured.'}

    body_text = raw_body.decode('utf-8', errors='replace')
    if not signature:
        RazorpayWebhookLog.objects.create(
            event_id=event_id_header[:120],
            signature_verified=False,
            processing_status='rejected_missing_signature',
            error_message='Missing X-Razorpay-Signature header.',
        )
        return 400, {'status': 'error', 'detail': 'Missing webhook signature.'}

    try:
        client = get_razorpay_client() if is_razorpay_configured() else razorpay.Client(auth=('webhook', 'webhook'))
        client.utility.verify_webhook_signature(body_text, signature, settings.RAZORPAY_WEBHOOK_SECRET)
    except Exception as exc:
        RazorpayWebhookLog.objects.create(
            event_id=event_id_header[:120],
            signature_verified=False,
            processing_status='rejected_invalid_signature',
            error_message=str(exc)[:300],
        )
        return 400, {'status': 'error', 'detail': 'Invalid webhook signature.'}

    try:
        payload = json.loads(body_text or '{}')
    except ValueError:
        RazorpayWebhookLog.objects.create(
            event_id=event_id_header[:120],
            signature_verified=True,
            processing_status='failed',
            error_message='Malformed JSON webhook payload.',
        )
        return 400, {'status': 'error', 'detail': 'Invalid JSON payload.'}

    summary = _sanitize_webhook_payload(payload)
    event_type = summary['event']
    order_id = summary['order_id']
    payment_id = summary['payment_id']

    if event_id_header and RazorpayWebhookLog.objects.filter(
        event_id=event_id_header[:120],
        signature_verified=True,
        processing_status='processed',
    ).exists():
        RazorpayWebhookLog.objects.create(
            event_id='',
            event_type=event_type[:80],
            razorpay_order_id=order_id[:100],
            razorpay_payment_id=payment_id[:100],
            signature_verified=True,
            processing_status='ignored_duplicate',
            payload_summary=summary,
        )
        return 200, {'status': 'ignored_duplicate'}

    tx = RazorpayTransaction.objects.filter(razorpay_order_id=order_id).first() if order_id else None
    if not tx:
        RazorpayWebhookLog.objects.create(
            event_id=event_id_header[:120],
            event_type=event_type[:80],
            razorpay_order_id=order_id[:100],
            razorpay_payment_id=payment_id[:100],
            signature_verified=True,
            processing_status='ignored_unknown_order',
            payload_summary=summary,
        )
        return 200, {'status': 'ignored_unknown_order'}

    try:
        if event_type in ('payment.captured', 'order.paid'):
            amt = summary.get('amount')
            if amt is not None and int(amt) != tx.amount_paise:
                raise ValueError('Webhook captured amount mismatch.')
            if not payment_id:
                raise ValueError('Webhook missing payment ID.')
            _, _, created = finalize_captured_transaction(
                tx,
                razorpay_payment_id=payment_id,
                gateway_method=summary.get('method', '') or '',
            )
            proc_status = 'processed' if created else 'ignored_duplicate'

        elif event_type == 'payment.authorized':
            with transaction.atomic():
                locked = RazorpayTransaction.objects.select_for_update().get(pk=tx.pk)
                if locked.gateway_status in (
                    RazorpayTransaction.GatewayStatus.CREATED,
                    RazorpayTransaction.GatewayStatus.PENDING,
                    RazorpayTransaction.GatewayStatus.FAILED,
                ):
                    locked.gateway_status = RazorpayTransaction.GatewayStatus.AUTHORIZED
                    locked.razorpay_payment_id = payment_id or locked.razorpay_payment_id
                    if summary.get('method'):
                        locked.gateway_method = summary['method']
                    locked.save()
            proc_status = 'processed'

        elif event_type == 'payment.failed':
            record_failed_razorpay_payment(
                tx,
                razorpay_payment_id=payment_id,
                failure_code=summary.get('error_code', '') or 'PAYMENT_FAILED',
                failure_reason=summary.get('error_description', '') or 'Payment failed at gateway.',
            )
            proc_status = 'processed'

        elif event_type in ('refund.processed', 'payment.refunded'):
            with transaction.atomic():
                locked = RazorpayTransaction.objects.select_for_update().get(pk=tx.pk)
                locked.gateway_status = RazorpayTransaction.GatewayStatus.REFUNDED
                locked.save(update_fields=['gateway_status', 'updated_at'])
                if locked.payment_id:
                    linked_pay = Payment.objects.select_for_update().get(pk=locked.payment_id)
                    if linked_pay.status != Payment.Status.REFUNDED:
                        linked_pay.status = Payment.Status.REFUNDED
                        linked_pay.save(update_fields=['status', 'updated_at'])
                        if linked_pay.invoice_id:
                            inv = Invoice.objects.select_for_update().get(pk=linked_pay.invoice_id)
                            inv.sync_payments()
                            inv.save()
                        if linked_pay.booking_id:
                            bk = Booking.objects.select_for_update().get(pk=linked_pay.booking_id)
                            bk.sync_payments()
                            bk.save(update_fields=['advance_amount', 'remaining_balance', 'updated_at'])
            proc_status = 'processed'

        else:
            proc_status = 'ignored_event'

        RazorpayWebhookLog.objects.create(
            organization=tx.organization,
            event_id=event_id_header[:120],
            event_type=event_type[:80],
            razorpay_order_id=order_id[:100],
            razorpay_payment_id=payment_id[:100],
            signature_verified=True,
            processing_status=proc_status,
            payload_summary=summary,
        )
        return 200, {'status': proc_status}

    except Exception as exc:
        RazorpayWebhookLog.objects.create(
            organization=tx.organization,
            event_id=event_id_header[:120],
            event_type=event_type[:80],
            razorpay_order_id=order_id[:100],
            razorpay_payment_id=payment_id[:100],
            signature_verified=True,
            processing_status='failed',
            payload_summary=summary,
            error_message=str(exc)[:300],
        )
        return 400, {'status': 'error', 'detail': str(exc)}
