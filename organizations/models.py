from decimal import Decimal
from django.db import models


class Organization(models.Model):
    """Transport company / organization for multi-company data separation."""

    name = models.CharField(max_length=200)
    code = models.CharField(max_length=30, unique=True, db_index=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20)
    alternate_phone = models.CharField(max_length=20, blank=True)
    gst_number = models.CharField(max_length=20, blank=True)
    pan_number = models.CharField(max_length=20, blank=True)
    address = models.TextField()
    city = models.CharField(max_length=100, blank=True)
    state = models.CharField(max_length=100, blank=True)
    pincode = models.CharField(max_length=15, blank=True)
    website = models.URLField(blank=True)
    logo = models.ImageField(upload_to='organizations/logos/', blank=True, null=True)
    default_gst_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal('5.00'),
    )
    invoice_terms = models.TextField(
        blank=True,
        default='1. Payment due within 15 days.\n2. Subject to local jurisdiction.',
    )
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return f"{self.name} ({self.code})"


class Branch(models.Model):
    """Branch belonging to an organization for branch-wise operations."""

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name='branches',
    )
    name = models.CharField(max_length=150)
    code = models.CharField(max_length=30, db_index=True)
    phone = models.CharField(max_length=20, blank=True)
    email = models.EmailField(blank=True)
    manager_name = models.CharField(max_length=150, blank=True)
    address = models.TextField()
    city = models.CharField(max_length=100, blank=True)
    state = models.CharField(max_length=100, blank=True)
    pincode = models.CharField(max_length=15, blank=True)
    is_head_office = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['organization__name', '-is_head_office', 'name']
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'code'],
                name='uniq_branch_code_per_org',
            ),
        ]

    def __str__(self):
        return f"{self.name} - {self.organization.code}"
