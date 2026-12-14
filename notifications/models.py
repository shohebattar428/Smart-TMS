from django.db import models


class Notification(models.Model):
    """Internal notification & reminder record for operational and expiry alerts."""

    class Category(models.TextChoices):
        BOOKING = 'booking', 'Booking'
        TRIP = 'trip', 'Trip'
        PAYMENT = 'payment', 'Payment'
        EXPIRY = 'expiry', 'Document / Licence Expiry'
        MAINTENANCE = 'maintenance', 'Vehicle Maintenance'
        COMPLAINT = 'complaint', 'Customer Feedback / Complaint'
        SYSTEM = 'system', 'System'

    class Channel(models.TextChoices):
        IN_APP = 'in_app', 'In-App'
        EMAIL = 'email', 'Email'
        SMS = 'sms', 'SMS'
        WHATSAPP = 'whatsapp', 'WhatsApp'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='notifications',
    )
    recipient = models.ForeignKey(
        'accounts.User',
        on_delete=models.CASCADE,
        related_name='notifications',
    )
    category = models.CharField(
        max_length=20,
        choices=Category.choices,
        default=Category.SYSTEM,
        db_index=True,
    )
    title = models.CharField(max_length=200)
    message = models.TextField()
    link = models.CharField(max_length=255, blank=True)
    is_read = models.BooleanField(default=False, db_index=True)
    read_at = models.DateTimeField(null=True, blank=True)
    channel = models.CharField(
        max_length=15,
        choices=Channel.choices,
        default=Channel.IN_APP,
    )
    dispatch_status = models.CharField(max_length=30, default='delivered')
    error_message = models.TextField(blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    unique_key = models.CharField(max_length=150, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.recipient.username}: {self.title}"


class NotificationPreference(models.Model):
    """Per-user communication channel and category preferences (critical alerts bypass opt-out)."""

    user = models.OneToOneField(
        'accounts.User',
        on_delete=models.CASCADE,
        related_name='notification_preference',
    )
    email_enabled = models.BooleanField(default=True)
    sms_enabled = models.BooleanField(default=False)
    whatsapp_enabled = models.BooleanField(default=False)

    booking_updates = models.BooleanField(default=True)
    trip_updates = models.BooleanField(default=True)
    payment_updates = models.BooleanField(default=True)
    maintenance_updates = models.BooleanField(default=True)
    general_announcements = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    def allows_channel(self, channel: str, is_critical: bool = False) -> bool:
        if is_critical:
            return True
        if channel == Notification.Channel.EMAIL:
            return self.email_enabled
        if channel == Notification.Channel.SMS:
            return self.sms_enabled
        if channel == Notification.Channel.WHATSAPP:
            return self.whatsapp_enabled
        return True

    def allows_category(self, category: str, is_critical: bool = False) -> bool:
        if is_critical:
            return True
        mapping = {
            Notification.Category.BOOKING: self.booking_updates,
            Notification.Category.TRIP: self.trip_updates,
            Notification.Category.PAYMENT: self.payment_updates,
            Notification.Category.MAINTENANCE: self.maintenance_updates,
            Notification.Category.EXPIRY: self.maintenance_updates,
            Notification.Category.COMPLAINT: self.general_announcements,
            Notification.Category.SYSTEM: self.general_announcements,
        }
        return mapping.get(category, True)

    def __str__(self):
        return f"Preferences - {self.user.username}"


class NotificationDeliveryLog(models.Model):
    """Audit trail of outbound Email / SMS / WhatsApp dispatch attempts (no OTPs/secrets stored)."""

    class DeliveryStatus(models.TextChoices):
        SENT = 'sent', 'Sent'
        FAILED = 'failed', 'Failed'
        DISABLED = 'disabled', 'Provider Disabled'
        SKIPPED = 'skipped', 'Skipped by Preference'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='notification_delivery_logs',
    )
    branch = models.ForeignKey(
        'organizations.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='notification_delivery_logs',
    )
    notification = models.ForeignKey(
        Notification,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='delivery_logs',
    )
    recipient = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='notification_delivery_logs',
    )
    recipient_address = models.CharField(max_length=160, blank=True)
    channel = models.CharField(max_length=15, choices=Notification.Channel.choices, db_index=True)
    category = models.CharField(max_length=25, choices=Notification.Category.choices, default=Notification.Category.SYSTEM, db_index=True)
    subject = models.CharField(max_length=200, blank=True)
    provider_name = models.CharField(max_length=60, blank=True)
    status = models.CharField(max_length=20, choices=DeliveryStatus.choices, default=DeliveryStatus.SENT, db_index=True)
    error_message = models.TextField(blank=True)
    attempts_count = models.PositiveSmallIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.channel} [{self.status}] -> {self.recipient_address}"
