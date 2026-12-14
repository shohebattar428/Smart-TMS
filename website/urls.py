from django.urls import path
from . import admin_views, views

app_name = 'website'

urlpatterns = [
    # Public Website Routes
    path('', views.home, name='home'),
    path('about/', views.about, name='about'),
    path('services/', views.services_list, name='services'),
    path('services/<slug:slug>/', views.service_detail, name='service_detail'),
    path('fleet/', views.fleet_list, name='fleet'),
    path('why-choose-us/', views.why_choose_us, name='why_choose_us'),
    path('request-quote/', views.request_quote, name='request_quote'),
    path('track/', views.track_shipment, name='track'),
    path('contact/', views.contact, name='contact'),
    path('faqs/', views.faqs, name='faqs'),
    path('privacy-policy/', views.privacy_policy, name='privacy_policy'),
    path('terms/', views.terms_conditions, name='terms'),
    path('blog/', views.blog_list, name='blog_list'),
    path('blog/<slug:slug>/', views.blog_detail, name='blog_detail'),
    path('sitemap.xml', views.sitemap_xml, name='sitemap'),
    path('robots.txt', views.robots_txt, name='robots'),

    # Internal Website Management Panel Routes
    path('website-admin/', admin_views.admin_dashboard, name='admin_dashboard'),
    path('website-admin/quotes/', admin_views.admin_quote_list, name='admin_quote_list'),
    path('website-admin/quotes/<int:pk>/', admin_views.admin_quote_detail, name='admin_quote_detail'),
    path('website-admin/inquiries/', admin_views.admin_inquiry_list, name='admin_inquiry_list'),
    path('website-admin/inquiries/<int:pk>/', admin_views.admin_inquiry_detail, name='admin_inquiry_detail'),
    path('website-admin/content/', admin_views.admin_content_hub, name='admin_content_hub'),
    path('website-admin/settings/', admin_views.admin_website_settings, name='admin_settings'),
]
