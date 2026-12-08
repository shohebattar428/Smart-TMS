from decimal import Decimal
from django.db import models
from django.utils import timezone


class Expense(models.Model):
    """Operational and vehicle expenses (single source of truth for cost aggregation)."""

    class Category(models.TextChoices):
        DIESEL = 'diesel', 'Diesel'
        TOLL = 'toll', 'Toll'
        FASTAG = 'fastag', 'FASTag'
        DRIVER_PAYMENT = 'driver_payment', 'Driver Payment'
        LOADING = 'loading', 'Loading'
        UNLOADING = 'unloading', 'Unloading'
        PARKING = 'parking', 'Parking'
        MAINTENANCE = 'maintenance', 'Maintenance'
        SPARE_PARTS = 'spare_parts', 'Spare Parts'
        INSURANCE = 'insurance', 'Insurance'
        OTHER = 'other', 'Other'

    class PaymentMethod(models.TextChoices):
        CASH = 'cash', 'Cash'
        UPI = 'upi', 'UPI'
        BANK_TRANSFER = 'bank_transfer', 'Bank Transfer'
        CHEQUE = 'cheque', 'Cheque'
        FASTAG = 'fastag', 'FASTag Wallet'
        ONLINE = 'online', 'Online Payment'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='expenses',
    )
    branch = models.ForeignKey(
        'organizations.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='expenses',
    )
    category = models.CharField(
        max_length=25,
        choices=Category.choices,
        default=Category.OTHER,
        db_index=True,
    )
    vehicle = models.ForeignKey(
        'vehicles.Vehicle',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='expenses',
    )
    trip = models.ForeignKey(
        'trips.Trip',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='expenses',
    )
    fuel_entry = models.OneToOneField(
        'fuel.FuelEntry',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='linked_expense',
    )
    maintenance_record = models.OneToOneField(
        'maintenance.MaintenanceRecord',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='linked_expense',
    )
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    expense_date = models.DateField(default=timezone.localdate, db_index=True)
    description = models.TextField(blank=True)
    payment_method = models.CharField(
        max_length=20,
        choices=PaymentMethod.choices,
        default=PaymentMethod.CASH,
    )
    reference_number = models.CharField(max_length=100, blank=True)
    receipt = models.FileField(upload_to='expenses/receipts/', blank=True, null=True)
    created_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_expenses',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-expense_date', '-created_at']

    @property
    def is_auto_synced(self):
        return bool(self.fuel_entry_id or self.maintenance_record_id)

    def __str__(self):
        return f"{self.get_category_display()} - Rs.{self.amount} ({self.expense_date})"


def sync_fuel_expense(fuel_entry, user=None):
    """Create or update the single linked Expense for a FuelEntry to avoid double-counting."""
    desc_parts = [f"{fuel_entry.get_fuel_type_display()}: {fuel_entry.quantity_litres}L @ {fuel_entry.rate_per_litre}/L"]
    if fuel_entry.fuel_station:
        desc_parts.append(f"Station: {fuel_entry.fuel_station}")
    Expense.objects.update_or_create(
        fuel_entry=fuel_entry,
        defaults={
            'organization': fuel_entry.organization,
            'branch': fuel_entry.branch,
            'category': Expense.Category.DIESEL,
            'vehicle': fuel_entry.vehicle,
            'trip': fuel_entry.trip,
            'amount': fuel_entry.total_cost,
            'expense_date': fuel_entry.fuel_date,
            'description': ' | '.join(desc_parts),
            'payment_method': Expense.PaymentMethod.CASH,
            'created_by': user or fuel_entry.created_by,
        },
    )


def sync_maintenance_expense(maintenance_record, user=None):
    """Create, update, or remove linked Expense for a MaintenanceRecord."""
    if (maintenance_record.service_cost or Decimal('0.00')) <= Decimal('0.00'):
        Expense.objects.filter(maintenance_record=maintenance_record).delete()
        return
    desc = f"{maintenance_record.get_maintenance_type_display()} at {maintenance_record.garage_name}"
    if maintenance_record.description:
        desc = f"{desc} - {maintenance_record.description[:150]}"
    Expense.objects.update_or_create(
        maintenance_record=maintenance_record,
        defaults={
            'organization': maintenance_record.organization,
            'branch': maintenance_record.branch,
            'category': Expense.Category.MAINTENANCE,
            'vehicle': maintenance_record.vehicle,
            'trip': None,
            'amount': maintenance_record.service_cost,
            'expense_date': maintenance_record.service_date,
            'description': desc,
            'payment_method': Expense.PaymentMethod.CASH,
            'created_by': user or maintenance_record.created_by,
        },
    )
