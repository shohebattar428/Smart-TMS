from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.http import JsonResponse
from django.urls import include, path

from accounts import views as accounts_views
from config.media_views import secure_media_access

urlpatterns = [
    path('healthz/', lambda request: JsonResponse({'status': 'ok'}), name='healthz'),
    path('admin/', admin.site.urls),
    path('secure-media/<str:resource>/<int:pk>/<str:field>/', secure_media_access, name='secure_media'),
    path('login/', accounts_views.login_view, name='public_login'),
    path('register/', accounts_views.register_view, name='public_register'),
    path('', include('website.urls')),
    path('', include('dashboard.urls')),
    path('accounts/', include('accounts.urls')),
    path('organizations/', include('organizations.urls')),
    path('vehicles/', include('vehicles.urls')),
    path('drivers/', include('drivers.urls')),
    path('customers/', include('customers.urls')),
    path('bookings/', include('bookings.urls')),
    path('trips/', include('trips.urls')),
    path('fuel/', include('fuel.urls')),
    path('expenses/', include('expenses.urls')),
    path('maintenance/', include('maintenance.urls')),
    path('finance/', include('finance.urls')),
    path('notifications/', include('notifications.urls')),
    path('reports/', include('reports.urls')),
    path('assistant/', include('assistant.urls')),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
