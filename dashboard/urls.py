from django.urls import path
from bookings import customer_views as cust_booking_views
from . import views

app_name = 'dashboard'

urlpatterns = [
    path('dashboard/', views.home, name='home'),

    # Driver Portal
    path('driver-portal/', views.driver_portal, name='driver_portal'),
    path('driver-portal/trips/<int:pk>/', views.driver_trip_detail, name='driver_trip_detail'),
    path('driver-portal/payments/', views.driver_payments_view, name='driver_payments'),

    # Customer Portal
    path('customer-portal/', views.customer_portal, name='customer_portal'),
    path('customer-portal/routes/save/', views.customer_favorite_route_create, name='customer_favorite_route_create'),
    path('customer-portal/routes/<int:pk>/delete/', views.customer_favorite_route_delete, name='customer_favorite_route_delete'),
    path('customer-portal/api/quote/', cust_booking_views.customer_booking_quote_api, name='customer_booking_quote_api'),
    path('customer-portal/bookings/', cust_booking_views.customer_bookings_list, name='customer_bookings_list'),
    path('customer-portal/bookings/new/', cust_booking_views.customer_booking_create, name='customer_booking_create'),
    path('customer-portal/bookings/drafts/<int:pk>/discard/', cust_booking_views.customer_draft_discard, name='customer_draft_discard'),
    path('customer-portal/bookings/<int:pk>/', cust_booking_views.customer_booking_detail, name='customer_booking_detail'),
    path('customer-portal/bookings/<int:pk>/repeat/', cust_booking_views.customer_booking_repeat, name='customer_booking_repeat'),
    path('customer-portal/bookings/<int:pk>/modify/', cust_booking_views.customer_booking_modify, name='customer_booking_modify'),
    path('customer-portal/bookings/<int:pk>/cancel/', cust_booking_views.customer_booking_cancel, name='customer_booking_cancel'),
    path('customer-portal/bookings/<int:pk>/documents/upload/', cust_booking_views.customer_booking_upload_document, name='customer_booking_upload_document'),
    path('customer-portal/bookings/<int:pk>/review/', cust_booking_views.customer_booking_delivery_review, name='customer_booking_delivery_review'),
    path('customer-portal/bookings/<int:pk>/document/', views.customer_booking_document, name='customer_booking_document'),
    path('customer-portal/invoices/', views.customer_invoices, name='customer_invoices'),
    path('customer-portal/invoices/<int:pk>/', views.customer_invoice_detail, name='customer_invoice_detail'),
    path('customer-portal/payments/<int:pk>/receipt/', views.customer_payment_receipt, name='customer_payment_receipt'),
    path('customer-portal/feedbacks/', views.customer_feedbacks, name='customer_feedbacks'),
]
