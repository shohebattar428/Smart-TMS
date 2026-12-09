from django.db import models


class ChatMessage(models.Model):
    """Persisted AI / Rule-Based Transport Business Assistant conversation log."""

    class SenderRole(models.TextChoices):
        USER = 'user', 'User'
        ASSISTANT = 'assistant', 'Assistant'

    class Provider(models.TextChoices):
        RULE_BASED = 'rule_based', 'Rule-Based Engine'
        GEMINI = 'gemini', 'Google Gemini'

    user = models.ForeignKey(
        'accounts.User',
        on_delete=models.CASCADE,
        related_name='assistant_messages',
    )
    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assistant_messages',
    )
    sender = models.CharField(max_length=15, choices=SenderRole.choices)
    message = models.TextField()
    structured_data = models.JSONField(default=dict, blank=True)
    provider = models.CharField(
        max_length=20,
        choices=Provider.choices,
        default=Provider.RULE_BASED,
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"{self.user.username} ({self.sender}): {self.message[:40]}"
