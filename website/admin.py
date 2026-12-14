from django.contrib import admin
from .models import (
    ContactInquiry,
    QuoteRequest,
    WebsiteBlogPost,
    WebsiteFAQ,
    WebsiteFleetCategory,
    WebsiteService,
    WebsiteSettings,
    WebsiteTestimonial,
)


@admin.register(WebsiteSettings)
class WebsiteSettingsAdmin(admin.ModelAdmin):
    list_display = ('company_name', 'organization', 'contact_email', 'updated_at')


@admin.register(WebsiteService)
class WebsiteServiceAdmin(admin.ModelAdmin):
    list_display = ('title', 'vehicle_type_hint', 'display_order', 'is_featured', 'is_active')
    list_filter = ('is_active', 'is_featured')
    prepopulated_fields = {'slug': ('title',)}


@admin.register(WebsiteFleetCategory)
class WebsiteFleetCategoryAdmin(admin.ModelAdmin):
    list_display = ('title', 'vehicle_type', 'capacity_range', 'display_order', 'is_active')
    list_filter = ('vehicle_type', 'is_active')
    prepopulated_fields = {'slug': ('title',)}


@admin.register(WebsiteFAQ)
class WebsiteFAQAdmin(admin.ModelAdmin):
    list_display = ('question', 'category', 'display_order', 'is_featured', 'is_active')
    list_filter = ('category', 'is_active')


@admin.register(WebsiteTestimonial)
class WebsiteTestimonialAdmin(admin.ModelAdmin):
    list_display = ('client_name', 'company_role', 'rating', 'is_demo_sample', 'is_active')


@admin.register(WebsiteBlogPost)
class WebsiteBlogPostAdmin(admin.ModelAdmin):
    list_display = ('title', 'category', 'status', 'published_at')
    list_filter = ('status', 'category')
    prepopulated_fields = {'slug': ('title',)}


@admin.register(QuoteRequest)
class QuoteRequestAdmin(admin.ModelAdmin):
    list_display = ('quote_reference', 'customer_name', 'email', 'status', 'proposed_price', 'created_at')
    list_filter = ('status', 'organization')
    search_fields = ('quote_reference', 'customer_name', 'email', 'pickup_location', 'delivery_location')


@admin.register(ContactInquiry)
class ContactInquiryAdmin(admin.ModelAdmin):
    list_display = ('inquiry_reference', 'name', 'subject', 'status', 'is_read', 'created_at')
    list_filter = ('status', 'is_read', 'organization')
    search_fields = ('inquiry_reference', 'name', 'email', 'subject')
