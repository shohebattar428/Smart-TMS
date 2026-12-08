from decimal import Decimal
from django.db import models
from django.utils import timezone


class FuelEntry(models.Model):
    """Fuel / diesel purchase record for vehicles and trips."""

    class FuelType(models.TextChoices):
        DIESEL = 'diesel', 'Diesel'
        PETROL = 'petrol', 'Petrol'
        CNG = 'cng', 'CNG'
        DEF = 'def', 'AdBlue / DEF'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='fuel_entries',
    )
    branch = models.ForeignKey(
        'organizations.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='fuel_entries',
    )
    vehicle = models.ForeignKey(
        'vehicles.Vehicle',
        on_delete=models.PROTECT,
        related_name='fuel_entries',
    )
    trip = models.ForeignKey(
        'trips.Trip',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='fuel_entries',
    )
    driver = models.ForeignKey(
        'drivers.Driver',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='fuel_entries',
    )
    fuel_date = models.DateField(default=timezone.localdate, db_index=True)
    fuel_type = models.CharField(
        max_length=15,
        choices=FuelType.choices,
        default=FuelType.DIESEL,
    )
    quantity_litres = models.DecimalField(max_digits=10, decimal_places=2)
    rate_per_litre = models.DecimalField(max_digits=10, decimal_places=2)
    total_cost = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    fuel_station = models.CharField(max_length=200, blank=True)
    odometer_reading = models.PositiveIntegerField(null=True, blank=True)
    receipt = models.FileField(upload_to='fuel/receipts/', blank=True, null=True)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_fuel_entries',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-fuel_date', '-created_at']

    def save(self, *args, **kwargs):
        qty = self.quantity_litres or Decimal('0.00')
        rate = self.rate_per_litre or Decimal('0.00')
        self.total_cost = (qty * rate).quantize(Decimal('0.01'))
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.vehicle.registration_number} - {self.quantity_litres}L ({self.fuel_date})"
