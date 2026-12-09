from datetime import date, timedelta
from decimal import Decimal
from django.db import models


class Driver(models.Model):
    """Driver profile with licence details, salary setup, and availability status."""

    class SalaryType(models.TextChoices):
        MONTHLY = 'monthly', 'Monthly Salary'
        PER_TRIP = 'per_trip', 'Per-Trip Payment'

    class Status(models.TextChoices):
        AVAILABLE = 'available', 'Available'
        ON_TRIP = 'on_trip', 'On Trip'
        ON_LEAVE = 'on_leave', 'On Leave'
        INACTIVE = 'inactive', 'Inactive'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='drivers',
    )
    branch = models.ForeignKey(
        'organizations.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='drivers',
    )
    user = models.OneToOneField(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='driver_profile',
    )
    full_name = models.CharField(max_length=150, db_index=True)
    phone = models.CharField(max_length=20)
    email = models.EmailField(blank=True)
    address = models.TextField(blank=True)
    profile_image = models.ImageField(upload_to='drivers/photos/', blank=True, null=True)
    date_of_birth = models.DateField(null=True, blank=True)
    aadhaar_number = models.CharField(max_length=20, blank=True)
    aadhaar_document = models.FileField(upload_to='drivers/aadhaar/', blank=True, null=True)
    licence_number = models.CharField(max_length=50, db_index=True)
    licence_expiry = models.DateField(null=True, blank=True, db_index=True)
    licence_document = models.FileField(upload_to='drivers/licences/', blank=True, null=True)
    joining_date = models.DateField(null=True, blank=True)
    salary_type = models.CharField(
        max_length=20,
        choices=SalaryType.choices,
        default=SalaryType.MONTHLY,
    )
    base_salary = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Monthly salary or per-trip rate depending on salary type',
    )
    advance_balance = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
    )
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
        ordering = ['full_name']
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'licence_number'],
                name='uniq_driver_licence_per_org',
            ),
        ]

    @property
    def is_available_for_trip(self):
        return self.status == self.Status.AVAILABLE

    @property
    def is_licence_expiring_soon(self):
        if not self.licence_expiry:
            return False
        return self.licence_expiry <= date.today() + timedelta(days=30)

    @property
    def is_licence_expired(self):
        if not self.licence_expiry:
            return False
        return self.licence_expiry < date.today()

    def __str__(self):
        return f"{self.full_name} ({self.licence_number})"


class DriverAttendance(models.Model):
    """Daily attendance log for drivers."""

    class Status(models.TextChoices):
        PRESENT = 'present', 'Present'
        ABSENT = 'absent', 'Absent'
        HALF_DAY = 'half_day', 'Half Day'
        LEAVE = 'leave', 'On Leave'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='driver_attendance',
    )
    driver = models.ForeignKey(
        Driver,
        on_delete=models.CASCADE,
        related_name='attendance_records',
    )
    date = models.DateField(db_index=True)
    status = models.CharField(
        max_length=15,
        choices=Status.choices,
        default=Status.PRESENT,
    )
    notes = models.CharField(max_length=255, blank=True)
    marked_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='marked_attendance',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-date', 'driver__full_name']
        constraints = [
            models.UniqueConstraint(
                fields=['driver', 'date'],
                name='uniq_driver_attendance_per_day',
            ),
        ]

    def __str__(self):
        return f"{self.driver.full_name} - {self.date} ({self.get_status_display()})"


class DriverSalaryRecord(models.Model):
    """Monthly salary calculation and payout tracking per driver."""

    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        PARTIALLY_PAID = 'partially_paid', 'Partially Paid'
        PAID = 'paid', 'Paid'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='driver_salaries',
    )
    driver = models.ForeignKey(
        Driver,
        on_delete=models.PROTECT,
        related_name='salary_records',
    )
    month = models.PositiveSmallIntegerField()
    year = models.PositiveSmallIntegerField()
    present_days = models.PositiveSmallIntegerField(default=0)
    trips_completed = models.PositiveIntegerField(default=0)
    gross_salary = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    trip_allowance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    advance_deducted = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    other_deductions = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    net_payable = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    paid_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-year', '-month', 'driver__full_name']
        constraints = [
            models.UniqueConstraint(
                fields=['driver', 'month', 'year'],
                name='uniq_driver_salary_month',
            ),
        ]

    @property
    def balance_amount(self):
        return max(self.net_payable - self.paid_amount, Decimal('0.00'))

    @property
    def total_deductions(self):
        return ((self.advance_deducted or Decimal('0.00')) + (self.other_deductions or Decimal('0.00'))).quantize(Decimal('0.01'))

    def recalculate_net(self):
        net = self.gross_salary + self.trip_allowance - self.advance_deducted - self.other_deductions
        self.net_payable = max(net, Decimal('0.00'))
        if self.paid_amount >= self.net_payable and self.net_payable > 0:
            self.status = self.Status.PAID
        elif self.paid_amount > 0:
            self.status = self.Status.PARTIALLY_PAID
        else:
            self.status = self.Status.PENDING

    def __str__(self):
        return f"{self.driver.full_name} - {self.month:02d}/{self.year}"
