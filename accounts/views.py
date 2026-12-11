import io
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme

from accounts.models import ActivityLog, RolePermissionSetting, User
from accounts.permissions import (
    STAFF_ROLES,
    active_super_admin_count,
    can_manage_target_user,
    get_active_organization,
    get_target_organization_for_create,
    role_required,
    scope_queryset_to_org,
)
from accounts.utils import (
    ALLOWED_IMAGE_EXTENSIONS,
    log_activity,
    validate_uploaded_file,
)
from customers.models import Customer
from organizations.models import Branch, Organization


DEFAULT_MODULES = [
    ('dashboard', 'Dashboard'),
    ('organizations', 'Organizations & Branches'),
    ('vehicles', 'Vehicle Management'),
    ('drivers', 'Driver Management'),
    ('customers', 'Customer Management'),
    ('bookings', 'Booking Management'),
    ('trips', 'Trip Management'),
    ('fuel', 'Fuel & Diesel'),
    ('expenses', 'Expense Management'),
    ('maintenance', 'Maintenance Management'),
    ('finance', 'Invoices & Payments'),
    ('reports', 'Reports & P&L'),
    ('notifications', 'Notifications'),
    ('users', 'User & Role Management'),
]


def _post_login_redirect(user):
    if user.is_driver:
        return redirect('dashboard:driver_portal')
    if user.is_customer:
        return redirect('dashboard:customer_portal')
    return redirect('dashboard:home')


def login_view(request):
    if request.user.is_authenticated:
        return _post_login_redirect(request.user)

    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '')
        user = authenticate(request, username=username, password=password)
        if user is not None:
            if not user.is_active:
                messages.error(request, 'Your account is deactivated. Contact your administrator.')
            else:
                login(request, user)
                log_activity(
                    request,
                    ActivityLog.Action.LOGIN,
                    'accounts',
                    f'User {user.username} logged in.',
                    obj=user,
                    user=user,
                )
                next_url = request.POST.get('next') or request.GET.get('next')
                if next_url and url_has_allowed_host_and_scheme(
                    next_url,
                    allowed_hosts={request.get_host()},
                    require_https=request.is_secure(),
                ):
                    return redirect(next_url)
                return _post_login_redirect(user)
        else:
            inactive_candidate = User.objects.filter(username=username).first()
            if inactive_candidate and not inactive_candidate.is_active and inactive_candidate.check_password(password):
                messages.error(request, 'Your account is deactivated. Contact your administrator.')
            else:
                messages.error(request, 'Invalid username or password.')

    return render(request, 'accounts/login.html', {
        'next': request.GET.get('next', ''),
    })


@login_required
def logout_view(request):
    if request.method == 'POST':
        log_activity(
            request,
            ActivityLog.Action.LOGOUT,
            'accounts',
            f'User {request.user.username} logged out.',
            obj=request.user,
        )
        logout(request)
        messages.success(request, 'You have been logged out safely.')
        return redirect('accounts:login')
    return redirect('dashboard:home')


def register_view(request):
    """Customer self-registration creating both User and Customer profile."""
    if request.user.is_authenticated:
        return _post_login_redirect(request.user)

    organizations = Organization.objects.filter(is_active=True).order_by('name')
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        email = request.POST.get('email', '').strip()
        full_name = request.POST.get('full_name', '').strip()
        phone = request.POST.get('phone', '').strip()
        address = request.POST.get('address', '').strip()
        gst_number = request.POST.get('gst_number', '').strip()
        org_id = request.POST.get('organization', '').strip()
        password = request.POST.get('password', '')
        confirm_password = request.POST.get('confirm_password', '')

        errors = []
        if not username or not email or not full_name or not phone or not password:
            errors.append('Username, full name, email, phone, and password are required.')
        if password != confirm_password:
            errors.append('Passwords do not match.')
        if len(password) < 8:
            errors.append('Password must be at least 8 characters long.')
        if User.objects.filter(username__iexact=username).exists():
            errors.append('That username is already taken.')

        org = None
        if org_id:
            org = Organization.objects.filter(pk=org_id, is_active=True).first()
        elif organizations.count() == 1:
            org = organizations.first()
        if org is None:
            errors.append('Please select a valid transport organization.')

        if errors:
            for err in errors:
                messages.error(request, err)
        else:
            name_parts = full_name.split(None, 1)
            first_name = name_parts[0]
            last_name = name_parts[1] if len(name_parts) > 1 else ''
            with transaction.atomic():
                user = User.objects.create_user(
                    username=username,
                    email=email,
                    password=password,
                    first_name=first_name,
                    last_name=last_name,
                    phone=phone,
                    role=User.Role.CUSTOMER,
                    organization=org,
                )
                Customer.objects.create(
                    organization=org,
                    user=user,
                    name=full_name,
                    contact_person=full_name,
                    mobile=phone,
                    email=email,
                    address=address or 'Address pending',
                    billing_address=address or 'Address pending',
                    gst_number=gst_number,
                    customer_type=Customer.CustomerType.INDIVIDUAL,
                )
                log_activity(
                    request,
                    ActivityLog.Action.CREATE,
                    'accounts',
                    f'Customer registered account: {user.username}',
                    obj=user,
                    organization=org,
                    user=user,
                )
            messages.success(request, 'Registration successful! You can now sign in.')
            return redirect('accounts:login')

    return render(request, 'accounts/register.html', {
        'organizations': organizations,
    })


@login_required
def profile_view(request):
    user = request.user
    if request.method == 'POST':
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        email = request.POST.get('email', '').strip()
        phone = request.POST.get('phone', '').strip()
        profile_image = request.FILES.get('profile_image')

        valid, err = validate_uploaded_file(profile_image, allowed_extensions=ALLOWED_IMAGE_EXTENSIONS)
        if not valid:
            messages.error(request, err)
            return render(request, 'accounts/profile.html', {'user_obj': user})

        user.first_name = first_name
        user.last_name = last_name
        user.email = email
        user.phone = phone
        if profile_image:
            user.profile_image = profile_image
        user.save()

        log_activity(request, ActivityLog.Action.UPDATE, 'accounts', 'Updated profile details', obj=user)
        messages.success(request, 'Profile updated successfully.')
        return redirect('accounts:profile')

    return render(request, 'accounts/profile.html', {'user_obj': user})


@login_required
def change_password_view(request):
    if request.method == 'POST':
        form = PasswordChangeForm(request.user, request.POST)
        if form.is_valid():
            user = form.save()
            update_session_auth_hash(request, user)
            log_activity(request, ActivityLog.Action.SECURITY, 'accounts', 'Changed account password', obj=user)
            messages.success(request, 'Your password has been updated.')
            return redirect('accounts:profile')
        for field, errs in form.errors.items():
            for err in errs:
                messages.error(request, err)
    else:
        form = PasswordChangeForm(request.user)
    return render(request, 'accounts/change_password.html', {'form': form})


@role_required(User.Role.SUPER_ADMIN, User.Role.ADMIN)
def user_list(request):
    q = request.GET.get('q', '').strip()
    role_filter = request.GET.get('role', '').strip()
    status_filter = request.GET.get('status', '').strip()

    qs = User.objects.select_related('organization', 'branch').order_by('-date_joined')
    if not request.user.is_super_admin:
        if not request.user.organization_id:
            qs = qs.none()
        else:
            qs = qs.filter(organization=request.user.organization).exclude(
                Q(is_superuser=True) | Q(role=User.Role.SUPER_ADMIN)
            )
    else:
        active_org = get_active_organization(request)
        if active_org:
            qs = qs.filter(organization=active_org)

    if q:
        qs = qs.filter(
            Q(username__icontains=q)
            | Q(first_name__icontains=q)
            | Q(last_name__icontains=q)
            | Q(email__icontains=q)
            | Q(phone__icontains=q)
        )
    if role_filter:
        qs = qs.filter(role=role_filter)
    if status_filter == 'active':
        qs = qs.filter(is_active=True)
    elif status_filter == 'inactive':
        qs = qs.filter(is_active=False)

    paginator = Paginator(qs, 15)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'accounts/user_list.html', {
        'page_obj': page_obj,
        'role_choices': User.Role.choices,
        'q': q,
        'role_filter': role_filter,
        'status_filter': status_filter,
    })


@role_required(User.Role.SUPER_ADMIN, User.Role.ADMIN)
def user_create(request):
    organizations = Organization.objects.filter(is_active=True).order_by('name')
    if not request.user.is_super_admin:
        organizations = organizations.filter(pk=request.user.organization_id)
        allowed_roles = [r for r in User.Role.choices if r[0] not in (User.Role.SUPER_ADMIN, User.Role.ADMIN)]
    else:
        allowed_roles = list(User.Role.choices)

    branches = Branch.objects.filter(is_active=True).select_related('organization')
    if not request.user.is_super_admin and request.user.organization_id:
        branches = branches.filter(organization=request.user.organization)

    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        email = request.POST.get('email', '').strip()
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        phone = request.POST.get('phone', '').strip()
        role = request.POST.get('role', User.Role.CUSTOMER).strip()
        password = request.POST.get('password', '')
        org_id = request.POST.get('organization', '').strip()
        branch_id = request.POST.get('branch', '').strip()
        is_active = request.POST.get('is_active') == 'on'
        profile_image = request.FILES.get('profile_image')

        valid_roles = {r[0] for r in allowed_roles}
        if role not in valid_roles:
            messages.error(request, 'You are not allowed to assign that role.')
            return render(request, 'accounts/user_form.html', {
                'mode': 'create',
                'allowed_roles': allowed_roles,
                'organizations': organizations,
                'branches': branches,
            })

        if not username or not password:
            messages.error(request, 'Username and password are required.')
        elif User.objects.filter(username__iexact=username).exists():
            messages.error(request, 'Username already exists.')
        else:
            valid, err = validate_uploaded_file(profile_image, allowed_extensions=ALLOWED_IMAGE_EXTENSIONS)
            if not valid:
                messages.error(request, err)
            else:
                org = None
                if request.user.is_super_admin:
                    if org_id:
                        org = Organization.objects.filter(pk=org_id).first()
                    else:
                        org = get_target_organization_for_create(request)
                else:
                    org = request.user.organization

                branch = None
                if branch_id and org:
                    branch = Branch.objects.filter(pk=branch_id, organization=org).first()

                new_user = User.objects.create_user(
                    username=username,
                    email=email,
                    password=password,
                    first_name=first_name,
                    last_name=last_name,
                    phone=phone,
                    role=role,
                    organization=org,
                    branch=branch,
                    is_active=is_active,
                )
                if profile_image:
                    new_user.profile_image = profile_image
                    new_user.save()

                log_activity(
                    request,
                    ActivityLog.Action.CREATE,
                    'accounts',
                    f'Created user {new_user.username} with role {new_user.get_effective_role_display()}',
                    obj=new_user,
                    organization=org,
                )
                messages.success(request, f'User "{new_user.username}" created.')
                return redirect('accounts:user_list')

    return render(request, 'accounts/user_form.html', {
        'mode': 'create',
        'allowed_roles': allowed_roles,
        'organizations': organizations,
        'branches': branches,
    })


@role_required(User.Role.SUPER_ADMIN, User.Role.ADMIN)
def user_edit(request, pk):
    target = get_object_or_404(User, pk=pk)
    if not can_manage_target_user(request.user, target):
        raise PermissionDenied('You cannot modify this user account.')

    organizations = Organization.objects.filter(is_active=True).order_by('name')
    if not request.user.is_super_admin:
        organizations = organizations.filter(pk=request.user.organization_id)
        if target.pk == request.user.pk:
            allowed_roles = [(target.effective_role, target.get_effective_role_display())]
        else:
            allowed_roles = [r for r in User.Role.choices if r[0] not in (User.Role.SUPER_ADMIN, User.Role.ADMIN)]
    else:
        allowed_roles = list(User.Role.choices)

    branches = Branch.objects.filter(is_active=True).select_related('organization')
    if not request.user.is_super_admin and request.user.organization_id:
        branches = branches.filter(organization=request.user.organization)

    if request.method == 'POST':
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        email = request.POST.get('email', '').strip()
        phone = request.POST.get('phone', '').strip()
        new_role = request.POST.get('role', target.effective_role).strip()
        new_password = request.POST.get('password', '').strip()
        org_id = request.POST.get('organization', '').strip()
        branch_id = request.POST.get('branch', '').strip()
        is_active = request.POST.get('is_active') == 'on'
        profile_image = request.FILES.get('profile_image')

        valid_roles = {r[0] for r in allowed_roles}
        if new_role not in valid_roles:
            messages.error(request, 'You are not permitted to assign that role.')
            return redirect('accounts:user_edit', pk=target.pk)

        # Protect last active Super Admin from demotion or deactivation
        if target.is_super_admin:
            demoting = new_role != User.Role.SUPER_ADMIN
            deactivating = not is_active
            if (demoting or deactivating) and active_super_admin_count() <= 1:
                messages.error(request, 'Cannot deactivate or demote the last active Super Admin.')
                return redirect('accounts:user_edit', pk=target.pk)

        valid, err = validate_uploaded_file(profile_image, allowed_extensions=ALLOWED_IMAGE_EXTENSIONS)
        if not valid:
            messages.error(request, err)
            return redirect('accounts:user_edit', pk=target.pk)

        target.first_name = first_name
        target.last_name = last_name
        target.email = email
        target.phone = phone
        target.role = new_role
        target.is_superuser = (new_role == User.Role.SUPER_ADMIN)
        target.is_staff = new_role in (User.Role.SUPER_ADMIN, User.Role.ADMIN)
        target.is_active = is_active

        if request.user.is_super_admin:
            target.organization = Organization.objects.filter(pk=org_id).first() if org_id else None
        if branch_id and target.organization:
            target.branch = Branch.objects.filter(pk=branch_id, organization=target.organization).first()
        elif not branch_id:
            target.branch = None

        if profile_image:
            target.profile_image = profile_image
        if new_password:
            target.set_password(new_password)
        target.save()

        log_activity(
            request,
            ActivityLog.Action.UPDATE,
            'accounts',
            f'Updated user {target.username} (role={target.role}, active={target.is_active})',
            obj=target,
            organization=target.organization,
        )
        messages.success(request, f'User "{target.username}" updated.')
        return redirect('accounts:user_list')

    return render(request, 'accounts/user_form.html', {
        'mode': 'edit',
        'target_user': target,
        'allowed_roles': allowed_roles,
        'organizations': organizations,
        'branches': branches,
    })


@role_required(User.Role.SUPER_ADMIN, User.Role.ADMIN)
def user_toggle_active(request, pk):
    if request.method != 'POST':
        return redirect('accounts:user_list')
    target = get_object_or_404(User, pk=pk)
    if not can_manage_target_user(request.user, target):
        raise PermissionDenied('You cannot modify this user.')

    if target.pk == request.user.pk:
        messages.error(request, 'You cannot deactivate your own logged-in account.')
        return redirect('accounts:user_list')

    if target.is_super_admin and target.is_active and active_super_admin_count() <= 1:
        messages.error(request, 'Cannot deactivate the last active Super Admin.')
        return redirect('accounts:user_list')

    target.is_active = not target.is_active
    target.save(update_fields=['is_active', 'updated_at'])
    state_label = 'activated' if target.is_active else 'deactivated'
    log_activity(request, ActivityLog.Action.STATUS_CHANGE, 'accounts', f'{state_label} user {target.username}', obj=target)
    messages.success(request, f'User "{target.username}" {state_label}.')
    return redirect('accounts:user_list')


@role_required(User.Role.SUPER_ADMIN, User.Role.ADMIN)
def user_delete(request, pk):
    if request.method != 'POST':
        return redirect('accounts:user_list')
    target = get_object_or_404(User, pk=pk)
    if not can_manage_target_user(request.user, target):
        raise PermissionDenied('You cannot delete this user.')
    if target.pk == request.user.pk:
        messages.error(request, 'You cannot delete your own logged-in account.')
        return redirect('accounts:user_list')
    if target.is_super_admin and active_super_admin_count() <= 1:
        messages.error(request, 'Cannot delete the last active Super Admin.')
        return redirect('accounts:user_list')

    username = target.username
    org = target.organization
    try:
        target.delete()
        log_activity(request, ActivityLog.Action.DELETE, 'accounts', f'Deleted user {username}', organization=org)
        messages.success(request, f'User "{username}" deleted.')
    except Exception:
        messages.error(request, f'Cannot delete "{username}" because historical records depend on it. Deactivate instead.')
    return redirect('accounts:user_list')


@role_required(*STAFF_ROLES)
def activity_log_list(request):
    qs = scope_queryset_to_org(ActivityLog.objects.select_related('user', 'organization'), request)
    action = request.GET.get('action', '').strip()
    module = request.GET.get('module', '').strip()
    q = request.GET.get('q', '').strip()

    if action:
        qs = qs.filter(action=action)
    if module:
        qs = qs.filter(module__icontains=module)
    if q:
        qs = qs.filter(
            Q(description__icontains=q)
            | Q(object_repr__icontains=q)
            | Q(user__username__icontains=q)
        )

    paginator = Paginator(qs, 25)
    page_obj = paginator.get_page(request.GET.get('page'))
    return render(request, 'accounts/activity_logs.html', {
        'page_obj': page_obj,
        'action_choices': ActivityLog.Action.choices,
        'selected_action': action,
        'selected_module': module,
        'q': q,
    })


@role_required(User.Role.SUPER_ADMIN)
def permission_matrix(request):
    if request.method == 'POST':
        for role_key, _ in User.Role.choices:
            for mod_key, _ in DEFAULT_MODULES:
                can_view = request.POST.get(f'{role_key}__{mod_key}__view') == 'on'
                can_create = request.POST.get(f'{role_key}__{mod_key}__create') == 'on'
                can_edit = request.POST.get(f'{role_key}__{mod_key}__edit') == 'on'
                can_delete = request.POST.get(f'{role_key}__{mod_key}__delete') == 'on'
                if role_key == User.Role.SUPER_ADMIN:
                    can_view = can_create = can_edit = can_delete = True
                RolePermissionSetting.objects.update_or_create(
                    role=role_key,
                    module=mod_key,
                    defaults={
                        'can_view': can_view,
                        'can_create': can_create,
                        'can_edit': can_edit,
                        'can_delete': can_delete,
                    },
                )
        log_activity(request, ActivityLog.Action.UPDATE, 'accounts', 'Updated role permission matrix')
        messages.success(request, 'Role permissions saved.')
        return redirect('accounts:permission_matrix')

    existing = {
        (p.role, p.module): p
        for p in RolePermissionSetting.objects.all()
    }
    matrix = []
    for role_key, role_label in User.Role.choices:
        row_mods = []
        for mod_key, mod_label in DEFAULT_MODULES:
            perm = existing.get((role_key, mod_key))
            if perm is None:
                is_full = role_key in (User.Role.SUPER_ADMIN, User.Role.ADMIN)
                perm = RolePermissionSetting(
                    role=role_key,
                    module=mod_key,
                    can_view=is_full or (role_key == User.Role.TRANSPORT_MANAGER and mod_key in ('dashboard', 'vehicles', 'drivers', 'customers', 'bookings', 'trips', 'fuel', 'expenses', 'maintenance', 'reports', 'notifications')) or (role_key == User.Role.ACCOUNTANT and mod_key in ('dashboard', 'customers', 'fuel', 'expenses', 'finance', 'reports', 'notifications')),
                    can_create=is_full or (role_key == User.Role.TRANSPORT_MANAGER and mod_key in ('vehicles', 'drivers', 'customers', 'bookings', 'trips', 'fuel', 'expenses', 'maintenance')) or (role_key == User.Role.ACCOUNTANT and mod_key in ('fuel', 'expenses', 'finance')),
                    can_edit=is_full or (role_key == User.Role.TRANSPORT_MANAGER and mod_key in ('vehicles', 'drivers', 'customers', 'bookings', 'trips', 'fuel', 'expenses', 'maintenance')) or (role_key == User.Role.ACCOUNTANT and mod_key in ('fuel', 'expenses', 'finance')),
                    can_delete=(role_key == User.Role.SUPER_ADMIN),
                )
            row_mods.append({'key': mod_key, 'label': mod_label, 'perm': perm})
        matrix.append({'role_key': role_key, 'role_label': role_label, 'modules': row_mods})

    return render(request, 'accounts/permission_matrix.html', {
        'matrix': matrix,
        'modules': DEFAULT_MODULES,
    })


@role_required(User.Role.SUPER_ADMIN)
def system_settings_view(request):
    integrations = [
        {
            'name': 'Google Maps API',
            'configured': bool(settings.GOOGLE_MAPS_API_KEY),
            'env_var': 'GOOGLE_MAPS_API_KEY',
            'purpose': 'Route mapping, geocoding, and automatic distance estimation',
            'fallback': 'Manual address & coordinate entry with Haversine distance estimate and OpenStreetMap links.',
        },
        {
            'name': 'Razorpay Payment Gateway',
            'configured': bool(settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET),
            'env_var': 'RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET, RAZORPAY_WEBHOOK_SECRET',
            'purpose': (
                'Online Razorpay booking & invoice checkout'
                + (' (Webhook signing active)' if getattr(settings, 'RAZORPAY_WEBHOOK_SECRET', '') else ' (Webhook signing inactive: set RAZORPAY_WEBHOOK_SECRET)')
            ),
            'fallback': 'Manual/verified UPI, Bank Transfer, Cheque, and Cash payment recording.',
        },
        {
            'name': 'SMTP Email Service',
            'configured': bool(settings.EMAIL_HOST),
            'env_var': 'EMAIL_BACKEND, EMAIL_HOST, EMAIL_PORT, EMAIL_HOST_USER, EMAIL_HOST_PASSWORD',
            'purpose': 'Password reset emails and automated email notifications',
            'fallback': 'Console email backend and in-app notification center.',
        },
        {
            'name': 'SMS / WhatsApp Gateway',
            'configured': bool(settings.SMS_WEBHOOK_URL or settings.WHATSAPP_WEBHOOK_URL),
            'env_var': 'SMS_WEBHOOK_URL, WHATSAPP_WEBHOOK_URL',
            'purpose': 'Trip & payment SMS/WhatsApp alerts',
            'fallback': 'In-app notifications with full alert history.',
        },
        {
            'name': 'FASTag API Integration',
            'configured': bool(settings.FASTAG_API_URL),
            'env_var': 'FASTAG_API_URL',
            'purpose': 'Automated toll transaction sync',
            'fallback': 'Direct FASTag expense entry under Expense Management.',
        },
        {
            'name': 'Google Gemini AI Assistant',
            'configured': bool(getattr(settings, 'GEMINI_API_KEY', '')),
            'env_var': 'GEMINI_API_KEY, GEMINI_MODEL',
            'purpose': 'Natural-language AI phrasing over verified TMS analytics',
            'fallback': 'Built-in deterministic Rule-Based Transport Business Assistant.',
        },
    ]
    return render(request, 'accounts/system_settings.html', {
        'integrations': integrations,
        'db_engine': settings.DATABASES['default']['ENGINE'],
        'time_zone': settings.TIME_ZONE,
    })


@role_required(User.Role.SUPER_ADMIN)
def database_backup_export(request):
    """Download a safe JSON data snapshot via Django's dumpdata command."""
    if request.method != 'POST':
        return redirect('accounts:system_settings')
    buf = io.StringIO()
    call_command(
        'dumpdata',
        'organizations',
        'vehicles',
        'drivers',
        'customers',
        'bookings',
        'trips',
        'fuel',
        'maintenance',
        'expenses',
        'finance',
        'notifications',
        indent=2,
        stdout=buf,
    )
    log_activity(request, ActivityLog.Action.EXPORT, 'accounts', 'Downloaded database JSON backup snapshot')
    timestamp = timezone.now().strftime('%Y%m%d_%H%M%S')
    response = HttpResponse(buf.getvalue(), content_type='application/json')
    response['Content-Disposition'] = f'attachment; filename="smart_tms_backup_{timestamp}.json"'
    return response
