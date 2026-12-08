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
    channel = models.CharField(
        max_length=15,
        choices=Channel.choices,
        default=Channel.IN_APP,
    )
    dispatch_status = models.CharField(max_length=30, default='delivered')
    unique_key = models.CharField(max_length=150, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.recipient.username}: {self.title}"
