from django.urls import path
from . import views

app_name = 'finance'

urlpatterns = [
    path('invoices/', views.invoice_list, name='invoice_list'),
    path('invoices/create/', views.invoice_create, name='invoice_create'),
    path('invoices/<int:pk>/', views.invoice_detail, name='invoice_detail'),
    path('invoices/<int:pk>/edit/', views.invoice_edit, name='invoice_edit'),
    path('invoices/<int:pk>/cancel/', views.invoice_cancel, name='invoice_cancel'),
    path('invoices/<int:pk>/print/', views.invoice_print, name='invoice_print'),
    path('invoices/<int:pk>/pdf/', views.invoice_pdf, name='invoice_pdf'),
    path('invoices/<int:pk>/lr/', views.lr_print, name='lr_print'),

    path('payments/', views.payment_list, name='payment_list'),
    path('payments/create/', views.payment_create, name='payment_create'),
    path('payments/<int:pk>/receipt/', views.payment_receipt, name='payment_receipt'),
    path('payments/<int:pk>/verify/', views.payment_verify, name='payment_verify'),

    path('razorpay/transactions/', views.razorpay_transactions, name='razorpay_transactions'),
    path('razorpay/transactions/<int:pk>/reconcile/', views.razorpay_reconcile, name='razorpay_reconcile'),
    path('razorpay/create-order/', views.razorpay_create_order, name='razorpay_create_order'),
    path('razorpay/verify/', views.razorpay_verify_payment, name='razorpay_verify'),
    path('razorpay/fail/', views.razorpay_payment_failed, name='razorpay_fail'),
    path('razorpay/webhook/', views.razorpay_webhook, name='razorpay_webhook'),

    path('dashboard/', views.finance_dashboard, name='dashboard'),
    path('cash-flow/', views.cash_flow_report, name='cash_flow'),
    path('reminders/', views.payment_reminders_view, name='payment_reminders'),
    path('ledger/', views.customer_ledger, name='customer_ledger'),
    path('trip-pnl/', views.trip_pnl_view, name='trip_pnl'),
]
