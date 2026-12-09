from django.contrib import admin
from .models import MaintenanceRecord, MaintenanceRuleConfig

admin.site.register(MaintenanceRecord)
admin.site.register(MaintenanceRuleConfig)
