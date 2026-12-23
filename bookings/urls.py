from django.urls import path
from . import pricing_views, views

app_name = 'bookings'

urlpatterns = [
    path('', views.booking_list, name='list'),
    path('create/', views.booking_create, name='create'),
    path('pricing-config/', pricing_views.pricing_config_view, name='pricing_config'),
    path('change-requests/<int:pk>/action/', pricing_views.booking_change_request_action, name='change_request_action'),
    path('<int:pk>/', views.booking_detail, name='detail'),
    path('<int:pk>/edit/', views.booking_edit, name='edit'),
    path('<int:pk>/confirm/', views.booking_confirm, name='confirm'),
    path('<int:pk>/assign/', views.booking_assign, name='assign'),
    path('<int:pk>/cancel/', views.booking_cancel, name='cancel'),
    path('<int:pk>/documents/upload/', pricing_views.booking_document_upload, name='upload_document'),
    path('<int:pk>/qr.png', views.booking_qr_code, name='qr_code'),
    path('track/<str:token>/', views.booking_track_public, name='track'),
]
