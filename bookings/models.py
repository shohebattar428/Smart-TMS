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

    class GoodsCategory(models.TextChoices):
        GENERAL = 'general', 'General Cargo'
        FMCG = 'fmcg', 'FMCG & Retail'
        ELECTRONICS = 'electronics', 'Electronics & Appliances'
        INDUSTRIAL = 'industrial', 'Industrial & Machinery'
        CONSTRUCTION = 'construction', 'Construction Materials'
        AGRO = 'agro', 'Agricultural & Perishable'
        PHARMA = 'pharma', 'Pharma & Cold Chain'
        CHEMICALS = 'chemicals', 'Chemicals & Hazmat'
        FURNITURE = 'furniture', 'Furniture & Household'

    class DeliveryPriority(models.TextChoices):
        STANDARD = 'standard', 'Standard Delivery'
        EARLY = 'early', 'Early Delivery'
        EXPRESS = 'express', 'Express / Urgent Delivery'
        SCHEDULED = 'scheduled', 'Scheduled Delivery'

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
    goods_category = models.CharField(
        max_length=30,
        choices=GoodsCategory.choices,
        default=GoodsCategory.GENERAL,
    )
    cargo_volume_cbm = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    is_fragile = models.BooleanField(default=False)
    special_handling = models.CharField(max_length=200, blank=True)
    loading_required = models.BooleanField(default=True)
    unloading_required = models.BooleanField(default=True)
    extra_stops_count = models.PositiveSmallIntegerField(default=0)
    extra_stop_details = models.CharField(max_length=255, blank=True)

    pickup_date = models.DateField(null=True, blank=True, db_index=True)
    pickup_time_slot = models.CharField(max_length=40, blank=True)
    pickup_contact_name = models.CharField(max_length=120, blank=True)
    pickup_contact_phone = models.CharField(max_length=20, blank=True)
    delivery_contact_name = models.CharField(max_length=120, blank=True)
    delivery_contact_phone = models.CharField(max_length=20, blank=True)
    delivery_priority = models.CharField(
        max_length=20,
        choices=DeliveryPriority.choices,
        default=DeliveryPriority.STANDARD,
        db_index=True,
    )
    requested_vehicle = models.ForeignKey(
        'vehicles.Vehicle',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='requested_bookings',
    )

    transport_charges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    loading_charges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    unloading_charges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    priority_surcharge = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    handling_charges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    waiting_charges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    extra_stop_charges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    estimated_toll_charges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    other_charges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    total_charges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    pricing_is_estimated = models.BooleanField(default=True)
    pricing_snapshot = models.JSONField(default=dict, blank=True)

    advance_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    remaining_balance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))

    expected_delivery_date = models.DateField(null=True, blank=True, db_index=True)
    estimated_delivery_at = models.DateTimeField(null=True, blank=True)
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
    cancellation_fee = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    terms_accepted = models.BooleanField(default=False)
    source_booking = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='repeat_bookings',
    )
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
        gross = (
            (self.transport_charges or Decimal('0.00'))
            + (self.loading_charges or Decimal('0.00'))
            + (self.unloading_charges or Decimal('0.00'))
            + (self.priority_surcharge or Decimal('0.00'))
            + (self.handling_charges or Decimal('0.00'))
            + (self.waiting_charges or Decimal('0.00'))
            + (self.extra_stop_charges or Decimal('0.00'))
            + (self.estimated_toll_charges or Decimal('0.00'))
            + (self.tax_amount or Decimal('0.00'))
            + (self.other_charges or Decimal('0.00'))
            - (self.discount_amount or Decimal('0.00'))
        )
        self.total_charges = max(gross, Decimal('0.00')).quantize(Decimal('0.01'))
        self.remaining_balance = max(
            self.total_charges - (self.advance_amount or Decimal('0.00')),
            Decimal('0.00'),
        ).quantize(Decimal('0.01'))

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
    vehicle_condition_rating = models.PositiveSmallIntegerField(null=True, blank=True)
    driver_behavior_rating = models.PositiveSmallIntegerField(null=True, blank=True)
    delivery_timing_rating = models.PositiveSmallIntegerField(null=True, blank=True)
    is_delivery_review = models.BooleanField(default=False, db_index=True)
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


class TransportPricingConfig(models.Model):
    """Organization-scoped pricing, priority rules, taxes, and cancellation policy."""

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='pricing_configs',
    )
    name = models.CharField(max_length=120, default='Standard Commercial Tariff')
    is_active = models.BooleanField(default=True, db_index=True)
    effective_from = models.DateField(null=True, blank=True, db_index=True)
    effective_to = models.DateField(null=True, blank=True, db_index=True)

    default_base_rate = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('1500.00'))
    default_per_km_rate = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('25.00'))
    default_min_charge = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('2000.00'))

    loading_fee = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('300.00'))
    unloading_fee = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('300.00'))
    fragile_handling_fee = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('250.00'))
    waiting_charge_per_hour = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('200.00'))
    extra_stop_charge = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('400.00'))
    toll_rate_per_km = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('1.50'))

    early_delivery_surcharge = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('500.00'))
    express_delivery_surcharge = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('1000.00'))
    scheduled_delivery_surcharge = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('200.00'))

    standard_avg_speed_kmph = models.PositiveSmallIntegerField(default=40)
    early_speed_multiplier = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('1.25'))
    express_speed_multiplier = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('1.45'))
    early_min_lead_hours = models.PositiveSmallIntegerField(default=6)
    express_min_lead_hours = models.PositiveSmallIntegerField(default=3)
    require_available_driver_for_priority = models.BooleanField(default=True)

    tax_rate_percent = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('5.00'))
    bulk_weight_threshold_tons = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('10.00'))
    bulk_discount_percent = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'))

    free_cancellation_hours = models.PositiveSmallIntegerField(default=24)
    pending_cancellation_fee = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    confirmed_cancellation_fee = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('500.00'))
    cancellation_policy_text = models.TextField(
        blank=True,
        default=(
            'Pending bookings may be cancelled directly. Confirmed or assigned bookings '
            'require dispatch approval and may incur the configured cancellation charge.'
        ),
    )
    customer_booking_terms = models.TextField(
        blank=True,
        default=(
            '1. Displayed charges are estimated based on configured rates, declared weight, and route distance.\n'
            '2. Final billing may adjust if actual distance, waiting hours, extra stops, or tolls differ.\n'
            '3. Vehicle assignment and delivery slots are subject to dispatch confirmation.'
        ),
    )
    updated_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='updated_pricing_configs',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_active', '-updated_at']

    def __str__(self):
        return f"{self.organization.code} - {self.name}"


class VehicleCategoryRate(models.Model):
    """Per-vehicle-category commercial tariff inside a TransportPricingConfig."""

    pricing_config = models.ForeignKey(
        TransportPricingConfig,
        on_delete=models.CASCADE,
        related_name='category_rates',
    )
    vehicle_type = models.CharField(max_length=20)
    base_rate = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('1500.00'))
    per_km_rate = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('25.00'))
    min_booking_charge = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('2000.00'))
    loading_charge = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('300.00'))
    unloading_charge = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('300.00'))
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['vehicle_type']
        constraints = [
            models.UniqueConstraint(
                fields=['pricing_config', 'vehicle_type'],
                name='uniq_cat_rate_per_config',
            ),
        ]

    def __str__(self):
        return f"{self.pricing_config.organization.code} - {self.vehicle_type}"


def generate_draft_reference():
    today_str = timezone.localdate().strftime('%Y%m%d')
    prefix = f"DRF-{today_str}-"
    last = BookingDraft.objects.filter(draft_reference__startswith=prefix).order_by('-draft_reference').first()
    if last:
        try:
            seq = int(last.draft_reference.split('-')[-1]) + 1
        except (ValueError, IndexError):
            seq = 1
    else:
        seq = 1
    return f"{prefix}{seq:04d}"


class BookingDraft(models.Model):
    """Saved unsubmitted customer booking wizard configuration."""

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='booking_drafts',
    )
    customer = models.ForeignKey(
        'customers.Customer',
        on_delete=models.CASCADE,
        related_name='booking_drafts',
    )
    draft_reference = models.CharField(max_length=30, unique=True, editable=False, db_index=True)
    current_step = models.PositiveSmallIntegerField(default=1)
    form_data = models.JSONField(default=dict, blank=True)
    requested_vehicle = models.ForeignKey(
        'vehicles.Vehicle',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='booking_drafts',
    )
    delivery_priority = models.CharField(
        max_length=20,
        choices=Booking.DeliveryPriority.choices,
        default=Booking.DeliveryPriority.STANDARD,
    )
    estimated_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    pricing_snapshot = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='booking_drafts',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']

    def save(self, *args, **kwargs):
        if not self.draft_reference:
            self.draft_reference = generate_draft_reference()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.draft_reference} - {self.customer.name}"


class BookingChangeRequest(models.Model):
    """Customer-requested booking modification or cancellation awaiting staff review."""

    class RequestType(models.TextChoices):
        MODIFICATION = 'modification', 'Booking Modification'
        CANCELLATION = 'cancellation', 'Cancellation Request'

    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending Staff Review'
        APPROVED = 'approved', 'Approved'
        REJECTED = 'rejected', 'Rejected'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='booking_change_requests',
    )
    booking = models.ForeignKey(
        Booking,
        on_delete=models.CASCADE,
        related_name='change_requests',
    )
    customer = models.ForeignKey(
        'customers.Customer',
        on_delete=models.CASCADE,
        related_name='booking_change_requests',
    )
    request_type = models.CharField(
        max_length=20,
        choices=RequestType.choices,
        default=RequestType.MODIFICATION,
        db_index=True,
    )
    reason = models.TextField()
    requested_changes = models.JSONField(default=dict, blank=True)
    estimated_fee_impact = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    staff_remarks = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reviewed_booking_changes',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.booking.booking_id} - {self.get_request_type_display()} ({self.get_status_display()})"


class BookingDocument(models.Model):
    """Private supporting shipment document attached to a booking (served via secure_media)."""

    class DocType(models.TextChoices):
        PACKING_LIST = 'packing_list', 'Packing List'
        EWAY_BILL = 'eway_bill', 'E-Way Bill / Permit'
        INVOICE_COPY = 'invoice_copy', 'Commercial Invoice'
        DELIVERY_NOTE = 'delivery_note', 'Delivery / Handling Note'
        OTHER = 'other', 'Other Supporting Document'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='booking_documents',
    )
    booking = models.ForeignKey(
        Booking,
        on_delete=models.CASCADE,
        related_name='documents',
    )
    uploaded_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='uploaded_booking_documents',
    )
    title = models.CharField(max_length=150)
    doc_type = models.CharField(
        max_length=25,
        choices=DocType.choices,
        default=DocType.OTHER,
    )
    file = models.FileField(upload_to='bookings/documents/')
    notes = models.CharField(max_length=255, blank=True)
    is_customer_visible = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.booking.booking_id} - {self.title}"


class CustomerFavoriteRoute(models.Model):
    """Customer-saved recurring pickup/delivery lane & default booking preferences."""

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='customer_favorite_routes',
    )
    customer = models.ForeignKey(
        'customers.Customer',
        on_delete=models.CASCADE,
        related_name='favorite_routes',
    )
    label = models.CharField(max_length=120)
    pickup_address = models.TextField()
    delivery_address = models.TextField()
    estimated_distance_km = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    preferred_goods_category = models.CharField(
        max_length=30,
        choices=Booking.GoodsCategory.choices,
        default=Booking.GoodsCategory.GENERAL,
    )
    preferred_priority = models.CharField(
        max_length=20,
        choices=Booking.DeliveryPriority.choices,
        default=Booking.DeliveryPriority.STANDARD,
    )
    default_loading_required = models.BooleanField(default=True)
    default_unloading_required = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.customer.name} - {self.label}"
