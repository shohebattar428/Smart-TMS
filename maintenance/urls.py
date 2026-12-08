from django.urls import path
from . import views

app_name = 'maintenance'

urlpatterns = [
    path('', views.maintenance_list, name='list'),
    path('create/', views.maintenance_create, name='create'),
    path('<int:pk>/edit/', views.maintenance_edit, name='edit'),
    path('<int:pk>/delete/', views.maintenance_delete, name='delete'),
]
