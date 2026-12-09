from datetime import date, timedelta
from decimal import Decimal
from django.core.management.base import BaseCommand
from django.db.models import Sum

from accounts.models import User
from bookings.models import Booking
from expenses.models import Expense
from finance.models import Invoice
from finance.services import run_payment_reminders
from maintenance.predictor import run_maintenance_prediction_alerts
from notifications.models import Notification
from notifications.services import generate_system_reminders, notify_org_staff
from organizations.models import Organization
from trips.models import Trip


class Command(BaseCommand):
    help = 'Run all scheduled reminders (maintenance, expiry, payment, upcoming bookings) and daily summary alerts.'

    def handle(self, *args, **options):
        today = date.today()
        tomorrow = today + timedelta(days=1)
        date_tag = today.strftime('%Y%m%d')

        exp_cnt = generate_system_reminders()
        maint_cnt = run_maintenance_prediction_alerts()
        pay_cnt = run_payment_reminders()

        # Upcoming booking reminders (expected delivery today or tomorrow, not delivered/cancelled)
        booking_cnt = 0
        upcoming_bookings = Booking.objects.filter(
            expected_delivery_date__range=(today, tomorrow),
        ).exclude(status__in=[Booking.Status.DELIVERED, Booking.Status.CANCELLED]).select_related('customer', 'organization')
        for bk in upcoming_bookings:
            uk = f"bk_rem:{bk.pk}:{date_tag}"
            created = notify_org_staff(
                organization=bk.organization,
                title=f"Upcoming Delivery: {bk.booking_id}",
                message=f"Booking {bk.booking_id} ({bk.customer.name}) expected delivery on {bk.expected_delivery_date}. Status: {bk.get_status_display()}.",
                category=Notification.Category.BOOKING,
                link=f"/bookings/{bk.pk}/",
                unique_key_prefix=uk,
            )
            booking_cnt += len(created)

        # Daily analytics summary notification per active organization
        summary_cnt = 0
        for org in Organization.objects.filter(is_active=True):
            rev = Invoice.objects.filter(
                organization=org, invoice_date=today
            ).exclude(status=Invoice.Status.CANCELLED).aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
            exp = Expense.objects.filter(organization=org, expense_date=today).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
            active_trips = Trip.objects.filter(organization=org, status__in=Trip.ACTIVE_STATUSES).count()
            uk = f"daily_sum:{org.pk}:{date_tag}"
            created = notify_org_staff(
                organization=org,
                title=f"Daily Summary ({today})",
                message=f"{org.name}: Active Trips={active_trips}, Today Invoiced=Rs.{rev:.2f}, Today Expenses=Rs.{exp:.2f}.",
                category=Notification.Category.SYSTEM,
                link='/reports/analytics/',
                roles=(User.Role.SUPER_ADMIN, User.Role.ADMIN),
                unique_key_prefix=uk,
            )
            summary_cnt += len(created)

        self.stdout.write(self.style.SUCCESS(
            f'Scheduled automation complete -> Expiry: {exp_cnt}, Maintenance: {maint_cnt}, '
            f'Payments: {pay_cnt}, Bookings: {booking_cnt}, Summaries: {summary_cnt}'
        ))
