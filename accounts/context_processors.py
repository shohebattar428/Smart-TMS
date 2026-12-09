from django.conf import settings
from accounts.permissions import get_active_organization
from notifications.models import Notification
from organizations.models import Organization


def tms_context(request):
    """Global template context for active organization, unread notifications, and integration flags."""
    context = {
        'active_organization': None,
        'all_organizations': [],
        'unread_notifications_count': 0,
        'recent_notifications': [],
        'google_maps_enabled': bool(settings.GOOGLE_MAPS_API_KEY),
        'google_maps_api_key': settings.GOOGLE_MAPS_API_KEY,
        'razorpay_enabled': bool(settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET),
        'gemini_enabled': bool(settings.GEMINI_API_KEY),
    }
    if not getattr(request, 'user', None) or not request.user.is_authenticated:
        return context

    user = request.user
    context['active_organization'] = get_active_organization(request)
    if user.is_super_admin:
        context['all_organizations'] = Organization.objects.filter(is_active=True).order_by('name')

    unread_qs = Notification.objects.filter(recipient=user, is_read=False)
    context['unread_notifications_count'] = unread_qs.count()
    context['recent_notifications'] = Notification.objects.filter(recipient=user)[:6]
    return context
