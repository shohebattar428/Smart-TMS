from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme

from accounts.models import User
from accounts.permissions import STAFF_ROLES, get_active_organization, role_required
from notifications.models import Notification, NotificationDeliveryLog
from organizations.models import Branch
from notifications.services import (
    generate_system_reminders,
    get_or_create_preference,
    is_sms_configured,
    is_smtp_configured,
    is_whatsapp_configured,
    send_email_reliable,
)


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
        'is_staff_user': request.user.effective_role in STAFF_ROLES,
        'is_admin_user': request.user.effective_role in (User.Role.SUPER_ADMIN, User.Role.ADMIN),
    })


@login_required
def mark_read(request, pk):
    notif = get_object_or_404(Notification, pk=pk, recipient=request.user)
    if not notif.is_read:
        notif.is_read = True
        notif.read_at = timezone.now()
        notif.save(update_fields=['is_read', 'read_at'])
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        unread = Notification.objects.filter(recipient=request.user, is_read=False).count()
        return JsonResponse({'ok': True, 'is_read': True, 'unread_count': unread})
    if notif.link and request.GET.get('follow') == '1' and url_has_allowed_host_and_scheme(
        notif.link,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(notif.link)
    return redirect('notifications:list')


@login_required
def mark_all_read(request):
    if request.method == 'POST':
        Notification.objects.filter(recipient=request.user, is_read=False).update(
            is_read=True,
            read_at=timezone.now(),
        )
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': True, 'unread_count': 0})
        messages.success(request, 'All notifications marked as read.')
    return redirect('notifications:list')


@login_required
def delete_notification(request, pk):
    if request.method == 'POST':
        notif = get_object_or_404(Notification, pk=pk, recipient=request.user)
        notif.delete()
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            unread = Notification.objects.filter(recipient=request.user, is_read=False).count()
            return JsonResponse({'ok': True, 'unread_count': unread})
        messages.success(request, 'Notification dismissed.')
    return redirect('notifications:list')


@login_required
def notification_preferences(request):
    pref = get_or_create_preference(request.user)
    if request.method == 'POST':
        pref.email_enabled = request.POST.get('email_enabled') == 'on'
        pref.sms_enabled = request.POST.get('sms_enabled') == 'on'
        pref.whatsapp_enabled = request.POST.get('whatsapp_enabled') == 'on'
        pref.booking_updates = request.POST.get('booking_updates') == 'on'
        pref.trip_updates = request.POST.get('trip_updates') == 'on'
        pref.payment_updates = request.POST.get('payment_updates') == 'on'
        pref.maintenance_updates = request.POST.get('maintenance_updates') == 'on'
        pref.general_announcements = request.POST.get('general_announcements') == 'on'
        pref.save()
        messages.success(request, 'Notification preferences saved. Security & OTP alerts always remain active.')
        return redirect('notifications:preferences')

    return render(request, 'notifications/preferences.html', {
        'pref': pref,
        'sms_info': is_sms_configured(),
        'wa_info': is_whatsapp_configured(),
    })


@role_required(User.Role.SUPER_ADMIN, User.Role.ADMIN)
def admin_notification_monitor(request):
    active_org = get_active_organization(request)
    if request.method == 'POST' and request.POST.get('action') == 'send_test_email':
        target_email = (request.POST.get('test_email') or request.user.email or '').strip()
        if not target_email:
            messages.error(request, 'Please specify a recipient email address for the test email.')
        else:
            ok, err = send_email_reliable(
                to_email=target_email,
                subject='Smart-TMS SMTP Delivery Verification',
                template_name='transactional_notification',
                context={
                    'recipient_name': request.user.get_full_name() or request.user.username,
                    'title': 'SMTP Email Gateway Verified',
                    'message': 'This confirmation test email confirms Smart-TMS outbound email delivery is working.',
                    'badge_text': 'System Diagnostic',
                    'organization_name': active_org.name if active_org else 'Smart-TMS',
                },
                recipient=request.user,
                organization=active_org,
                category=Notification.Category.SYSTEM,
                is_critical=True,
            )
            if ok:
                messages.success(request, f'Test email dispatched successfully to {target_email}.')
            else:
                messages.error(request, f'Test email failed: {err}')
        return redirect('notifications:admin_monitor')

    logs_qs = NotificationDeliveryLog.objects.select_related('recipient', 'organization', 'branch')
    if not request.user.is_super_admin:
        logs_qs = logs_qs.filter(organization=request.user.organization)
        if request.user.branch_id:
            logs_qs = logs_qs.filter(Q(branch_id=request.user.branch_id) | Q(branch__isnull=True, recipient__branch_id=request.user.branch_id))
    elif active_org is not None:
        logs_qs = logs_qs.filter(organization=active_org)

    branches_qs = Branch.objects.filter(is_active=True).order_by('name')
    if not request.user.is_super_admin:
        branches_qs = branches_qs.filter(organization=request.user.organization)
        if request.user.branch_id:
            branches_qs = branches_qs.filter(pk=request.user.branch_id)
    elif active_org is not None:
        branches_qs = branches_qs.filter(organization=active_org)

    branch_id = request.GET.get('branch', '').strip()
    channel = request.GET.get('channel', '').strip()
    status = request.GET.get('status', '').strip()
    query = request.GET.get('q', '').strip()

    if branch_id and branch_id.isdigit() and not request.user.branch_id:
        if branches_qs.filter(pk=int(branch_id)).exists():
            logs_qs = logs_qs.filter(Q(branch_id=int(branch_id)) | Q(branch__isnull=True, recipient__branch_id=int(branch_id)))
    if channel:
        logs_qs = logs_qs.filter(channel=channel)
    if status:
        logs_qs = logs_qs.filter(status=status)
    if query:
        logs_qs = logs_qs.filter(
            Q(recipient_address__icontains=query)
            | Q(subject__icontains=query)
            | Q(error_message__icontains=query)
        )

    base_scope = NotificationDeliveryLog.objects.all()
    if not request.user.is_super_admin:
        base_scope = base_scope.filter(organization=request.user.organization)
        if request.user.branch_id:
            base_scope = base_scope.filter(Q(branch_id=request.user.branch_id) | Q(branch__isnull=True, recipient__branch_id=request.user.branch_id))
    elif active_org is not None:
        base_scope = base_scope.filter(organization=active_org)

    summary = {
        'total': base_scope.count(),
        'sent': base_scope.filter(status=NotificationDeliveryLog.DeliveryStatus.SENT).count(),
        'failed': base_scope.filter(status=NotificationDeliveryLog.DeliveryStatus.FAILED).count(),
        'disabled_or_skipped': base_scope.filter(
            status__in=[
                NotificationDeliveryLog.DeliveryStatus.DISABLED,
                NotificationDeliveryLog.DeliveryStatus.SKIPPED,
            ]
        ).count(),
    }

    paginator = Paginator(logs_qs, 25)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'notifications/admin_monitor.html', {
        'page_obj': page_obj,
        'summary': summary,
        'smtp_info': is_smtp_configured(),
        'sms_info': is_sms_configured(),
        'wa_info': is_whatsapp_configured(),
        'channel_choices': Notification.Channel.choices,
        'status_choices': NotificationDeliveryLog.DeliveryStatus.choices,
        'branches': branches_qs,
        'selected_branch': branch_id,
        'selected_channel': channel,
        'selected_status': status,
        'query': query,
    })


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
