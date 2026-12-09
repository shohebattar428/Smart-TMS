from datetime import date, timedelta
from decimal import Decimal
from django.db.models import Sum
from django.utils import timezone

from accounts.models import User
from accounts.permissions import scope_queryset_to_org
from accounts.utils import parse_date_safe
from expenses.models import Expense
from finance.models import Invoice, Payment, PaymentReminderConfig
from notifications.models import Notification
from notifications.services import notify_org_staff, notify_user


def get_or_create_reminder_config(organization):
    cfg, _ = PaymentReminderConfig.objects.get_or_create(organization=organization)
    return cfg


def build_cash_flow_ledger(request, date_from='', date_to='', opening_balance=Decimal('0.00')):
    """
    Build chronological cash flow entries from actual recorded Payment and Expense rows.
    Avoids double counting driver/owner payouts already synced to Expense.
    """
    inflow_qs = scope_queryset_to_org(
        Payment.objects.filter(
            party_type=Payment.PartyType.CUSTOMER,
            status=Payment.Status.COMPLETED,
        ).exclude(payment_category=Payment.Category.REFUND).select_related('customer', 'invoice'),
        request,
    )
    refund_qs = scope_queryset_to_org(
        Payment.objects.filter(
            party_type=Payment.PartyType.CUSTOMER,
            status=Payment.Status.COMPLETED,
            payment_category=Payment.Category.REFUND,
        ).select_related('customer', 'invoice'),
        request,
    )
    driver_adv_qs = scope_queryset_to_org(
        Payment.objects.filter(
            party_type=Payment.PartyType.DRIVER,
            status=Payment.Status.COMPLETED,
            payment_category=Payment.Category.ADVANCE,
        ).select_related('driver'),
        request,
    )
    exp_qs = scope_queryset_to_org(
        Expense.objects.select_related('vehicle', 'trip'),
        request,
    )

    df_parsed = parse_date_safe(date_from)
    dt_parsed = parse_date_safe(date_to)
    if df_parsed:
        inflow_qs = inflow_qs.filter(payment_date__gte=df_parsed)
        refund_qs = refund_qs.filter(payment_date__gte=df_parsed)
        driver_adv_qs = driver_adv_qs.filter(payment_date__gte=df_parsed)
        exp_qs = exp_qs.filter(expense_date__gte=df_parsed)
    if dt_parsed:
        inflow_qs = inflow_qs.filter(payment_date__lte=dt_parsed)
        refund_qs = refund_qs.filter(payment_date__lte=dt_parsed)
        driver_adv_qs = driver_adv_qs.filter(payment_date__lte=dt_parsed)
        exp_qs = exp_qs.filter(expense_date__lte=dt_parsed)

    entries = []
    for p in inflow_qs:
        entries.append({
            'date': p.payment_date,
            'created_at': p.created_at,
            'direction': 'Inflow',
            'category': p.get_payment_category_display(),
            'reference': p.receipt_number,
            'party': p.customer.name if p.customer else '-',
            'description': f"{p.get_payment_method_display()} ({p.invoice.invoice_number if p.invoice else 'Direct'})",
            'received': p.amount,
            'paid': Decimal('0.00'),
        })
    for p in refund_qs:
        entries.append({
            'date': p.payment_date,
            'created_at': p.created_at,
            'direction': 'Outflow',
            'category': 'Customer Refund',
            'reference': p.receipt_number,
            'party': p.customer.name if p.customer else '-',
            'description': p.notes or 'Customer Refund',
            'received': Decimal('0.00'),
            'paid': p.amount,
        })
    for p in driver_adv_qs:
        entries.append({
            'date': p.payment_date,
            'created_at': p.created_at,
            'direction': 'Outflow',
            'category': 'Driver Advance',
            'reference': p.receipt_number,
            'party': p.driver.full_name if p.driver else '-',
            'description': p.notes or 'Driver Advance',
            'received': Decimal('0.00'),
            'paid': p.amount,
        })
    for e in exp_qs:
        entries.append({
            'date': e.expense_date,
            'created_at': e.created_at,
            'direction': 'Outflow',
            'category': e.get_category_display(),
            'reference': e.reference_number or f'EXP-{e.pk}',
            'party': e.vehicle.registration_number if e.vehicle else 'Operations',
            'description': e.description[:70] or e.get_category_display(),
            'received': Decimal('0.00'),
            'paid': e.amount,
        })

    entries.sort(key=lambda r: (r['date'], r['created_at']))
    running = opening_balance
    total_received = Decimal('0.00')
    total_paid = Decimal('0.00')
    for row in entries:
        total_received += row['received']
        total_paid += row['paid']
        running += row['received'] - row['paid']
        row['balance'] = running

    return {
        'entries': entries,
        'opening_balance': opening_balance,
        'total_received': total_received,
        'total_paid': total_paid,
        'net_cash_flow': total_received - total_paid,
        'closing_balance': running,
    }


def run_payment_reminders(organization=None):
    """
    Generate upcoming, due-today, and overdue payment reminders per PaymentReminderConfig.
    Respects configured frequency window to prevent duplicate notifications.
    """
    today = date.today()
    inv_qs = Invoice.objects.filter(
        status__in=[Invoice.Status.UNPAID, Invoice.Status.PARTIALLY_PAID],
        due_date__isnull=False,
        pending_amount__gt=0,
    ).select_related('customer', 'customer__user', 'organization')
    if organization is not None:
        inv_qs = inv_qs.filter(organization=organization)

    cfg_cache = {}
    created_count = 0
    for inv in inv_qs:
        if inv.organization_id not in cfg_cache:
            cfg_cache[inv.organization_id] = get_or_create_reminder_config(inv.organization)
        cfg = cfg_cache[inv.organization_id]

        days_diff = (inv.due_date - today).days
        if days_diff < 0:
            overdue_days = abs(days_diff)
            bucket = overdue_days // max(cfg.overdue_repeat_days, 1)
            stage = 'overdue'
            uk_base = f"pay_rem:overdue:{inv.pk}:b{bucket}"
            title = f"Overdue Payment ({overdue_days}d): {inv.invoice_number}"
            msg = (
                f"Invoice {inv.invoice_number} for {inv.customer.name} has Rs.{inv.pending_amount} "
                f"overdue by {overdue_days} day(s) (Due: {inv.due_date})."
            )
        elif days_diff == 0:
            stage = 'due_today'
            uk_base = f"pay_rem:today:{inv.pk}:{today.strftime('%Y%m%d')}"
            title = f"Payment Due Today: {inv.invoice_number}"
            msg = f"Invoice {inv.invoice_number} for {inv.customer.name} (Rs.{inv.pending_amount}) is due today ({inv.due_date})."
        elif days_diff <= cfg.upcoming_days_before:
            stage = 'upcoming'
            uk_base = f"pay_rem:upcoming:{inv.pk}:{inv.due_date.strftime('%Y%m%d')}"
            title = f"Upcoming Payment Due in {days_diff}d: {inv.invoice_number}"
            msg = f"Invoice {inv.invoice_number} for {inv.customer.name} (Rs.{inv.pending_amount}) is due on {inv.due_date}."
        else:
            continue

        if cfg.enable_in_app:
            created = notify_org_staff(
                organization=inv.organization,
                title=title,
                message=msg,
                category=Notification.Category.PAYMENT,
                link=f"/finance/invoices/{inv.pk}/",
                roles=(User.Role.ADMIN, User.Role.ACCOUNTANT),
                unique_key_prefix=uk_base,
            )
            created_count += len(created)
            if inv.customer.user:
                cust_n = notify_user(
                    recipient=inv.customer.user,
                    title=title,
                    message=msg,
                    category=Notification.Category.PAYMENT,
                    link=f"/customer-portal/invoices/{inv.pk}/",
                    organization=inv.organization,
                    unique_key=f"{uk_base}:cust",
                    send_email=cfg.enable_email,
                )
                if cust_n:
                    created_count += 1
    return created_count
