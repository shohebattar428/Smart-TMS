from django.contrib import admin
from .models import Invoice, Payment, PaymentReminderConfig, RazorpayTransaction, RazorpayWebhookLog

admin.site.register(Invoice)
admin.site.register(Payment)
admin.site.register(PaymentReminderConfig)
admin.site.register(RazorpayTransaction)
admin.site.register(RazorpayWebhookLog)
