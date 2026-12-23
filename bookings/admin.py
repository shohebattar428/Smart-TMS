from django.contrib import admin
from .models import (
    Booking,
    BookingChangeRequest,
    BookingDocument,
    BookingDraft,
    CustomerFavoriteRoute,
    CustomerFeedback,
    TransportPricingConfig,
    VehicleCategoryRate,
)

admin.site.register(Booking)
admin.site.register(CustomerFeedback)
admin.site.register(TransportPricingConfig)
admin.site.register(VehicleCategoryRate)
admin.site.register(BookingDraft)
admin.site.register(BookingChangeRequest)
admin.site.register(BookingDocument)
admin.site.register(CustomerFavoriteRoute)
