import uuid
from decimal import Decimal
from django.db import models
from django.utils import timezone


def generate_booking_id():
    today_str = timezone.localdate().strftime('%Y%m%d')
    prefix = f"BK-{today_str}-"
    last = Booking.objects.filter(booking_id__startswith=prefix).order_by('-booking_id').first()
    if last:
        try:
            seq = int(last.booking_id.split('-')[-1]) + 1
        except (ValueError, IndexError):
            seq = 1
    else:
        seq = 1
    return f"{prefix}{seq:04d}"


class Booking(models.Model):
    """Transport booking request and assignment record (separate from Trip)."""

    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        CONFIRMED = 'confirmed', 'Confirmed'
        VEHICLE_ASSIGNED = 'vehicle_assigned', 'Vehicle Assigned'
        IN_TRANSIT = 'in_transit', 'In Transit'
        DELIVERED = 'delivered', 'Delivered'
        CANCELLED = 'cancelled', 'Cancelled'

    class WeightUnit(models.TextChoices):
        TONS = 'Tons', 'Tons'
        KG = 'KG', 'KG'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='bookings',
    )
    branch = models.ForeignKey(
        'organizations.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='bookings',
    )
    booking_id = models.CharField(
        max_length=30,
        unique=True,
        editable=False,
        db_index=True,
    )
    tracking_token = models.CharField(
        max_length=32,
        unique=True,
        editable=False,
        db_index=True,
    )
    customer = models.ForeignKey(
        'customers.Customer',
        on_delete=models.PROTECT,
        related_name='bookings',
    )
    booking_date = models.DateField(default=timezone.localdate, db_index=True)
    pickup_address = models.TextField()
    pickup_lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    pickup_lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    delivery_address = models.TextField()
    delivery_lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    delivery_lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    estimated_distance_km = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )
    material_description = models.CharField(max_length=255)
    weight = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    weight_unit = models.CharField(
        max_length=10,
        choices=WeightUnit.choices,
        default=WeightUnit.TONS,
    )
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('1.00'))

    transport_charges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    loading_charges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    unloading_charges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    other_charges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    total_charges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))

    advance_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    remaining_balance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))

    expected_delivery_date = models.DateField(null=True, blank=True, db_index=True)
    assigned_vehicle = models.ForeignKey(
        'vehicles.Vehicle',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='bookings',
    )
    assigned_driver = models.ForeignKey(
        'drivers.Driver',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='bookings',
    )
    status = models.CharField(
        max_length=25,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    special_instructions = models.TextField(blank=True)
    cancellation_reason = models.TextField(blank=True)
    created_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_bookings',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-booking_date', '-created_at']

    @property
    def loading_unloading_total(self):
        return ((self.loading_charges or Decimal('0.00')) + (self.unloading_charges or Decimal('0.00'))).quantize(Decimal('0.01'))

    @property
    def payment_status_label(self):
        if self.status == self.Status.CANCELLED:
            return 'Cancelled'
        if self.total_charges > Decimal('0.00') and self.remaining_balance <= Decimal('0.00'):
            return 'Paid'
        if (self.advance_amount or Decimal('0.00')) > Decimal('0.00'):
            return 'Partially Paid'
        return 'Unpaid'

    def sync_payments(self):
        """Recompute advance_amount and remaining_balance from completed customer payments."""
        if not self.pk:
            return
        from finance.models import Payment
        completed = self.payments.filter(
            party_type=Payment.PartyType.CUSTOMER,
            status=Payment.Status.COMPLETED,
        )
        received = completed.exclude(
            payment_category=Payment.Category.REFUND,
        ).aggregate(total=models.Sum('amount'))['total'] or Decimal('0.00')
        refunds = completed.filter(
            payment_category=Payment.Category.REFUND,
        ).aggregate(total=models.Sum('amount'))['total'] or Decimal('0.00')
        self.advance_amount = max(received - refunds, Decimal('0.00')).quantize(Decimal('0.01'))
        self.recalculate_totals()

    def recalculate_totals(self):
        self.total_charges = (
            (self.transport_charges or Decimal('0.00'))
            + (self.loading_charges or Decimal('0.00'))
            + (self.unloading_charges or Decimal('0.00'))
            + (self.other_charges or Decimal('0.00'))
        )
        self.remaining_balance = max(
            self.total_charges - (self.advance_amount or Decimal('0.00')),
            Decimal('0.00'),
        )

    def save(self, *args, **kwargs):
        if not self.booking_id:
            self.booking_id = generate_booking_id()
        if not self.tracking_token:
            self.tracking_token = uuid.uuid4().hex[:16].upper()
        self.recalculate_totals()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.booking_id} - {self.customer.name}"


class CustomerFeedback(models.Model):
    """Complaints and feedback submitted by customers via the Customer Portal."""

    class FeedbackType(models.TextChoices):
        COMPLAINT = 'complaint', 'Complaint'
        FEEDBACK = 'feedback', 'Feedback'
        SUGGESTION = 'suggestion', 'Suggestion'

    class Status(models.TextChoices):
        OPEN = 'open', 'Open'
        IN_REVIEW = 'in_review', 'In Review'
        RESOLVED = 'resolved', 'Resolved'
        CLOSED = 'closed', 'Closed'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='customer_feedbacks',
    )
    customer = models.ForeignKey(
        'customers.Customer',
        on_delete=models.CASCADE,
        related_name='feedbacks',
    )
    booking = models.ForeignKey(
        Booking,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='feedbacks',
    )
    feedback_type = models.CharField(
        max_length=20,
        choices=FeedbackType.choices,
        default=FeedbackType.FEEDBACK,
    )
    subject = models.CharField(max_length=200)
    message = models.TextField()
    rating = models.PositiveSmallIntegerField(null=True, blank=True)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.OPEN,
        db_index=True,
    )
    admin_response = models.TextField(blank=True)
    resolved_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='resolved_feedbacks',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.get_feedback_type_display()} - {self.subject}"
