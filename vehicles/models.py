from datetime import date, timedelta
from decimal import Decimal
from django.db import models


class Vehicle(models.Model):
    """Fleet vehicle with registration, documents, ownership, and status."""

    class VehicleType(models.TextChoices):
        TRUCK = 'truck', 'Truck'
        HEAVY_TRUCK = 'heavy_truck', 'Heavy Truck'
        CONTAINER = 'container', 'Container'
        TEMPO = 'tempo', 'Tempo'
        PICKUP = 'pickup', 'Pickup'
        TRAILER = 'trailer', 'Trailer'
        OTHER = 'other', 'Other'

    class OwnershipType(models.TextChoices):
        OWN = 'own', 'Own Vehicle'
        RENTED = 'rented', 'Rented / Attached Vehicle'

    class Status(models.TextChoices):
        AVAILABLE = 'available', 'Available'
        ON_TRIP = 'on_trip', 'On Trip'
        MAINTENANCE = 'maintenance', 'Maintenance'
        INACTIVE = 'inactive', 'Inactive'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='vehicles',
    )
    branch = models.ForeignKey(
        'organizations.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='vehicles',
    )
    registration_number = models.CharField(max_length=30, db_index=True)
    name = models.CharField(max_length=150)
    vehicle_type = models.CharField(
        max_length=20,
        choices=VehicleType.choices,
        default=VehicleType.TRUCK,
        db_index=True,
    )
    brand = models.CharField(max_length=100, blank=True)
    model_name = models.CharField(max_length=100, blank=True)
    manufacturing_year = models.PositiveIntegerField(null=True, blank=True)
    ownership_type = models.CharField(
        max_length=15,
        choices=OwnershipType.choices,
        default=OwnershipType.OWN,
        db_index=True,
    )
    owner_name = models.CharField(max_length=150, blank=True)
    owner_phone = models.CharField(max_length=20, blank=True)
    owner_address = models.TextField(blank=True)
    owner_rate_per_trip = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    capacity_tons = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Loading capacity in Tons',
    )
    body_type = models.CharField(
        max_length=60,
        blank=True,
        help_text='Body configuration e.g. Closed Container, Open Body, Flatbed, Refrigerated',
    )
    cargo_volume_cbm = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        help_text='Internal cargo volume capacity in CBM',
    )
    suitable_goods_categories = models.CharField(
        max_length=255,
        blank=True,
        help_text='Comma-separated suitable goods categories (e.g. general,fmcg,electronics)',
    )
    base_rate_override = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        help_text='Optional customer booking base rate override (Rs.)',
    )
    per_km_rate_override = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text='Optional customer booking per-KM rate override (Rs.)',
    )
    min_charge_override = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        help_text='Optional customer booking minimum charge override (Rs.)',
    )
    supports_early_delivery = models.BooleanField(default=True)
    supports_express_delivery = models.BooleanField(default=True)
    current_odometer = models.PositiveIntegerField(default=0)
    image = models.ImageField(upload_to='vehicles/images/', blank=True, null=True)

    # Registration Certificate (RC)
    rc_number = models.CharField(max_length=60, blank=True)
    rc_document = models.FileField(upload_to='vehicles/docs/rc/', blank=True, null=True)

    # Insurance
    insurance_provider = models.CharField(max_length=150, blank=True)
    insurance_number = models.CharField(max_length=80, blank=True)
    insurance_expiry = models.DateField(null=True, blank=True, db_index=True)
    insurance_document = models.FileField(upload_to='vehicles/docs/insurance/', blank=True, null=True)

    # PUC
    puc_number = models.CharField(max_length=80, blank=True)
    puc_expiry = models.DateField(null=True, blank=True, db_index=True)
    puc_document = models.FileField(upload_to='vehicles/docs/puc/', blank=True, null=True)

    # Fitness Certificate
    fitness_number = models.CharField(max_length=80, blank=True)
    fitness_expiry = models.DateField(null=True, blank=True, db_index=True)
    fitness_document = models.FileField(upload_to='vehicles/docs/fitness/', blank=True, null=True)

    # Permit
    permit_number = models.CharField(max_length=80, blank=True)
    permit_expiry = models.DateField(null=True, blank=True, db_index=True)
    permit_document = models.FileField(upload_to='vehicles/docs/permit/', blank=True, null=True)

    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.AVAILABLE,
        db_index=True,
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['registration_number']
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'registration_number'],
                name='uniq_vehicle_reg_per_org',
            ),
        ]

    @property
    def is_available_for_trip(self):
        return self.status == self.Status.AVAILABLE

    def get_expiring_documents(self, within_days=30):
        """Return list of dicts for documents expired or expiring within `within_days`."""
        today = date.today()
        cutoff = today + timedelta(days=within_days)
        docs = [
            ('Insurance', self.insurance_expiry),
            ('PUC Certificate', self.puc_expiry),
            ('Fitness Certificate', self.fitness_expiry),
            ('Permit', self.permit_expiry),
        ]
        alerts = []
        for label, exp_date in docs:
            if exp_date and exp_date <= cutoff:
                days_left = (exp_date - today).days
                alerts.append({
                    'document': label,
                    'expiry_date': exp_date,
                    'days_left': days_left,
                    'is_expired': days_left < 0,
                })
        return alerts

    def __str__(self):
        return f"{self.registration_number} - {self.name}"
