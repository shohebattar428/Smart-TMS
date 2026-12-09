from django.urls import path
from . import views

app_name = 'maintenance'

urlpatterns = [
    path('', views.maintenance_list, name='list'),
    path('create/', views.maintenance_create, name='create'),
    path('predictions/', views.maintenance_predictions_dashboard, name='predictions'),
    path('predictions/run-check/', views.run_prediction_check_view, name='run_prediction_check'),
    path('predictions/rules/', views.save_maintenance_rules, name='save_rules'),
    path('<int:pk>/edit/', views.maintenance_edit, name='edit'),
    path('<int:pk>/delete/', views.maintenance_delete, name='delete'),
]
