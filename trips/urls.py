from django.urls import path
from . import views

app_name = 'trips'

urlpatterns = [
    path('', views.trip_list, name='list'),
    path('create/', views.trip_create, name='create'),
    path('<int:pk>/', views.trip_detail, name='detail'),
    path('<int:pk>/start/', views.trip_start, name='start'),
    path('<int:pk>/status/', views.trip_update_status, name='update_status'),
    path('<int:pk>/complete/', views.trip_complete, name='complete'),
    path('<int:pk>/cancel/', views.trip_cancel, name='cancel'),
    path('<int:pk>/gps-update/', views.trip_gps_update, name='gps_update'),
]
