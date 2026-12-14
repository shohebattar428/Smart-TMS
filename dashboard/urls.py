from django.urls import path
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
    path('customer-portal/bookings/', views.customer_bookings_list, name='customer_bookings_list'),
    path('customer-portal/bookings/new/', views.customer_booking_create, name='customer_booking_create'),
    path('customer-portal/bookings/<int:pk>/', views.customer_booking_detail, name='customer_booking_detail'),
    path('customer-portal/bookings/<int:pk>/document/', views.customer_booking_document, name='customer_booking_document'),
    path('customer-portal/invoices/', views.customer_invoices, name='customer_invoices'),
    path('customer-portal/invoices/<int:pk>/', views.customer_invoice_detail, name='customer_invoice_detail'),
    path('customer-portal/payments/<int:pk>/receipt/', views.customer_payment_receipt, name='customer_payment_receipt'),
    path('customer-portal/feedbacks/', views.customer_feedbacks, name='customer_feedbacks'),
]
