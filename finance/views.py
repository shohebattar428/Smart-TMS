from datetime import date, timedelta
from decimal import Decimal
import json
from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from accounts.models import ActivityLog, User
from accounts.permissions import (
    FINANCE_ROLES,
    STAFF_ROLES,
    get_active_organization,
    get_org_object_or_404,
    get_target_organization_for_create,
    requires_email_verification,
    role_required,
    scope_queryset_to_org,
)
from accounts.utils import (
    ALLOWED_DOCUMENT_EXTENSIONS,
    log_activity,
    parse_date_safe,
    parse_decimal,
    parse_int,
    safe_get_by_pk,
    validate_uploaded_file,
)
from bookings.models import Booking
from customers.models import Customer
from customers.views import build_customer_ledger
from drivers.models import Driver, DriverSalaryRecord
from expenses.models import Expense
from finance.models import (
    Invoice,
    Payment,
    PaymentReminderConfig,
    RazorpayTransaction,
    RazorpayWebhookLog,
    record_customer_payment_atomic,
)
from finance.pdf_utils import build_invoice_pdf, build_payment_receipt_pdf
from finance.razorpay_service import (
    create_razorpay_order_for_target,
    is_razorpay_configured,
    is_webhook_configured,
    process_razorpay_webhook_event,
    reconcile_razorpay_transaction,
    record_failed_razorpay_payment,
    verify_and_capture_checkout_payment,
)
from finance.services import build_cash_flow_ledger, get_or_create_reminder_config, run_payment_reminders
from notifications.models import Notification
from notifications.services import notify_user
from organizations.models import Organization
from reports.exports import export_report_excel, export_report_pdf
from trips.models import Trip
from vehicles.models import Vehicle


@role_required(*FINANCE_ROLES, User.Role.TRANSPORT_MANAGER)
def invoice_list(request):
    qs = scope_queryset_to_org(
        Invoice.objects.select_related('customer', 'booking', 'organization'),
        request,
    )
    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip()
    gst_filter = request.GET.get('is_gst', '').strip()

    if q:
        qs = qs.filter(
            Q(invoice_number__icontains=q)
            | Q(lr_number__icontains=q)
            | Q(customer__name__icontains=q)
            | Q(booking__booking_id__icontains=q)
            | Q(eway_bill_number__icontains=q)
        )
    if status:
        qs = qs.filter(status=status)
    if gst_filter == '1':
        qs = qs.filter(is_gst=True)
    elif gst_filter == '0':
        qs = qs.filter(is_gst=False)

    summary = qs.exclude(status=Invoice.Status.CANCELLED).aggregate(
        total_billed=Sum('total_amount'),
        total_paid=Sum('paid_amount'),
        total_pending=Sum('pending_amount'),
    )
    paginator = Paginator(qs, 15)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'finance/invoice_list.html', {
        'page_obj': page_obj,
        'status_choices': Invoice.Status.choices,
        'summary': summary,
        'q': q,
        'status': status,
        'gst_filter': gst_filter,
    })


@role_required(*FINANCE_ROLES)
def invoice_create(request):
    customers = scope_queryset_to_org(Customer.objects.filter(is_active=True), request)
    bookings = scope_queryset_to_org(
        Booking.objects.exclude(status=Booking.Status.CANCELLED).select_related('customer').order_by('-booking_date'),
        request,
    )
    selected_booking = None
    booking_pk = request.GET.get('booking') or request.POST.get('booking')
    if booking_pk:
        selected_booking = safe_get_by_pk(bookings, booking_pk)

    if request.method == 'POST':
        booking = safe_get_by_pk(bookings, request.POST.get('booking'))
        customer = safe_get_by_pk(customers, request.POST.get('customer')) or (booking.customer if booking else None)
        org = customer.organization if customer else get_target_organization_for_create(request)

        invoice_date_raw = request.POST.get('invoice_date', '').strip()
        invoice_date = parse_date_safe(invoice_date_raw) if invoice_date_raw else timezone.localdate()
        due_date_raw = request.POST.get('due_date', '').strip()
        due_date = parse_date_safe(due_date_raw) if due_date_raw else None
        is_gst = request.POST.get('is_gst') == 'on'
        gst_rate = parse_decimal(request.POST.get('gst_rate'), str(org.default_gst_rate if org else '5.00'))
        is_interstate = request.POST.get('is_interstate') == 'on'
        transport_charges = parse_decimal(request.POST.get('transport_charges'), '0.00')
        loading_charges = parse_decimal(request.POST.get('loading_charges'), '0.00')
        unloading_charges = parse_decimal(request.POST.get('unloading_charges'), '0.00')
        additional_charges = parse_decimal(request.POST.get('additional_charges'), '0.00')
        discount = parse_decimal(request.POST.get('discount'), '0.00')
        eway_bill_number = request.POST.get('eway_bill_number', '').strip()
        eway_bill_doc = request.FILES.get('eway_bill_document')
        notes = request.POST.get('notes', '').strip()

        ok_file, err_file = validate_uploaded_file(eway_bill_doc, ALLOWED_DOCUMENT_EXTENSIONS)
        if not customer or not org:
            messages.error(request, 'Please select a valid customer.')
        elif booking and booking.customer_id != customer.pk:
            messages.error(request, 'Selected booking does not belong to the chosen customer.')
        elif invoice_date is None or (due_date_raw and due_date is None):
            messages.error(request, 'Enter valid YYYY-MM-DD invoice dates.')
        elif any(v is None or v < 0 for v in (gst_rate, transport_charges, loading_charges, unloading_charges, additional_charges, discount)):
            messages.error(request, 'All numeric invoice fields must be non-negative.')
        elif gst_rate > Decimal('100.00'):
            messages.error(request, 'GST rate cannot exceed 100%.')
        elif not ok_file:
            messages.error(request, err_file)
        else:
            with transaction.atomic():
                trip = booking.trips.exclude(status='cancelled').first() if booking else None
                inv = Invoice.objects.create(
                    organization=org,
                    branch=booking.branch if booking else customer.branch,
                    customer=customer,
                    booking=booking,
                    trip=trip,
                    invoice_date=invoice_date,
                    due_date=due_date,
                    is_gst=is_gst,
                    gst_rate=gst_rate if is_gst else Decimal('0.00'),
                    is_interstate=is_interstate,
                    transport_charges=transport_charges,
                    loading_charges=loading_charges,
                    unloading_charges=unloading_charges,
                    additional_charges=additional_charges,
                    discount=discount,
                    eway_bill_number=eway_bill_number,
                    eway_bill_document=eway_bill_doc,
                    notes=notes,
                    created_by=request.user,
                )
                # Link any unlinked completed advance payments from this booking (prevents double-counting!)
                if booking:
                    unlinked_advances = Payment.objects.select_for_update().filter(
                        booking=booking,
                        invoice__isnull=True,
                        party_type=Payment.PartyType.CUSTOMER,
                        status=Payment.Status.COMPLETED,
                    )
                    if unlinked_advances.exists():
                        unlinked_advances.update(invoice=inv)
                        inv.sync_payments()
                        inv.save()

                log_activity(request, ActivityLog.Action.CREATE, 'finance', f'Generated invoice {inv.invoice_number}', obj=inv)
                if customer.user:
                    notify_user(
                        customer.user,
                        f'New Invoice: {inv.invoice_number}',
                        f'Invoice {inv.invoice_number} for Rs.{inv.total_amount} generated. Pending: Rs.{inv.pending_amount}.',
                        category=Notification.Category.PAYMENT,
                        link=f'/customer-portal/invoices/{inv.pk}/',
                        organization=org,
                        send_email=True,
                        email_context={
                            'details': [
                                ('Invoice Number', inv.invoice_number),
                                ('Total Amount', f'Rs.{inv.total_amount}'),
                                ('Pending Balance', f'Rs.{inv.pending_amount}'),
                                ('Due Date', str(inv.due_date or 'On Receipt')),
                            ],
                        },
                    )
            messages.success(request, f'Invoice "{inv.invoice_number}" (LR: {inv.lr_number}) generated.')
            return redirect('finance:invoice_detail', pk=inv.pk)

    default_due = (timezone.localdate() + timedelta(days=15)).isoformat()
    return render(request, 'finance/invoice_form.html', {
        'mode': 'create',
        'customers': customers,
        'bookings': bookings[:100],
        'selected_booking': selected_booking,
        'today': timezone.localdate().isoformat(),
        'default_due': default_due,
    })


@role_required(*FINANCE_ROLES, User.Role.TRANSPORT_MANAGER)
def invoice_detail(request, pk):
    invoice = get_org_object_or_404(
        Invoice.objects.select_related('customer', 'booking', 'trip', 'organization', 'branch'),
        request,
        pk=pk,
    )
    payments = invoice.payments.order_by('-payment_date', '-created_at')
    return render(request, 'finance/invoice_detail.html', {
        'invoice': invoice,
        'payments': payments,
        'payment_methods': Payment.PaymentMethod.choices,
    })


@role_required(*FINANCE_ROLES)
def invoice_edit(request, pk):
    invoice = get_org_object_or_404(Invoice, request, pk=pk)
    if invoice.status == Invoice.Status.CANCELLED:
        messages.error(request, 'Cancelled invoices cannot be edited.')
        return redirect('finance:invoice_detail', pk=invoice.pk)

    if request.method == 'POST':
        is_gst = request.POST.get('is_gst') == 'on'
        gst_rate = parse_decimal(request.POST.get('gst_rate'), '0.00')
        transport_charges = parse_decimal(request.POST.get('transport_charges'), '0.00')
        loading_charges = parse_decimal(request.POST.get('loading_charges'), '0.00')
        unloading_charges = parse_decimal(request.POST.get('unloading_charges'), '0.00')
        additional_charges = parse_decimal(request.POST.get('additional_charges'), '0.00')
        discount = parse_decimal(request.POST.get('discount'), '0.00')
        eway_doc = request.FILES.get('eway_bill_document')
        ok_file, err_file = validate_uploaded_file(eway_doc, ALLOWED_DOCUMENT_EXTENSIONS)

        if any(v is None or v < 0 for v in (gst_rate, transport_charges, loading_charges, unloading_charges, additional_charges, discount)):
            messages.error(request, 'Numeric invoice values must be valid non-negative numbers.')
        elif not ok_file:
            messages.error(request, err_file)
        else:
            with transaction.atomic():
                invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
                invoice.invoice_date = request.POST.get('invoice_date') or invoice.invoice_date
                invoice.due_date = request.POST.get('due_date', '').strip() or None
                invoice.is_gst = is_gst
                invoice.gst_rate = gst_rate if is_gst else Decimal('0.00')
                invoice.is_interstate = request.POST.get('is_interstate') == 'on'
                invoice.transport_charges = transport_charges
                invoice.loading_charges = loading_charges
                invoice.unloading_charges = unloading_charges
                invoice.additional_charges = additional_charges
                invoice.discount = discount
                invoice.eway_bill_number = request.POST.get('eway_bill_number', '').strip()
                invoice.notes = request.POST.get('notes', '').strip()
                if eway_doc:
                    invoice.eway_bill_document = eway_doc
                invoice.sync_payments()
                invoice.save()
                log_activity(request, ActivityLog.Action.UPDATE, 'finance', f'Updated invoice {invoice.invoice_number}', obj=invoice)
            messages.success(request, f'Invoice "{invoice.invoice_number}" updated.')
            return redirect('finance:invoice_detail', pk=invoice.pk)

    return render(request, 'finance/invoice_form.html', {
        'mode': 'edit',
        'invoice': invoice,
        'today': timezone.localdate().isoformat(),
        'default_due': '',
    })


@role_required(*FINANCE_ROLES)
def invoice_cancel(request, pk):
    if request.method != 'POST':
        return redirect('finance:invoice_detail', pk=pk)
    invoice = get_org_object_or_404(Invoice, request, pk=pk)
    if invoice.paid_amount > 0:
        messages.error(request, 'Cannot cancel an invoice that already has completed payments. Record a refund first.')
        return redirect('finance:invoice_detail', pk=invoice.pk)
    invoice.status = Invoice.Status.CANCELLED
    invoice.save()
    log_activity(request, ActivityLog.Action.STATUS_CHANGE, 'finance', f'Cancelled invoice {invoice.invoice_number}', obj=invoice)
    messages.warning(request, f'Invoice "{invoice.invoice_number}" cancelled.')
    return redirect('finance:invoice_detail', pk=invoice.pk)


@role_required(*FINANCE_ROLES, User.Role.TRANSPORT_MANAGER)
def invoice_print(request, pk):
    invoice = get_org_object_or_404(
        Invoice.objects.select_related('customer', 'booking', 'trip', 'organization', 'branch'),
        request,
        pk=pk,
    )
    return render(request, 'finance/invoice_print.html', {'invoice': invoice})


@role_required(*FINANCE_ROLES, User.Role.TRANSPORT_MANAGER)
def invoice_pdf(request, pk):
    invoice = get_org_object_or_404(
        Invoice.objects.select_related('customer', 'booking', 'organization'),
        request,
        pk=pk,
    )
    pdf_bytes = build_invoice_pdf(invoice)
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{invoice.invoice_number}.pdf"'
    return response


@role_required(*STAFF_ROLES)
def lr_print(request, pk):
    invoice = get_org_object_or_404(
        Invoice.objects.select_related('customer', 'booking', 'booking__assigned_vehicle', 'booking__assigned_driver', 'trip', 'organization'),
        request,
        pk=pk,
    )
    return render(request, 'finance/lr_print.html', {'invoice': invoice})


@role_required(*FINANCE_ROLES, User.Role.TRANSPORT_MANAGER)
def payment_list(request):
    qs = scope_queryset_to_org(
        Payment.objects.select_related('customer', 'driver', 'vehicle', 'invoice', 'booking', 'organization'),
        request,
    )
    q = request.GET.get('q', '').strip()
    party_type = request.GET.get('party_type', '').strip()
    method = request.GET.get('payment_method', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    df_parsed = parse_date_safe(date_from)
    dt_parsed = parse_date_safe(date_to)

    if q:
        qs = qs.filter(
            Q(receipt_number__icontains=q)
            | Q(reference_number__icontains=q)
            | Q(customer__name__icontains=q)
            | Q(driver__full_name__icontains=q)
            | Q(vehicle__registration_number__icontains=q)
            | Q(invoice__invoice_number__icontains=q)
            | Q(gateway_order_id__icontains=q)
            | Q(gateway_payment_id__icontains=q)
        )
    if party_type:
        qs = qs.filter(party_type=party_type)
    if method:
        qs = qs.filter(payment_method=method)
    if df_parsed:
        qs = qs.filter(payment_date__gte=df_parsed)
    if dt_parsed:
        qs = qs.filter(payment_date__lte=dt_parsed)

    cust_received = qs.filter(party_type=Payment.PartyType.CUSTOMER, status=Payment.Status.COMPLETED).exclude(
        payment_category=Payment.Category.REFUND
    ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    driver_paid = qs.filter(party_type=Payment.PartyType.DRIVER, status=Payment.Status.COMPLETED).aggregate(
        total=Sum('amount')
    )['total'] or Decimal('0.00')
    owner_paid = qs.filter(party_type=Payment.PartyType.VEHICLE_OWNER, status=Payment.Status.COMPLETED).aggregate(
        total=Sum('amount')
    )['total'] or Decimal('0.00')

    paginator = Paginator(qs, 20)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'finance/payment_list.html', {
        'page_obj': page_obj,
        'party_choices': Payment.PartyType.choices,
        'method_choices': Payment.PaymentMethod.choices,
        'cust_received': cust_received,
        'driver_paid': driver_paid,
        'owner_paid': owner_paid,
        'q': q,
        'party_type': party_type,
        'method': method,
        'date_from': date_from,
        'date_to': date_to,
    })


@role_required(*FINANCE_ROLES)
def payment_create(request):
    invoices = scope_queryset_to_org(
        Invoice.objects.exclude(status__in=[Invoice.Status.CANCELLED, Invoice.Status.PAID]).select_related('customer'),
        request,
    )
    customers = scope_queryset_to_org(Customer.objects.filter(is_active=True), request)
    drivers = scope_queryset_to_org(Driver.objects.all(), request)
    vehicles = scope_queryset_to_org(Vehicle.objects.filter(ownership_type=Vehicle.OwnershipType.RENTED), request)
    salary_records = scope_queryset_to_org(
        DriverSalaryRecord.objects.exclude(status=DriverSalaryRecord.Status.PAID).select_related('driver'),
        request,
    )

    selected_invoice = None
    if request.GET.get('invoice'):
        selected_invoice = safe_get_by_pk(invoices, request.GET.get('invoice'))

    if request.method == 'POST':
        party_type = request.POST.get('party_type', Payment.PartyType.CUSTOMER)
        payment_category = request.POST.get('payment_category', Payment.Category.INVOICE_PAYMENT)
        amount = parse_decimal(request.POST.get('amount'))
        payment_date_raw = request.POST.get('payment_date', '').strip()
        payment_date = parse_date_safe(payment_date_raw) if payment_date_raw else timezone.localdate()
        payment_method = request.POST.get('payment_method', Payment.PaymentMethod.CASH)
        reference_number = request.POST.get('reference_number', '').strip()
        notes = request.POST.get('notes', '').strip()

        if amount is None or amount <= 0:
            messages.error(request, 'Payment amount must be greater than zero.')
        elif payment_date is None:
            messages.error(request, 'Enter a valid YYYY-MM-DD payment date.')
        elif payment_method not in Payment.PaymentMethod.values or payment_category not in Payment.Category.values:
            messages.error(request, 'Invalid payment method or category.')
        elif party_type == Payment.PartyType.CUSTOMER:
            inv_id = request.POST.get('invoice', '').strip()
            cust_id = request.POST.get('customer', '').strip()
            invoice = safe_get_by_pk(scope_queryset_to_org(Invoice.objects.all(), request), inv_id)
            customer = safe_get_by_pk(customers, cust_id) or (invoice.customer if invoice else None)
            if not customer:
                messages.error(request, 'Please select a valid customer or invoice.')
            elif invoice and customer.pk != invoice.customer_id:
                messages.error(request, 'Selected customer does not match the invoice customer.')
            else:
                try:
                    payment = record_customer_payment_atomic(
                        invoice=invoice,
                        customer=customer,
                        organization=customer.organization,
                        branch=invoice.branch if invoice else customer.branch,
                        amount=amount,
                        payment_date=payment_date,
                        payment_method=payment_method,
                        payment_category=payment_category,
                        reference_number=reference_number,
                        notes=notes,
                        user=request.user,
                    )
                    log_activity(request, ActivityLog.Action.PAYMENT, 'finance', f'Recorded customer payment {payment.receipt_number} Rs.{amount}', obj=payment)
                    if customer.user:
                        notify_user(
                            customer.user,
                            f'Payment Received: {payment.receipt_number}',
                            f'Thank you! Payment of Rs.{payment.amount} ({payment.get_payment_method_display()}) recorded.',
                            category=Notification.Category.PAYMENT,
                            link=f'/customer-portal/payments/',
                            organization=customer.organization,
                            send_email=True,
                            email_context={
                                'details': [
                                    ('Receipt Number', payment.receipt_number),
                                    ('Amount Paid', f'Rs.{payment.amount}'),
                                    ('Method', payment.get_payment_method_display()),
                                    ('Date', str(payment.payment_date)),
                                ],
                            },
                        )
                    messages.success(request, f'Customer payment "{payment.receipt_number}" recorded.')
                    return redirect('finance:payment_receipt', pk=payment.pk)
                except ValueError as exc:
                    messages.error(request, str(exc))

        elif party_type == Payment.PartyType.DRIVER:
            drv_id = request.POST.get('driver', '').strip()
            sal_id = request.POST.get('driver_salary_record', '').strip()
            driver = safe_get_by_pk(drivers, drv_id)
            sal_rec = safe_get_by_pk(salary_records, sal_id)
            if not driver:
                messages.error(request, 'Please select a valid driver.')
            elif sal_rec and sal_rec.driver_id != driver.pk:
                messages.error(request, 'Selected salary record does not belong to the chosen driver.')
            elif sal_rec and amount > sal_rec.balance_amount:
                messages.error(request, f'Payment exceeds driver salary balance (Rs.{sal_rec.balance_amount}).')
            elif reference_number and Payment.objects.filter(
                organization=driver.organization,
                reference_number=reference_number,
                status=Payment.Status.COMPLETED,
            ).exists():
                messages.error(request, f'A completed payment with reference "{reference_number}" already exists.')
            else:
                with transaction.atomic():
                    driver = Driver.objects.select_for_update().get(pk=driver.pk)
                    payment = Payment.objects.create(
                        organization=driver.organization,
                        branch=driver.branch,
                        party_type=Payment.PartyType.DRIVER,
                        payment_category=payment_category,
                        driver=driver,
                        driver_salary_record=sal_rec,
                        amount=amount,
                        payment_date=payment_date,
                        payment_method=payment_method,
                        reference_number=reference_number,
                        notes=notes,
                        created_by=request.user,
                    )
                    if payment_category == Payment.Category.ADVANCE:
                        driver.advance_balance = (driver.advance_balance + amount).quantize(Decimal('0.01'))
                        driver.save(update_fields=['advance_balance', 'updated_at'])
                    if sal_rec:
                        sal_rec = DriverSalaryRecord.objects.select_for_update().get(pk=sal_rec.pk)
                        sal_rec.paid_amount = (sal_rec.paid_amount + amount).quantize(Decimal('0.01'))
                        sal_rec.recalculate_net()
                        sal_rec.save()
                    if payment_category in (Payment.Category.SALARY, Payment.Category.TRIP_PAYMENT):
                        Expense.objects.create(
                            organization=driver.organization,
                            branch=driver.branch,
                            category=Expense.Category.DRIVER_PAYMENT,
                            amount=amount,
                            expense_date=payment_date,
                            description=f'Driver {payment.get_payment_category_display()} to {driver.full_name} ({payment.receipt_number})',
                            payment_method=payment_method if payment_method in dict(Expense.PaymentMethod.choices) else Expense.PaymentMethod.CASH,
                            reference_number=payment.receipt_number,
                            created_by=request.user,
                        )
                    log_activity(request, ActivityLog.Action.PAYMENT, 'finance', f'Recorded driver payment {payment.receipt_number} Rs.{amount}', obj=payment)
                    if driver.user:
                        notify_user(
                            driver.user,
                            f'Payment Recorded: {payment.receipt_number}',
                            f'Payment of Rs.{payment.amount} ({payment.get_payment_category_display()}) has been processed.',
                            category=Notification.Category.PAYMENT,
                            link='/driver-portal/payments/',
                            organization=driver.organization,
                        )
                messages.success(request, f'Driver payment "{payment.receipt_number}" recorded.')
                return redirect('finance:payment_receipt', pk=payment.pk)

        elif party_type == Payment.PartyType.VEHICLE_OWNER:
            veh_id = request.POST.get('vehicle', '').strip()
            vehicle = safe_get_by_pk(scope_queryset_to_org(Vehicle.objects.all(), request), veh_id)
            if not vehicle:
                messages.error(request, 'Please select a valid vehicle.')
            elif vehicle.ownership_type != Vehicle.OwnershipType.RENTED:
                messages.error(request, 'Owner payments can only be recorded for rented/attached vehicles.')
            elif reference_number and Payment.objects.filter(
                organization=vehicle.organization,
                reference_number=reference_number,
                status=Payment.Status.COMPLETED,
            ).exists():
                messages.error(request, f'A completed payment with reference "{reference_number}" already exists.')
            else:
                with transaction.atomic():
                    payment = Payment.objects.create(
                        organization=vehicle.organization,
                        branch=vehicle.branch,
                        party_type=Payment.PartyType.VEHICLE_OWNER,
                        payment_category=Payment.Category.VEHICLE_RENT,
                        vehicle=vehicle,
                        amount=amount,
                        payment_date=payment_date,
                        payment_method=payment_method,
                        reference_number=reference_number,
                        notes=notes,
                        created_by=request.user,
                    )
                    Expense.objects.create(
                        organization=vehicle.organization,
                        branch=vehicle.branch,
                        category=Expense.Category.OTHER,
                        vehicle=vehicle,
                        amount=amount,
                        expense_date=payment_date,
                        description=f'Vehicle owner hire/rent payment for {vehicle.registration_number} ({payment.receipt_number})',
                        payment_method=payment_method if payment_method in dict(Expense.PaymentMethod.choices) else Expense.PaymentMethod.CASH,
                        reference_number=payment.receipt_number,
                        created_by=request.user,
                    )
                    log_activity(request, ActivityLog.Action.PAYMENT, 'finance', f'Recorded vehicle owner payment {payment.receipt_number} Rs.{amount}', obj=payment)
                messages.success(request, f'Vehicle owner payment "{payment.receipt_number}" recorded.')
                return redirect('finance:payment_receipt', pk=payment.pk)

    return render(request, 'finance/payment_form.html', {
        'invoices': invoices,
        'customers': customers,
        'drivers': drivers,
        'vehicles': vehicles,
        'salary_records': salary_records,
        'selected_invoice': selected_invoice,
        'party_choices': Payment.PartyType.choices,
        'category_choices': Payment.Category.choices,
        'method_choices': Payment.PaymentMethod.choices,
        'today': timezone.localdate().isoformat(),
    })


@role_required(*FINANCE_ROLES, User.Role.TRANSPORT_MANAGER)
def payment_receipt(request, pk):
    payment = get_org_object_or_404(
        Payment.objects.select_related('customer', 'driver', 'vehicle', 'invoice', 'booking', 'organization'),
        request,
        pk=pk,
    )
    if request.GET.get('format') == 'pdf':
        pdf_bytes = build_payment_receipt_pdf(payment)
        resp = HttpResponse(pdf_bytes, content_type='application/pdf')
        resp['Content-Disposition'] = f'attachment; filename="{payment.receipt_number}.pdf"'
        return resp
    return render(request, 'finance/payment_receipt.html', {'payment': payment})


@role_required(*FINANCE_ROLES)
def payment_verify(request, pk):
    """Approve or reject a pending customer portal payment atomically."""
    if request.method != 'POST':
        return redirect('finance:payment_list')
    payment = get_org_object_or_404(Payment, request, pk=pk)
    decision = request.POST.get('decision', '').strip()

    with transaction.atomic():
        payment = Payment.objects.select_for_update().get(pk=payment.pk)
        if payment.status != Payment.Status.PENDING:
            messages.info(request, 'Only pending payments can be verified.')
            return redirect('finance:payment_list')
        if decision == 'approve':
            inv = None
            if payment.invoice_id:
                inv = Invoice.objects.select_for_update().get(pk=payment.invoice_id)
                if inv.status == Invoice.Status.CANCELLED:
                    messages.error(request, 'Cannot approve payment for a cancelled invoice.')
                    return redirect('finance:invoice_detail', pk=inv.pk)
                if payment.amount > inv.pending_amount:
                    messages.error(request, f'Cannot approve: amount exceeds pending balance ({inv.pending_amount}).')
                    return redirect('finance:invoice_detail', pk=inv.pk)
            payment.status = Payment.Status.COMPLETED
            payment.save(update_fields=['status', 'updated_at'])
            if inv is not None:
                inv.sync_payments()
                inv.save()
            if payment.booking_id:
                booking = Booking.objects.select_for_update().get(pk=payment.booking_id)
                booking.sync_payments()
                booking.save(update_fields=['advance_amount', 'remaining_balance', 'updated_at'])
            log_activity(request, ActivityLog.Action.PAYMENT, 'finance', f'Verified payment {payment.receipt_number}', obj=payment)
            messages.success(request, f'Payment {payment.receipt_number} approved and applied.')
        elif decision == 'reject':
            payment.status = Payment.Status.FAILED
            payment.save(update_fields=['status', 'updated_at'])
            log_activity(request, ActivityLog.Action.PAYMENT, 'finance', f'Rejected payment {payment.receipt_number}', obj=payment)
            messages.warning(request, f'Payment {payment.receipt_number} marked as failed.')
    if payment.invoice_id:
        return redirect('finance:invoice_detail', pk=payment.invoice_id)
    return redirect('finance:payment_list')


@role_required(*STAFF_ROLES)
def customer_ledger(request):
    customers = scope_queryset_to_org(Customer.objects.all(), request)
    customer_id = request.GET.get('customer', '').strip()
    selected_customer = safe_get_by_pk(customers, customer_id) or customers.first()

    entries = []
    closing_balance = Decimal('0.00')
    if selected_customer:
        entries, closing_balance = build_customer_ledger(selected_customer)

    return render(request, 'finance/customer_ledger.html', {
        'customers': customers,
        'selected_customer': selected_customer,
        'entries': entries,
        'closing_balance': closing_balance,
    })


@role_required(*FINANCE_ROLES, User.Role.TRANSPORT_MANAGER)
def trip_pnl_view(request):
    """Trip-wise Profit & Loss report + Interactive Profit Calculator."""
    trips_qs = scope_queryset_to_org(
        Trip.objects.exclude(status=Trip.Status.CANCELLED).select_related('booking', 'booking__customer', 'vehicle', 'driver'),
        request,
    )
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    vehicle_id = request.GET.get('vehicle', '').strip()
    driver_id = request.GET.get('driver', '').strip()
    df_parsed = parse_date_safe(date_from)
    dt_parsed = parse_date_safe(date_to)

    if df_parsed:
        trips_qs = trips_qs.filter(created_at__date__gte=df_parsed)
    if dt_parsed:
        trips_qs = trips_qs.filter(created_at__date__lte=dt_parsed)
    if vehicle_id:
        trips_qs = trips_qs.filter(vehicle_id=vehicle_id)
    if driver_id:
        trips_qs = trips_qs.filter(driver_id=driver_id)

    rows = []
    total_income = Decimal('0.00')
    total_expense = Decimal('0.00')
    for trip in trips_qs[:200]:
        exps = trip.expenses.values('category').annotate(amt=Sum('amount'))
        cat_map = {e['category']: e['amt'] or Decimal('0.00') for e in exps}
        diesel = cat_map.get(Expense.Category.DIESEL, Decimal('0.00'))
        toll = cat_map.get(Expense.Category.TOLL, Decimal('0.00')) + cat_map.get(Expense.Category.FASTAG, Decimal('0.00'))
        driver_exp = cat_map.get(Expense.Category.DRIVER_PAYMENT, Decimal('0.00'))
        other_exp = sum(
            (v for k, v in cat_map.items() if k not in (Expense.Category.DIESEL, Expense.Category.TOLL, Expense.Category.FASTAG, Expense.Category.DRIVER_PAYMENT)),
            Decimal('0.00'),
        )
        trip_exp = diesel + toll + driver_exp + other_exp
        trip_inc = trip.trip_income
        profit = trip_inc - trip_exp
        total_income += trip_inc
        total_expense += trip_exp
        rows.append({
            'trip': trip,
            'income': trip_inc,
            'diesel': diesel,
            'toll': toll,
            'driver_exp': driver_exp,
            'other_exp': other_exp,
            'total_expense': trip_exp,
            'profit': profit,
        })

    vehicles = scope_queryset_to_org(Vehicle.objects.all(), request)
    drivers = scope_queryset_to_org(Driver.objects.all(), request)

    return render(request, 'finance/trip_pnl.html', {
        'rows': rows,
        'total_income': total_income,
        'total_expense': total_expense,
        'net_profit': total_income - total_expense,
        'vehicles': vehicles,
        'drivers': drivers,
        'date_from': date_from,
        'date_to': date_to,
        'vehicle_id': vehicle_id,
        'driver_id': driver_id,
    })


@role_required(*FINANCE_ROLES)
def finance_dashboard(request):
    """Comprehensive Finance & Cash Flow Dashboard for Accountant / Admin / Super Admin."""
    today = timezone.localdate()
    invoices_qs = scope_queryset_to_org(Invoice.objects.exclude(status=Invoice.Status.CANCELLED), request)
    expenses_qs = scope_queryset_to_org(Expense.objects.all(), request)
    payments_qs = scope_queryset_to_org(Payment.objects.all(), request)
    salary_qs = scope_queryset_to_org(
        DriverSalaryRecord.objects.exclude(status=DriverSalaryRecord.Status.PAID),
        request,
    )

    total_income = invoices_qs.aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
    total_taxable_income = invoices_qs.aggregate(s=Sum('subtotal'))['s'] or Decimal('0.00')
    total_expenses = expenses_qs.aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
    direct_trip_expenses = expenses_qs.filter(
        category__in=[
            Expense.Category.DIESEL,
            Expense.Category.TOLL,
            Expense.Category.FASTAG,
            Expense.Category.LOADING,
            Expense.Category.UNLOADING,
            Expense.Category.DRIVER_PAYMENT,
        ]
    ).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
    gross_profit = total_taxable_income - direct_trip_expenses
    net_profit = total_income - total_expenses

    total_receivables = invoices_qs.aggregate(s=Sum('pending_amount'))['s'] or Decimal('0.00')
    total_payables = sum((s.balance_amount for s in salary_qs), Decimal('0.00'))

    payments_received = payments_qs.filter(
        party_type=Payment.PartyType.CUSTOMER, status=Payment.Status.COMPLETED
    ).exclude(payment_category=Payment.Category.REFUND).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
    payments_pending_verification = payments_qs.filter(
        party_type=Payment.PartyType.CUSTOMER, status=Payment.Status.PENDING
    ).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')

    cash_summary = build_cash_flow_ledger(request)

    # Customer outstanding breakdown
    customer_outstandings = (
        invoices_qs.filter(pending_amount__gt=0)
        .values('customer_id', 'customer__name')
        .annotate(pending=Sum('pending_amount'))
        .order_by('-pending')[:10]
    )

    # Monthly 6-month chart
    labels = []
    inc_series = []
    exp_series = []
    cf_series = []
    y, m = today.year, today.month
    buckets = []
    for _ in range(6):
        buckets.append((y, m))
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    buckets.reverse()

    for yr, mo in buckets:
        labels.append(date(yr, mo, 1).strftime('%b %Y'))
        inc = invoices_qs.filter(invoice_date__year=yr, invoice_date__month=mo).aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
        exp = expenses_qs.filter(expense_date__year=yr, expense_date__month=mo).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
        rec = payments_qs.filter(
            party_type=Payment.PartyType.CUSTOMER, status=Payment.Status.COMPLETED,
            payment_date__year=yr, payment_date__month=mo,
        ).exclude(payment_category=Payment.Category.REFUND).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
        inc_series.append(float(inc))
        exp_series.append(float(exp))
        cf_series.append(float(rec - exp))

    overdue_count = invoices_qs.filter(pending_amount__gt=0, due_date__lt=today).count()

    return render(request, 'finance/finance_dashboard.html', {
        'total_income': total_income,
        'total_expenses': total_expenses,
        'gross_profit': gross_profit,
        'net_profit': net_profit,
        'total_receivables': total_receivables,
        'total_payables': total_payables,
        'payments_received': payments_received,
        'payments_pending_verification': payments_pending_verification,
        'net_cash_flow': cash_summary['net_cash_flow'],
        'cash_received': cash_summary['total_received'],
        'cash_paid': cash_summary['total_paid'],
        'customer_outstandings': customer_outstandings,
        'overdue_count': overdue_count,
        'chart_labels_json': json.dumps(labels),
        'chart_inc_json': json.dumps(inc_series),
        'chart_exp_json': json.dumps(exp_series),
        'chart_cf_json': json.dumps(cf_series),
    })


@role_required(*FINANCE_ROLES)
def cash_flow_report(request):
    """Detailed Cash Flow Management & Exportable Report."""
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    opening_str = request.GET.get('opening_balance', '').strip()
    opening_val = parse_decimal(opening_str, '0.00')
    if opening_val is None:
        opening_val = Decimal('0.00')

    data = build_cash_flow_ledger(
        request,
        date_from=date_from,
        date_to=date_to,
        opening_balance=opening_val,
    )

    export_fmt = request.GET.get('export', '').strip().lower()
    headers = ['Date', 'Direction', 'Category', 'Reference', 'Party', 'Description', 'Received (Rs.)', 'Paid (Rs.)', 'Balance (Rs.)']
    rows_for_export = [
        [
            r['date'].isoformat(),
            r['direction'],
            r['category'],
            r['reference'],
            r['party'],
            r['description'],
            f"{r['received']:.2f}",
            f"{r['paid']:.2f}",
            f"{r['balance']:.2f}",
        ]
        for r in data['entries']
    ]

    if export_fmt == 'xlsx':
        xlsx_bytes = export_report_excel('Cash Flow Report', headers, rows_for_export)
        log_activity(request, ActivityLog.Action.EXPORT, 'finance', 'Exported Cash Flow Report to Excel')
        resp = HttpResponse(xlsx_bytes, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        resp['Content-Disposition'] = 'attachment; filename="cash_flow_report.xlsx"'
        return resp
    if export_fmt == 'pdf':
        subtitle = f"Period: {date_from or 'All'} to {date_to or 'All'} | Opening: Rs.{opening_val:.2f} | Closing: Rs.{data['closing_balance']:.2f}"
        pdf_bytes = export_report_pdf('Cash Flow Report', subtitle, headers, rows_for_export)
        log_activity(request, ActivityLog.Action.EXPORT, 'finance', 'Exported Cash Flow Report to PDF')
        resp = HttpResponse(pdf_bytes, content_type='application/pdf')
        resp['Content-Disposition'] = 'attachment; filename="cash_flow_report.pdf"'
        return resp

    paginator = Paginator(data['entries'], 30)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'finance/cash_flow.html', {
        'page_obj': page_obj,
        'opening_balance': data['opening_balance'],
        'total_received': data['total_received'],
        'total_paid': data['total_paid'],
        'net_cash_flow': data['net_cash_flow'],
        'closing_balance': data['closing_balance'],
        'date_from': date_from,
        'date_to': date_to,
        'opening_str': opening_str,
    })


@role_required(*FINANCE_ROLES)
def payment_reminders_view(request):
    """Due-date & overdue invoice monitor, reminder frequency config, and notification history."""
    today = date.today()
    active_org = get_active_organization(request)
    if not active_org and request.user.organization_id:
        active_org = request.user.organization
    if not active_org and request.user.is_super_admin:
        active_org = Organization.objects.filter(is_active=True).first()

    if request.method == 'POST':
        action = request.POST.get('action', '').strip()
        if action == 'send_reminders':
            sent = run_payment_reminders(organization=active_org if not request.user.is_super_admin else get_active_organization(request))
            log_activity(request, ActivityLog.Action.CREATE, 'finance', f'Triggered payment reminders ({sent} notification(s))')
            messages.success(request, f'Payment reminder check completed. {sent} new reminder(s) sent.')
            return redirect('finance:payment_reminders')
        elif action == 'save_config' and active_org:
            cfg = get_or_create_reminder_config(active_org)
            cfg.upcoming_days_before = max(parse_int(request.POST.get('upcoming_days_before'), 3) or 0, 0)
            cfg.overdue_repeat_days = max(parse_int(request.POST.get('overdue_repeat_days'), 7) or 1, 1)
            cfg.enable_in_app = request.POST.get('enable_in_app') == 'on'
            cfg.enable_email = request.POST.get('enable_email') == 'on'
            cfg.save()
            log_activity(request, ActivityLog.Action.UPDATE, 'finance', 'Updated payment reminder frequency config', organization=active_org)
            messages.success(request, 'Reminder settings updated.')
            return redirect('finance:payment_reminders')

    cfg = get_or_create_reminder_config(active_org) if active_org else None
    invoices_qs = scope_queryset_to_org(
        Invoice.objects.filter(
            status__in=[Invoice.Status.UNPAID, Invoice.Status.PARTIALLY_PAID],
            pending_amount__gt=0,
        ).select_related('customer').order_by('due_date', '-invoice_date'),
        request,
    )

    overdue_invoices = []
    due_today_invoices = []
    upcoming_invoices = []
    for inv in invoices_qs:
        if not inv.due_date:
            continue
        days_diff = (inv.due_date - today).days
        if days_diff < 0:
            overdue_invoices.append({'invoice': inv, 'days_overdue': abs(days_diff)})
        elif days_diff == 0:
            due_today_invoices.append(inv)
        elif days_diff <= (cfg.upcoming_days_before if cfg else 3):
            upcoming_invoices.append({'invoice': inv, 'days_left': days_diff})

    reminder_history = scope_queryset_to_org(
        Notification.objects.filter(category=Notification.Category.PAYMENT).select_related('recipient'),
        request,
    )[:20]

    return render(request, 'finance/payment_reminders.html', {
        'cfg': cfg,
        'active_org': active_org,
        'overdue_invoices': overdue_invoices,
        'due_today_invoices': due_today_invoices,
        'upcoming_invoices': upcoming_invoices,
        'all_pending_invoices': invoices_qs[:30],
        'reminder_history': reminder_history,
    })


# ==================== RAZORPAY GATEWAY WORKFLOWS ====================

@role_required(User.Role.CUSTOMER)
@require_POST
def razorpay_create_order(request):
    """Create a Razorpay Order strictly on the backend for the logged-in customer's invoice or booking."""
    if requires_email_verification(request.user):
        return JsonResponse({'error': 'Please verify your email address via OTP before making online payments.'}, status=403)
    customer = Customer.objects.filter(user=request.user).select_related('organization', 'branch').first()
    if not customer:
        return JsonResponse({'error': 'No customer profile is linked to your account.'}, status=403)

    if not is_razorpay_configured():
        return JsonResponse({'error': 'Razorpay online payments are currently not configured.'}, status=503)

    try:
        payload = json.loads(request.body.decode('utf-8')) if request.content_type == 'application/json' else request.POST
    except ValueError:
        return JsonResponse({'error': 'Invalid request payload.'}, status=400)

    target_type = str(payload.get('target_type', '')).strip().lower()
    target_id = parse_int(payload.get('target_id'))
    raw_amount = str(payload.get('amount', '')).strip()

    if not target_id or target_type not in ('invoice', 'booking'):
        return JsonResponse({'error': 'Please specify a valid invoice or booking to pay.'}, status=400)

    invoice = None
    booking = None
    if target_type == 'invoice':
        invoice = get_object_or_404(
            Invoice.objects.select_related('customer', 'organization', 'branch', 'booking'),
            pk=target_id,
            customer=customer,
            organization=customer.organization,
        )
        default_amount = invoice.pending_amount
    else:
        booking = get_object_or_404(
            Booking.objects.select_related('customer', 'organization', 'branch'),
            pk=target_id,
            customer=customer,
            organization=customer.organization,
        )
        # If an active non-cancelled invoice with pending balance exists for this booking, pay the invoice
        active_inv = booking.invoices.exclude(status=Invoice.Status.CANCELLED).filter(pending_amount__gt=0).order_by('-invoice_date').first()
        if active_inv:
            invoice = active_inv
            default_amount = invoice.pending_amount
        else:
            default_amount = booking.remaining_balance

    amount = parse_decimal(raw_amount) if raw_amount else default_amount
    if amount is None:
        return JsonResponse({'error': 'Enter a valid numeric payment amount.'}, status=400)

    try:
        tx = create_razorpay_order_for_target(
            user=request.user,
            customer=customer,
            invoice=invoice,
            booking=booking,
            amount=amount,
            notes=str(payload.get('notes', '')).strip()[:200],
        )
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    except Exception as exc:
        return JsonResponse({'error': f'Unable to initiate Razorpay order: {exc}'}, status=502)

    target_label = tx.invoice.invoice_number if tx.invoice else tx.booking.booking_id
    return JsonResponse({
        'tx_id': tx.pk,
        'order_id': tx.razorpay_order_id,
        'amount': tx.amount_paise,
        'display_amount': f'{tx.amount:.2f}',
        'currency': tx.currency,
        'key_id': settings.RAZORPAY_KEY_ID,
        'name': customer.organization.name,
        'description': f'Payment for {target_label}',
        'target_type': 'invoice' if tx.invoice else 'booking',
        'target_reference': target_label,
        'prefill': {
            'name': customer.name,
            'email': customer.email or request.user.email or '',
            'contact': customer.mobile or request.user.phone or '',
        },
    })


@role_required(User.Role.CUSTOMER)
@require_POST
def razorpay_verify_payment(request):
    """Verify Razorpay Checkout signature on backend and atomically settle invoice/booking balances."""
    customer = Customer.objects.filter(user=request.user).select_related('organization').first()
    if not customer:
        return JsonResponse({'error': 'No customer profile is linked to your account.'}, status=403)

    try:
        payload = json.loads(request.body.decode('utf-8')) if request.content_type == 'application/json' else request.POST
    except ValueError:
        return JsonResponse({'error': 'Invalid request payload.'}, status=400)

    order_id = str(payload.get('razorpay_order_id', '')).strip()
    payment_id = str(payload.get('razorpay_payment_id', '')).strip()
    signature = str(payload.get('razorpay_signature', '')).strip()

    if not order_id:
        return JsonResponse({'error': 'Missing Razorpay order identifier.'}, status=400)

    tx = get_object_or_404(
        RazorpayTransaction.objects.select_related('customer', 'invoice', 'booking', 'organization'),
        razorpay_order_id=order_id,
        customer=customer,
        organization=customer.organization,
    )

    try:
        updated_tx, payment, created = verify_and_capture_checkout_payment(
            rzp_tx=tx,
            razorpay_order_id=order_id,
            razorpay_payment_id=payment_id,
            razorpay_signature=signature,
            actor_user=request.user,
        )
    except Exception as exc:
        return JsonResponse({'status': 'failed', 'error': str(exc)}, status=400)

    return JsonResponse({
        'status': 'captured',
        'created': created,
        'receipt_number': payment.receipt_number,
        'payment_id': updated_tx.razorpay_payment_id,
        'amount': f'{updated_tx.amount:.2f}',
        'receipt_url': reverse('dashboard:customer_payment_receipt', args=[payment.pk]),
        'receipt_pdf_url': reverse('dashboard:customer_payment_receipt', args=[payment.pk]) + '?format=pdf',
        'message': f'Payment confirmed! Receipt {payment.receipt_number} generated.',
    })


@role_required(User.Role.CUSTOMER)
@require_POST
def razorpay_payment_failed(request):
    """Safely record a client-reported Razorpay failure for audit without altering paid balances."""
    customer = Customer.objects.filter(user=request.user).first()
    if not customer:
        return JsonResponse({'error': 'Unauthorized.'}, status=403)

    try:
        payload = json.loads(request.body.decode('utf-8')) if request.content_type == 'application/json' else request.POST
    except ValueError:
        return JsonResponse({'error': 'Invalid payload.'}, status=400)

    order_id = str(payload.get('razorpay_order_id', '')).strip()
    if not order_id:
        return JsonResponse({'error': 'Missing order ID.'}, status=400)

    tx = get_object_or_404(
        RazorpayTransaction,
        razorpay_order_id=order_id,
        customer=customer,
        organization=customer.organization,
    )
    updated_tx = record_failed_razorpay_payment(
        tx,
        razorpay_payment_id=str(payload.get('razorpay_payment_id', '')).strip()[:100],
        failure_code=str(payload.get('error_code', '')).strip()[:100],
        failure_reason=str(payload.get('error_description', '')).strip()[:400],
    )
    return JsonResponse({'status': 'recorded', 'gateway_status': updated_tx.gateway_status})


@csrf_exempt
@require_POST
def razorpay_webhook(request):
    """Verified Razorpay webhook receiver handling payment.captured, payment.failed & order.paid."""
    sig = request.headers.get('X-Razorpay-Signature', '')
    event_id = request.headers.get('X-Razorpay-Event-Id', '')
    code, body = process_razorpay_webhook_event(request.body, sig, event_id_header=event_id)
    return JsonResponse(body, status=code)


@role_required(*FINANCE_ROLES)
def razorpay_transactions(request):
    """Accountant & Administrator Razorpay Gateway Monitor & Reconciliation."""
    qs = scope_queryset_to_org(
        RazorpayTransaction.objects.select_related('customer', 'booking', 'invoice', 'payment', 'organization'),
        request,
    )
    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    df_parsed = parse_date_safe(date_from)
    dt_parsed = parse_date_safe(date_to)

    if q:
        qs = qs.filter(
            Q(razorpay_order_id__icontains=q)
            | Q(razorpay_payment_id__icontains=q)
            | Q(receipt_ref__icontains=q)
            | Q(customer__name__icontains=q)
            | Q(invoice__invoice_number__icontains=q)
            | Q(booking__booking_id__icontains=q)
            | Q(payment__receipt_number__icontains=q)
        )
    if status:
        qs = qs.filter(gateway_status=status)
    if df_parsed:
        qs = qs.filter(created_at__date__gte=df_parsed)
    if dt_parsed:
        qs = qs.filter(created_at__date__lte=dt_parsed)

    captured_total = qs.filter(gateway_status=RazorpayTransaction.GatewayStatus.CAPTURED).aggregate(
        total=Sum('amount')
    )['total'] or Decimal('0.00')
    captured_count = qs.filter(gateway_status=RazorpayTransaction.GatewayStatus.CAPTURED).count()
    failed_count = qs.filter(gateway_status=RazorpayTransaction.GatewayStatus.FAILED).count()
    pending_count = qs.filter(
        gateway_status__in=[
            RazorpayTransaction.GatewayStatus.CREATED,
            RazorpayTransaction.GatewayStatus.PENDING,
            RazorpayTransaction.GatewayStatus.AUTHORIZED,
        ]
    ).count()

    webhook_logs = scope_queryset_to_org(
        RazorpayWebhookLog.objects.select_related('organization'),
        request,
    )[:15]
    if request.user.is_super_admin and not get_active_organization(request):
        webhook_logs = RazorpayWebhookLog.objects.select_related('organization').all()[:15]

    paginator = Paginator(qs, 20)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'finance/razorpay_transactions.html', {
        'page_obj': page_obj,
        'status_choices': RazorpayTransaction.GatewayStatus.choices,
        'captured_total': captured_total,
        'captured_count': captured_count,
        'failed_count': failed_count,
        'pending_count': pending_count,
        'webhook_logs': webhook_logs,
        'razorpay_configured': is_razorpay_configured(),
        'webhook_configured': is_webhook_configured(),
        'q': q,
        'status': status,
        'date_from': date_from,
        'date_to': date_to,
    })


@role_required(*FINANCE_ROLES)
@require_POST
def razorpay_reconcile(request, pk):
    """Server-side Razorpay order reconciliation triggered by Finance staff."""
    tx = get_org_object_or_404(RazorpayTransaction, request, pk=pk)
    if not is_razorpay_configured():
        messages.error(request, 'Razorpay credentials are not configured.')
        return redirect('finance:razorpay_transactions')
    try:
        updated_tx, payment, created = reconcile_razorpay_transaction(tx, actor_user=request.user)
        if updated_tx.gateway_status == RazorpayTransaction.GatewayStatus.CAPTURED:
            messages.success(
                request,
                f'Reconciled {updated_tx.razorpay_order_id}: Captured (Receipt {payment.receipt_number}).'
                if created else f'Order {updated_tx.razorpay_order_id} is already captured ({payment.receipt_number}).',
            )
        else:
            messages.info(
                request,
                f'Reconciled {updated_tx.razorpay_order_id}: Current gateway status is {updated_tx.get_gateway_status_display()}.',
            )
    except Exception as exc:
        messages.error(request, f'Reconciliation failed: {exc}')
    return redirect('finance:razorpay_transactions')
