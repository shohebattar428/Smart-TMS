from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from accounts.permissions import STAFF_ROLES, get_active_organization
from notifications.models import Notification
from notifications.services import generate_system_reminders


@login_required
def notification_list(request):
    category = request.GET.get('category', '').strip()
    status_filter = request.GET.get('status', '').strip()

    qs = Notification.objects.filter(recipient=request.user)
    if category:
        qs = qs.filter(category=category)
    if status_filter == 'unread':
        qs = qs.filter(is_read=False)
    elif status_filter == 'read':
        qs = qs.filter(is_read=True)

    paginator = Paginator(qs, 20)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'notifications/list.html', {
        'page_obj': page_obj,
        'category_choices': Notification.Category.choices,
        'selected_category': category,
        'selected_status': status_filter,
        'unread_count': Notification.objects.filter(recipient=request.user, is_read=False).count(),
    })


@login_required
def mark_read(request, pk):
    notif = get_object_or_404(Notification, pk=pk, recipient=request.user)
    if not notif.is_read:
        notif.is_read = True
        notif.save(update_fields=['is_read'])
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({'ok': True, 'is_read': True})
    if notif.link and request.GET.get('follow') == '1':
        return redirect(notif.link)
    return redirect('notifications:list')


@login_required
def mark_all_read(request):
    if request.method == 'POST':
        Notification.objects.filter(recipient=request.user, is_read=False).update(is_read=True)
        messages.success(request, 'All notifications marked as read.')
    return redirect('notifications:list')


@login_required
def sync_reminders(request):
    if request.user.effective_role not in STAFF_ROLES:
        messages.error(request, 'Only staff users can run reminder checks.')
        return redirect('notifications:list')
    if request.method == 'POST':
        org = get_active_organization(request)
        created_count = generate_system_reminders(organization=org)
        messages.success(request, f'Reminder check complete. {created_count} new alert(s) generated.')
    return redirect('notifications:list')
