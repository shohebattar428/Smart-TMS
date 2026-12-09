from decimal import Decimal
from django.db import models
from django.utils import timezone


def generate_trip_id():
    today_str = timezone.localdate().strftime('%Y%m%d')
    prefix = f"TR-{today_str}-"
    last = Trip.objects.filter(trip_id__startswith=prefix).order_by('-trip_id').first()
    if last:
        try:
            seq = int(last.trip_id.split('-')[-1]) + 1
        except (ValueError, IndexError):
            seq = 1
    else:
        seq = 1
    return f"{prefix}{seq:04d}"


class Trip(models.Model):
    """Operational trip executing a booking with vehicle, driver, KM, and proof."""

    class Status(models.TextChoices):
        SCHEDULED = 'scheduled', 'Scheduled'
        IN_TRANSIT = 'in_transit', 'In Transit'
        LOADING = 'loading', 'Loading'
        UNLOADING = 'unloading', 'Unloading'
        COMPLETED = 'completed', 'Completed'
        CANCELLED = 'cancelled', 'Cancelled'

    ACTIVE_STATUSES = (
        Status.SCHEDULED,
        Status.IN_TRANSIT,
        Status.LOADING,
        Status.UNLOADING,
    )

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='trips',
    )
    branch = models.ForeignKey(
        'organizations.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='trips',
    )
    trip_id = models.CharField(
        max_length=30,
        unique=True,
        editable=False,
        db_index=True,
    )
    booking = models.ForeignKey(
        'bookings.Booking',
        on_delete=models.PROTECT,
        related_name='trips',
    )
    vehicle = models.ForeignKey(
        'vehicles.Vehicle',
        on_delete=models.PROTECT,
        related_name='trips',
    )
    driver = models.ForeignKey(
        'drivers.Driver',
        on_delete=models.PROTECT,
        related_name='trips',
    )
    starting_location = models.CharField(max_length=255)
    destination = models.CharField(max_length=255)
    start_time = models.DateTimeField(null=True, blank=True, db_index=True)
    expected_arrival = models.DateTimeField(null=True, blank=True)
    actual_arrival = models.DateTimeField(null=True, blank=True)
    starting_km = models.PositiveIntegerField(default=0)
    ending_km = models.PositiveIntegerField(null=True, blank=True)
    total_distance = models.PositiveIntegerField(default=0)
    loading_details = models.TextField(blank=True)
    unloading_details = models.TextField(blank=True)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.SCHEDULED,
        db_index=True,
    )
    delivery_proof = models.ImageField(
        upload_to='trips/delivery_proofs/',
        blank=True,
        null=True,
    )
    customer_signature = models.ImageField(
        upload_to='trips/signatures/',
        blank=True,
        null=True,
    )
    customer_confirmed = models.BooleanField(default=False)
    confirmed_by_name = models.CharField(max_length=150, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_trips',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def recalculate_distance(self):
        if self.ending_km is not None and self.ending_km >= self.starting_km:
            self.total_distance = self.ending_km - self.starting_km
        else:
            self.total_distance = 0

    def save(self, *args, **kwargs):
        if not self.trip_id:
            self.trip_id = generate_trip_id()
        self.recalculate_distance()
        super().save(*args, **kwargs)

    @property
    def total_expenses(self):
        """Sum all linked Expense records for this trip (no double counting)."""
        agg = self.expenses.aggregate(total=models.Sum('amount'))
        return agg['total'] or Decimal('0.00')

    @property
    def trip_income(self):
        """
        Determine trip income from linked booking/invoices without double-counting.
        If the booking has non-cancelled invoices, use the booking's non-tax invoice subtotal
        split across non-cancelled trips on that booking; otherwise use booking.total_charges
        split across non-cancelled trips on that booking.
        """
        if not self.booking_id or self.status == self.Status.CANCELLED:
            return Decimal('0.00')
        active_trip_count = self.booking.trips.exclude(status=self.Status.CANCELLED).count() or 1
        direct_invoices = self.invoices.exclude(status='cancelled')
        if direct_invoices.exists():
            agg = direct_invoices.aggregate(total=models.Sum('subtotal'))
            return agg['total'] or Decimal('0.00')
        booking_invoices = self.booking.invoices.exclude(status='cancelled').filter(trip__isnull=True)
        if booking_invoices.exists():
            agg = booking_invoices.aggregate(total=models.Sum('subtotal'))
            base = agg['total'] or Decimal('0.00')
            return (base / Decimal(active_trip_count)).quantize(Decimal('0.01'))
        base = self.booking.total_charges or Decimal('0.00')
        return (base / Decimal(active_trip_count)).quantize(Decimal('0.01'))

    @property
    def net_profit(self):
        return self.trip_income - self.total_expenses

    def __str__(self):
        return f"{self.trip_id} ({self.vehicle.registration_number})"


class TripLocationLog(models.Model):
    """Real GPS location logs submitted for a trip (never fabricated)."""

    class Source(models.TextChoices):
        MANUAL = 'manual', 'Manual Update'
        DRIVER_PORTAL = 'driver_portal', 'Driver Portal'
        GPS_DEVICE = 'gps_device', 'GPS Hardware Device'
        API = 'api', 'External API'

    trip = models.ForeignKey(
        Trip,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='location_logs',
    )
    vehicle = models.ForeignKey(
        'vehicles.Vehicle',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='location_logs',
    )
    latitude = models.DecimalField(max_digits=9, decimal_places=6)
    longitude = models.DecimalField(max_digits=9, decimal_places=6)
    speed_kmh = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    heading_deg = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    odometer_km = models.PositiveIntegerField(null=True, blank=True)
    source = models.CharField(
        max_length=20,
        choices=Source.choices,
        default=Source.MANUAL,
        db_index=True,
    )
    location_note = models.CharField(max_length=255, blank=True)
    recorded_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='recorded_locations',
    )
    recorded_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-recorded_at']

    def save(self, *args, **kwargs):
        if self.trip_id and not self.vehicle_id:
            self.vehicle_id = self.trip.vehicle_id
        super().save(*args, **kwargs)

    def __str__(self):
        ref = self.trip.trip_id if self.trip_id else (self.vehicle.registration_number if self.vehicle_id else 'Unassigned')
        return f"{ref} @ ({self.latitude}, {self.longitude})"


class VehicleGPSTracker(models.Model):
    """Registered GPS tracking device mapping for authenticated telemetry ingestion."""

    vehicle = models.OneToOneField(
        'vehicles.Vehicle',
        on_delete=models.CASCADE,
        related_name='gps_tracker',
    )
    device_id = models.CharField(max_length=80, unique=True, db_index=True)
    device_name = models.CharField(max_length=120, blank=True)
    api_key_hash = models.CharField(max_length=64)
    is_active = models.BooleanField(default=True, db_index=True)
    last_ping_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.device_id} -> {self.vehicle.registration_number}"
