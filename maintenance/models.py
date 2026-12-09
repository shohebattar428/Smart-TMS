from decimal import Decimal
from django.db import models
from django.utils import timezone


class MaintenanceRecord(models.Model):
    """Vehicle servicing, repairs, oil changes, and tyre replacements."""

    class MaintenanceType(models.TextChoices):
        SERVICING = 'servicing', 'Regular Servicing'
        OIL_CHANGE = 'oil_change', 'Oil Change'
        ENGINE_OIL = 'engine_oil', 'Engine Oil Service'
        BRAKE_INSPECTION = 'brake_inspection', 'Brake Inspection'
        TYRE_REPLACEMENT = 'tyre_replacement', 'Tyre Replacement / Inspection'
        BATTERY_INSPECTION = 'battery_inspection', 'Battery Inspection'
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


class MaintenanceRuleConfig(models.Model):
    """Configurable rule-based maintenance and document expiry thresholds per organization."""

    class RuleCode(models.TextChoices):
        ENGINE_OIL = 'engine_oil', 'Engine Oil Service'
        GENERAL_SERVICE = 'general_service', 'General Vehicle Servicing'
        BRAKE_INSPECTION = 'brake_inspection', 'Brake Inspection'
        TYRE_SERVICE = 'tyre_service', 'Tyre Replacement / Inspection'
        BATTERY_INSPECTION = 'battery_inspection', 'Battery Inspection'
        INSURANCE_RENEWAL = 'insurance_renewal', 'Insurance Renewal'
        PUC_RENEWAL = 'puc_renewal', 'PUC Renewal'
        FITNESS_RENEWAL = 'fitness_renewal', 'Fitness Certificate Renewal'
        PERMIT_RENEWAL = 'permit_renewal', 'Permit Renewal'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='maintenance_rules',
    )
    rule_code = models.CharField(max_length=30, choices=RuleCode.choices)
    interval_km = models.PositiveIntegerField(default=0, help_text='0 if time-based only')
    interval_days = models.PositiveIntegerField(default=180, help_text='0 if km-based only')
    due_soon_km = models.PositiveIntegerField(default=1000)
    due_soon_days = models.PositiveIntegerField(default=15)
    upcoming_days = models.PositiveIntegerField(default=30)
    is_active = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['organization__name', 'rule_code']
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'rule_code'],
                name='uniq_maint_rule_per_org',
            ),
        ]

    def __str__(self):
        return f"{self.organization.code} - {self.get_rule_code_display()}"
