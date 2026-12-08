from decimal import Decimal
from django.db import models


class Customer(models.Model):
    """Customer / client company for bookings, billing, and portal access."""

    class CustomerType(models.TextChoices):
        INDIVIDUAL = 'individual', 'Individual'
        CORPORATE = 'corporate', 'Corporate'
        BROKER = 'broker', 'Broker / Agency'
        REGULAR = 'regular', 'Regular Client'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='customers',
    )
    branch = models.ForeignKey(
        'organizations.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='customers',
    )
    user = models.OneToOneField(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='customer_profile',
    )
    name = models.CharField(max_length=200, db_index=True)
    contact_person = models.CharField(max_length=150, blank=True)
    mobile = models.CharField(max_length=20, db_index=True)
    email = models.EmailField(blank=True)
    address = models.TextField()
    billing_address = models.TextField(blank=True)
    gst_number = models.CharField(max_length=20, blank=True)
    customer_type = models.CharField(
        max_length=20,
        choices=CustomerType.choices,
        default=CustomerType.CORPORATE,
        db_index=True,
    )
    credit_limit = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    is_active = models.BooleanField(default=True, db_index=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name
