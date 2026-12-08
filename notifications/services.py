from datetime import date, timedelta
from django.conf import settings
from django.core.mail import send_mail
from django.db.models import Q
from accounts.models import User
from notifications.models import Notification


def notify_user(recipient, title, message, category=Notification.Category.SYSTEM,
                link='', organization=None, unique_key='', send_email=False):
    """Create an in-app notification (deduplicated if unique_key is given) and optionally email."""
    if not recipient or not recipient.is_active:
        return None
    if unique_key:
        if Notification.objects.filter(recipient=recipient, unique_key=unique_key).exists():
            return None
    notif = Notification.objects.create(
        organization=organization or getattr(recipient, 'organization', None),
        recipient=recipient,
        category=category,
        title=title[:200],
        message=message,
        link=link[:255],
        unique_key=unique_key[:150],
    )
    if send_email and recipient.email and settings.EMAIL_HOST:
        try:
            send_mail(
                subject=f"[Smart-TMS] {title}",
                message=message,
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[recipient.email],
                fail_silently=True,
            )
        except Exception:
            pass
    return notif


def notify_org_staff(organization, title, message, category=Notification.Category.SYSTEM,
                     link='', roles=None, unique_key_prefix=''):
    """Notify relevant staff roles within an organization (plus Super Admins)."""
    if roles is None:
        roles = (
            User.Role.SUPER_ADMIN,
            User.Role.ADMIN,
            User.Role.TRANSPORT_MANAGER,
        )
    qs = User.objects.filter(is_active=True).filter(
        Q(is_superuser=True) | Q(role=User.Role.SUPER_ADMIN) |
        Q(organization=organization, role__in=roles)
    ).distinct()
    created = []
    for user in qs:
        uk = f"{unique_key_prefix}:{user.pk}" if unique_key_prefix else ''
        n = notify_user(
            recipient=user,
            title=title,
            message=message,
            category=category,
            link=link,
            organization=organization,
            unique_key=uk,
        )
        if n:
            created.append(n)
    return created


def generate_system_reminders(organization=None):
    """
    Scan Vehicles, Drivers, Maintenance, and Invoices for upcoming/overdue items
    and create deduplicated daily notifications for relevant staff.
    """
    from vehicles.models import Vehicle
    from drivers.models import Driver
    from maintenance.models import MaintenanceRecord
    from finance.models import Invoice

    today = date.today()
    cutoff_30 = today + timedelta(days=30)
    cutoff_15 = today + timedelta(days=15)
    date_tag = today.strftime('%Y%m%d')
    count = 0

    vehicles_qs = Vehicle.objects.exclude(status=Vehicle.Status.INACTIVE)
    if organization is not None:
        vehicles_qs = vehicles_qs.filter(organization=organization)

    for v in vehicles_qs.select_related('organization'):
        for alert in v.get_expiring_documents(within_days=30):
            status_word = 'EXPIRED' if alert['is_expired'] else f"expires in {alert['days_left']} day(s)"
            uk = f"veh_exp:{v.pk}:{alert['document']}:{date_tag}"
            created = notify_org_staff(
                organization=v.organization,
                title=f"{v.registration_number} {alert['document']} Alert",
                message=f"Vehicle {v.registration_number} ({v.name}) {alert['document']} {status_word} on {alert['expiry_date']}.",
                category=Notification.Category.EXPIRY,
                link=f"/vehicles/{v.pk}/",
                roles=(User.Role.ADMIN, User.Role.TRANSPORT_MANAGER),
                unique_key_prefix=uk,
            )
            count += len(created)

    drivers_qs = Driver.objects.filter(licence_expiry__isnull=False, licence_expiry__lte=cutoff_30).exclude(
        status=Driver.Status.INACTIVE
    )
    if organization is not None:
        drivers_qs = drivers_qs.filter(organization=organization)

    for d in drivers_qs.select_related('organization', 'user'):
        days_left = (d.licence_expiry - today).days
        status_word = 'EXPIRED' if days_left < 0 else f"expires in {days_left} day(s)"
        uk = f"drv_lic:{d.pk}:{date_tag}"
        created = notify_org_staff(
            organization=d.organization,
            title=f"Driver Licence Expiry: {d.full_name}",
            message=f"Driving licence {d.licence_number} for {d.full_name} {status_word} ({d.licence_expiry}).",
            category=Notification.Category.EXPIRY,
            link=f"/drivers/{d.pk}/",
            roles=(User.Role.ADMIN, User.Role.TRANSPORT_MANAGER),
            unique_key_prefix=uk,
        )
        count += len(created)
        if d.user:
            n = notify_user(
                recipient=d.user,
                title="Your Driving Licence Expiry Reminder",
                message=f"Your driving licence {d.licence_number} {status_word} ({d.licence_expiry}). Please renew it.",
                category=Notification.Category.EXPIRY,
                link="/driver-portal/",
                organization=d.organization,
                unique_key=f"{uk}:self",
            )
            if n:
                count += 1

    maint_qs = MaintenanceRecord.objects.filter(
        next_service_date__isnull=False,
        next_service_date__lte=cutoff_15,
    ).select_related('vehicle', 'organization')
    if organization is not None:
        maint_qs = maint_qs.filter(organization=organization)

    for m in maint_qs:
        days_left = (m.next_service_date - today).days
        status_word = 'OVERDUE' if days_left < 0 else f"due in {days_left} day(s)"
        uk = f"maint_due:{m.pk}:{date_tag}"
        created = notify_org_staff(
            organization=m.organization,
            title=f"Maintenance Due: {m.vehicle.registration_number}",
            message=f"Next service for {m.vehicle.registration_number} is {status_word} ({m.next_service_date}).",
            category=Notification.Category.MAINTENANCE,
            link=f"/maintenance/",
            roles=(User.Role.ADMIN, User.Role.TRANSPORT_MANAGER),
            unique_key_prefix=uk,
        )
        count += len(created)

    inv_qs = Invoice.objects.filter(
        status__in=[Invoice.Status.UNPAID, Invoice.Status.PARTIALLY_PAID],
        due_date__isnull=False,
        due_date__lte=today,
        pending_amount__gt=0,
    ).select_related('customer', 'customer__user', 'organization')
    if organization is not None:
        inv_qs = inv_qs.filter(organization=organization)

    for inv in inv_qs:
        uk = f"inv_due:{inv.pk}:{date_tag}"
        created = notify_org_staff(
            organization=inv.organization,
            title=f"Pending Payment: {inv.invoice_number}",
            message=f"Invoice {inv.invoice_number} for {inv.customer.name} has Rs.{inv.pending_amount} overdue since {inv.due_date}.",
            category=Notification.Category.PAYMENT,
            link=f"/finance/invoices/{inv.pk}/",
            roles=(User.Role.ADMIN, User.Role.ACCOUNTANT),
            unique_key_prefix=uk,
        )
        count += len(created)
        if inv.customer.user:
            n = notify_user(
                recipient=inv.customer.user,
                title=f"Payment Reminder: {inv.invoice_number}",
                message=f"Invoice {inv.invoice_number} has an outstanding balance of Rs.{inv.pending_amount} due {inv.due_date}.",
                category=Notification.Category.PAYMENT,
                link=f"/customer-portal/invoices/{inv.pk}/",
                organization=inv.organization,
                unique_key=f"{uk}:cust",
            )
            if n:
                count += 1

    return count
