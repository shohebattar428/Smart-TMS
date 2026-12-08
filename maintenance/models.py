from decimal import Decimal
from django.db import models
from django.utils import timezone


class MaintenanceRecord(models.Model):
    """Vehicle servicing, repairs, oil changes, and tyre replacements."""

    class MaintenanceType(models.TextChoices):
        SERVICING = 'servicing', 'Regular Servicing'
        OIL_CHANGE = 'oil_change', 'Oil Change'
        TYRE_REPLACEMENT = 'tyre_replacement', 'Tyre Replacement'
        SPARE_PARTS = 'spare_parts', 'Spare Parts'
        REPAIR = 'repair', 'Repair'
        INSPECTION = 'inspection', 'Inspection'
        OTHER = 'other', 'Other'

    class Status(models.TextChoices):
        SCHEDULED = 'scheduled', 'Scheduled'
        IN_PROGRESS = 'in_progress', 'In Progress'
        COMPLETED = 'completed', 'Completed'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='maintenance_records',
    )
    branch = models.ForeignKey(
        'organizations.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='maintenance_records',
    )
    vehicle = models.ForeignKey(
        'vehicles.Vehicle',
        on_delete=models.PROTECT,
        related_name='maintenance_records',
    )
    maintenance_type = models.CharField(
        max_length=25,
        choices=MaintenanceType.choices,
        default=MaintenanceType.SERVICING,
        db_index=True,
    )
    service_date = models.DateField(default=timezone.localdate, db_index=True)
    odometer_reading = models.PositiveIntegerField(null=True, blank=True)
    garage_name = models.CharField(max_length=200)
    garage_contact = models.CharField(max_length=50, blank=True)
    oil_change_details = models.CharField(max_length=255, blank=True)
    tyre_details = models.CharField(max_length=255, blank=True)
    spare_parts_details = models.TextField(blank=True)
    description = models.TextField(blank=True)
    service_cost = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    next_service_date = models.DateField(null=True, blank=True, db_index=True)
    next_service_km = models.PositiveIntegerField(null=True, blank=True)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.COMPLETED,
        db_index=True,
    )
    receipt = models.FileField(upload_to='maintenance/receipts/', blank=True, null=True)
    created_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_maintenance_records',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-service_date', '-created_at']

    def __str__(self):
        return f"{self.vehicle.registration_number} - {self.get_maintenance_type_display()} ({self.service_date})"
