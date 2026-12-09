from django.urls import path
from . import views

app_name = 'reports'

urlpatterns = [
    path('', views.report_index, name='index'),
    path('analytics/', views.analytics_dashboard, name='analytics'),
    path('<str:report_key>/', views.report_detail, name='detail'),
]
