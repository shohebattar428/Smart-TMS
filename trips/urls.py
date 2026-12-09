from django.urls import path
from . import views

app_name = 'trips'

urlpatterns = [
    path('', views.trip_list, name='list'),
    path('create/', views.trip_create, name='create'),
    path('live-tracking/', views.live_tracking_dashboard, name='live_tracking'),
    path('live-tracking/manual-update/', views.manual_vehicle_gps_update, name='manual_gps_update'),
    path('live-tracking/register-tracker/', views.register_gps_tracker_view, name='register_tracker'),
    path('tracking-history/', views.tracking_history, name='tracking_history'),
    path('api/gps-ingest/', views.gps_device_ingest_api, name='gps_ingest_api'),
    path('<int:pk>/', views.trip_detail, name='detail'),
    path('<int:pk>/start/', views.trip_start, name='start'),
    path('<int:pk>/status/', views.trip_update_status, name='update_status'),
    path('<int:pk>/complete/', views.trip_complete, name='complete'),
    path('<int:pk>/cancel/', views.trip_cancel, name='cancel'),
    path('<int:pk>/gps-update/', views.trip_gps_update, name='gps_update'),
    path('<int:pk>/gps-data/', views.trip_gps_data_api, name='gps_data_api'),
]
