
from django.db import models
from django.contrib.auth.models import AbstractUser, UserManager


class TMSUserManager(UserManager):
    """Ensure superusers automatically receive the Super Admin role."""

    def create_superuser(self, username, email=None, password=None, **extra_fields):
        extra_fields.setdefault('is_staff', True)
        extra_fields.setdefault('is_superuser', True)
        extra_fields['role'] = User.Role.SUPER_ADMIN
        return super().create_superuser(username, email=email, password=password, **extra_fields)


class User(AbstractUser):

    class Role(models.TextChoices):
        SUPER_ADMIN = 'super_admin', 'Super Admin'
        ADMIN = 'admin', 'Admin'
        TRANSPORT_MANAGER = 'transport_manager', 'Transport Manager'
        ACCOUNTANT = 'accountant', 'Accountant'
        DRIVER = 'driver', 'Driver'
        CUSTOMER = 'customer', 'Customer'

    role = models.CharField(
        max_length=30,
        choices=Role.choices,
        default=Role.CUSTOMER,
        db_index=True,
    )
    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='users',
    )
    branch = models.ForeignKey(
        'organizations.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='users',
    )
    phone = models.CharField(max_length=15, blank=True)
    profile_image = models.ImageField(
        upload_to='profiles/',
        blank=True,
        null=True,
    )
    email_verified = models.BooleanField(default=False)
    two_factor_enabled = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TMSUserManager()

    @property
    def effective_role(self):
        """Treat Django superusers consistently as Super Admin."""
        if self.is_superuser:
            return self.Role.SUPER_ADMIN
        return self.role

    @property
    def is_super_admin(self):
        return self.is_superuser or self.role == self.Role.SUPER_ADMIN

    @property
    def is_admin(self):
        return self.effective_role == self.Role.ADMIN

    @property
    def is_transport_manager(self):
        return self.effective_role == self.Role.TRANSPORT_MANAGER

    @property
    def is_accountant(self):
        return self.effective_role == self.Role.ACCOUNTANT

    @property
    def is_driver(self):
        return self.effective_role == self.Role.DRIVER

    @property
    def is_customer(self):
        return self.effective_role == self.Role.CUSTOMER

    @property
    def is_staff_portal(self):
        return self.effective_role in (
            self.Role.SUPER_ADMIN,
            self.Role.ADMIN,
            self.Role.TRANSPORT_MANAGER,
            self.Role.ACCOUNTANT,
        )

    def get_effective_role_display(self):
        return dict(self.Role.choices).get(self.effective_role, self.effective_role)

    def save(self, *args, **kwargs):
        if self.is_superuser:
            self.role = self.Role.SUPER_ADMIN
            self.is_staff = True
        elif self.role == self.Role.SUPER_ADMIN:
            self.is_superuser = True
            self.is_staff = True
        elif self.role == self.Role.ADMIN:
            self.is_staff = True
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.username} ({self.get_effective_role_display()})"


class ActivityLog(models.Model):
    """Audit trail of authentication, operational, and financial actions."""

    class Action(models.TextChoices):
        LOGIN = 'login', 'Login'
        LOGOUT = 'logout', 'Logout'
        CREATE = 'create', 'Create'
        UPDATE = 'update', 'Update'
        DELETE = 'delete', 'Delete'
        STATUS_CHANGE = 'status_change', 'Status Change'
        PAYMENT = 'payment', 'Payment'
        EXPORT = 'export', 'Export'
        SECURITY = 'security', 'Security'

    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='activity_logs',
    )
    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='activity_logs',
    )
    action = models.CharField(max_length=30, choices=Action.choices, db_index=True)
    module = models.CharField(max_length=60, db_index=True)
    object_id = models.CharField(max_length=64, blank=True)
    object_repr = models.CharField(max_length=255, blank=True)
    description = models.TextField(blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        actor = self.user.username if self.user else 'System'
        return f"{actor} - {self.action} - {self.module}"


class RolePermissionSetting(models.Model):
    """Configurable per-role module permissions editable by Super Admin."""

    role = models.CharField(max_length=30, choices=User.Role.choices)
    module = models.CharField(max_length=50)
    can_view = models.BooleanField(default=True)
    can_create = models.BooleanField(default=False)
    can_edit = models.BooleanField(default=False)
    can_delete = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['role', 'module']
        constraints = [
            models.UniqueConstraint(fields=['role', 'module'], name='uniq_role_module_perm'),
        ]

    def __str__(self):
        return f"{self.role} -> {self.module}"


class OTPVerification(models.Model):
    """Hashed, single-use, rate-limited OTP tokens for email verification, password reset & 2FA."""

    class Purpose(models.TextChoices):
        EMAIL_VERIFICATION = 'email_verification', 'Email Verification'
        PASSWORD_RESET = 'password_reset', 'Password Reset'
        LOGIN_2FA = 'login_2fa', 'Login Verification'
        SENSITIVE_ACTION = 'sensitive_action', 'Sensitive Account Operation'

    class Channel(models.TextChoices):
        EMAIL = 'email', 'Email'
        SMS = 'sms', 'SMS'

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='otp_verifications',
    )
    destination = models.CharField(max_length=150, db_index=True)
    channel = models.CharField(max_length=10, choices=Channel.choices, default=Channel.EMAIL)
    purpose = models.CharField(max_length=30, choices=Purpose.choices, db_index=True)
    otp_hash = models.CharField(max_length=128)
    attempts = models.PositiveSmallIntegerField(default=0)
    max_attempts = models.PositiveSmallIntegerField(default=5)
    is_used = models.BooleanField(default=False, db_index=True)
    is_invalidated = models.BooleanField(default=False, db_index=True)
    expires_at = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['destination', 'purpose', 'is_used', 'is_invalidated']),
        ]

    def __str__(self):
        return f"OTP({self.purpose}) -> {self.destination}"
