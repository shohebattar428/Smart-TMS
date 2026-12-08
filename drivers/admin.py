from django.contrib import admin
from .models import Driver, DriverAttendance, DriverSalaryRecord

admin.site.register(Driver)
admin.site.register(DriverAttendance)
admin.site.register(DriverSalaryRecord)
