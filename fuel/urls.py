from django.urls import path
from . import views

app_name = 'fuel'

urlpatterns = [
    path('', views.fuel_list, name='list'),
    path('create/', views.fuel_create, name='create'),
    path('<int:pk>/edit/', views.fuel_edit, name='edit'),
    path('<int:pk>/delete/', views.fuel_delete, name='delete'),
]
