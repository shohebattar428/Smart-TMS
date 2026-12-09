from django.contrib import admin
from .models import Trip, TripLocationLog, VehicleGPSTracker

admin.site.register(Trip)
admin.site.register(TripLocationLog)
admin.site.register(VehicleGPSTracker)
