import io
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme

from accounts.models import ActivityLog, OTPVerification, RolePermissionSetting, User
from accounts.otp_service import (
    get_resend_wait_seconds,
    invalidate_otps,
    issue_otp,
    verify_otp,
)
from notifications.models import Notification
from notifications.services import (
    get_or_create_preference,
    is_sms_configured,
    is_smtp_configured,
    is_whatsapp_configured,
    notify_user,
    send_email_reliable,
)
from accounts.permissions import (
    STAFF_ROLES,
    active_super_admin_count,
    can_manage_target_user,
    get_active_organization,
    get_target_organization_for_create,
    requires_email_verification,
    role_required,
    scope_queryset_to_org,
)
from accounts.utils import (
    ALLOWED_IMAGE_EXTENSIONS,
    log_activity,
    safe_get_by_pk,
    validate_uploaded_file,
)
from customers.models import Customer
from drivers.models import Driver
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


def _mask_email(email):
    """Mask email for safe display on OTP confirmation screens."""
    clean = (email or '').strip()
    if '@' not in clean:
        return clean
    local, domain = clean.split('@', 1)
    if len(local) <= 2:
        return f"{local[0]}***@{domain}" if local else f"***@{domain}"
    return f"{local[:2]}{'*' * min(5, len(local) - 2)}@{domain}"


def _send_welcome_email(request, user, org=None):
    """Send branded HTML + text welcome email when a user registers or is onboarded."""
    if not user or not user.email:
        return
    target_org = org or user.organization
    login_url = request.build_absolute_uri(reverse('accounts:login'))
    send_email_reliable(
        to_email=user.email,
        subject='Welcome to Smart-TMS',
        template_name='welcome_email',
        context={
            'recipient_name': user.get_full_name() or user.username,
            'role_label': user.get_effective_role_display(),
            'username': user.username,
            'organization_name': target_org.name if target_org else 'Smart-TMS Transport Management',
            'badge_text': 'Welcome Onboard',
            'action_url': login_url,
            'action_label': 'Sign In to Smart-TMS',
        },
        recipient=user,
        organization=target_org,
        category=Notification.Category.SYSTEM,
        is_critical=True,
    )


def _complete_login(request, user, next_url=''):
    """Log user in, record login activity, ensure notification defaults, and redirect safely."""
    login(request, user)
    get_or_create_preference(user)
    log_activity(
        request,
        ActivityLog.Action.LOGIN,
        'accounts',
        f'User {user.username} logged in.',
        obj=user,
        user=user,
    )
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return _post_login_redirect(user)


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
            elif not user.is_super_admin and user.organization_id and not user.organization.is_active:
                messages.error(request, 'Your organization is currently inactive. Contact platform support.')
            elif requires_email_verification(user):
                request.session['pending_verify_email'] = (user.email or '').strip().lower()
                messages.warning(
                    request,
                    'Please verify your email address with the 6-digit OTP sent to your email before signing in.',
                )
                return redirect('accounts:verify_email')
            else:
                next_url = request.POST.get('next') or request.GET.get('next') or ''
                if user.two_factor_enabled and user.email and user.email_verified:
                    request.session['pending_2fa_user_id'] = user.pk
                    request.session['pending_2fa_next'] = next_url
                    ok, msg, _ = issue_otp(
                        destination=user.email,
                        purpose=OTPVerification.Purpose.LOGIN_2FA,
                        user=user,
                    )
                    if ok:
                        messages.info(request, 'Two-step verification enabled: enter the 6-digit OTP sent to your email.')
                    else:
                        messages.warning(request, msg)
                    return redirect('accounts:login_otp')
                return _complete_login(request, user, next_url=next_url)
        else:
            inactive_candidate = User.objects.filter(username=username).first()
            if inactive_candidate and not inactive_candidate.is_active and inactive_candidate.check_password(password):
                messages.error(request, 'Your account is deactivated. Contact your administrator.')
            else:
                messages.error(request, 'Invalid username or password.')

    return render(request, 'accounts/login.html', {
        'next': request.GET.get('next', ''),
        'pending_verify_email': request.session.get('pending_verify_email', ''),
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


def _ensure_customer_profile_for_user(
    user,
    *,
    organization=None,
    branch=None,
    name='',
    phone='',
    email='',
    address='',
    gst_number='',
):
    """
    Ensure a Customer user has a linked Customer profile without creating duplicates.
    Must be called within transaction.atomic() alongside user creation/updates.
    """
    if not user or user.effective_role != User.Role.CUSTOMER:
        return None, False
    existing = Customer.objects.filter(user=user).first()
    if existing:
        return existing, False
    target_org = organization or user.organization
    if target_org is None:
        raise ValueError('A valid organization is required to create a Customer profile.')
    display_name = (name or user.get_full_name() or user.username).strip()[:200]
    clean_address = (address or 'Address pending').strip()
    clean_mobile = (phone or user.phone or 'Pending').strip()[:20]
    clean_email = (email or user.email or '').strip()
    customer, created = Customer.objects.get_or_create(
        user=user,
        defaults={
            'organization': target_org,
            'branch': branch if branch is not None else user.branch,
            'name': display_name,
            'contact_person': display_name[:150],
            'mobile': clean_mobile,
            'email': clean_email,
            'address': clean_address,
            'billing_address': clean_address,
            'gst_number': (gst_number or '').strip().upper()[:20],
            'customer_type': Customer.CustomerType.INDIVIDUAL,
        },
    )
    return customer, created


def _ensure_driver_profile_for_user(
    user,
    *,
    organization=None,
    branch=None,
    name='',
    phone='',
    email='',
):
    """
    Ensure a Driver user has a linked Driver profile without creating duplicates.
    Must be called within transaction.atomic() alongside user creation/updates.
    """
    if not user or user.effective_role != User.Role.DRIVER:
        return None, False
    existing = Driver.objects.filter(user=user).first()
    if existing:
        return existing, False
    target_org = organization or user.organization
    if target_org is None:
        raise ValueError('A valid organization is required to create a Driver profile.')
    display_name = (name or user.get_full_name() or user.username).strip()[:150]
    clean_mobile = (phone or user.phone or 'Pending').strip()[:20]
    clean_email = (email or user.email or '').strip()
    placeholder_licence = f'PENDING-{user.pk}'[:50]
    driver, created = Driver.objects.get_or_create(
        user=user,
        defaults={
            'organization': target_org,
            'branch': branch if branch is not None else user.branch,
            'full_name': display_name,
            'phone': clean_mobile,
            'email': clean_email,
            'licence_number': placeholder_licence,
        },
    )
    return driver, created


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
            org = safe_get_by_pk(Organization.objects.filter(is_active=True), org_id)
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
                _ensure_customer_profile_for_user(
                    user,
                    organization=org,
                    name=full_name,
                    phone=phone,
                    email=email,
                    address=address,
                    gst_number=gst_number,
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
            get_or_create_preference(user)
            _send_welcome_email(request, user, org=org)
            if email:
                ok_otp, _, _ = issue_otp(
                    destination=email,
                    purpose=OTPVerification.Purpose.EMAIL_VERIFICATION,
                    user=user,
                    bypass_cooldown=True,
                )
                request.session['pending_verify_email'] = email.lower()
                if ok_otp:
                    messages.success(request, 'Registration successful! Welcome email & 6-digit verification OTP sent to your email. You can verify your email anytime or sign in now.')
                else:
                    messages.success(request, 'Registration successful! You can now sign in.')
            else:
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
        two_factor_req = request.POST.get('two_factor_enabled') == 'on'
        profile_image = request.FILES.get('profile_image')

        valid, err = validate_uploaded_file(profile_image, allowed_extensions=ALLOWED_IMAGE_EXTENSIONS)
        if not valid:
            messages.error(request, err)
            return render(request, 'accounts/profile.html', {'user_obj': user})

        email_changed = (email.lower() != (user.email or '').strip().lower())
        user.first_name = first_name
        user.last_name = last_name
        user.email = email
        user.phone = phone
        if email_changed:
            user.email_verified = False
            user.two_factor_enabled = False
            request.session.pop('pending_verify_email', None)
        if two_factor_req:
            if not email or not user.email_verified or email_changed:
                messages.warning(
                    request,
                    'Please verify your email address via OTP before enabling two-step login verification.',
                )
                user.two_factor_enabled = False
            else:
                user.two_factor_enabled = True
        else:
            user.two_factor_enabled = False
        if profile_image:
            user.profile_image = profile_image
        user.save()

        log_activity(request, ActivityLog.Action.UPDATE, 'accounts', 'Updated profile details', obj=user)
        messages.success(request, 'Profile updated successfully.')
        return redirect('accounts:profile')

    return render(request, 'accounts/profile.html', {
        'user_obj': user,
        'smtp_status': is_smtp_configured(),
    })


@login_required
def change_password_view(request):
    if request.method == 'POST':
        form = PasswordChangeForm(request.user, request.POST)
        if form.is_valid():
            user = form.save()
            update_session_auth_hash(request, user)
            log_activity(request, ActivityLog.Action.SECURITY, 'accounts', 'Changed account password', obj=user)
            if user.email:
                send_email_reliable(
                    to_email=user.email,
                    subject='Smart-TMS Security Alert: Password Changed',
                    template_name='password_changed',
                    context={
                        'recipient_name': user.get_full_name() or user.username,
                        'method_label': 'account security settings',
                        'badge_text': 'Security Notice',
                    },
                    recipient=user,
                    organization=user.organization,
                    category=Notification.Category.SYSTEM,
                    is_critical=True,
                )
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
        if request.user.organization_id:
            qs = qs.filter(organization=request.user.organization)
        else:
            qs = qs.filter(organization__isnull=True)
        qs = qs.exclude(Q(is_superuser=True) | Q(role=User.Role.SUPER_ADMIN))
        role_choices = [r for r in User.Role.choices if r[0] != User.Role.SUPER_ADMIN]
    else:
        active_org = get_active_organization(request)
        if active_org:
            qs = qs.filter(organization=active_org)
        role_choices = list(User.Role.choices)

    total_authorized_users = qs.count()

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
    for listed_user in page_obj.object_list:
        listed_user.can_manage = can_manage_target_user(request.user, listed_user)

    return render(request, 'accounts/user_list.html', {
        'page_obj': page_obj,
        'role_choices': role_choices,
        'total_authorized_users': total_authorized_users,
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
                        org = safe_get_by_pk(Organization.objects.filter(is_active=True), org_id)
                    else:
                        org = get_target_organization_for_create(request)
                else:
                    org = request.user.organization

                if role in (User.Role.CUSTOMER, User.Role.DRIVER) and org is None:
                    role_label = 'Customer' if role == User.Role.CUSTOMER else 'Driver'
                    messages.error(
                        request,
                        f'Please select or create an active organization before creating a {role_label} account.',
                    )
                else:
                    branch = None
                    if branch_id and org:
                        branch = safe_get_by_pk(Branch.objects.all(), branch_id, organization=org)

                    with transaction.atomic():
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
                        if role == User.Role.CUSTOMER:
                            _ensure_customer_profile_for_user(
                                new_user,
                                organization=org,
                                branch=branch,
                                name=f'{first_name} {last_name}'.strip(),
                                phone=phone,
                                email=email,
                            )
                        elif role == User.Role.DRIVER:
                            _ensure_driver_profile_for_user(
                                new_user,
                                organization=org,
                                branch=branch,
                                name=f'{first_name} {last_name}'.strip(),
                                phone=phone,
                                email=email,
                            )

                        log_activity(
                            request,
                            ActivityLog.Action.CREATE,
                            'accounts',
                            f'Created user {new_user.username} with role {new_user.get_effective_role_display()}',
                            obj=new_user,
                            organization=org,
                        )
                    get_or_create_preference(new_user)
                    _send_welcome_email(request, new_user, org=org)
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

        if target.pk == request.user.pk and not is_active:
            messages.error(request, 'You cannot deactivate your own logged-in account.')
            return redirect('accounts:user_edit', pk=target.pk)

        valid, err = validate_uploaded_file(profile_image, allowed_extensions=ALLOWED_IMAGE_EXTENSIONS)
        if not valid:
            messages.error(request, err)
            return redirect('accounts:user_edit', pk=target.pk)

        next_org = target.organization
        if request.user.is_super_admin:
            next_org = safe_get_by_pk(Organization.objects.filter(is_active=True), org_id) if org_id else None
        if new_role == User.Role.CUSTOMER and next_org is None and not Customer.objects.filter(user=target).exists():
            messages.error(
                request,
                'Please assign an organization before setting this account to the Customer role.',
            )
            return redirect('accounts:user_edit', pk=target.pk)
        if new_role == User.Role.DRIVER and next_org is None and not Driver.objects.filter(user=target).exists():
            messages.error(
                request,
                'Please assign an organization before setting this account to the Driver role.',
            )
            return redirect('accounts:user_edit', pk=target.pk)

        with transaction.atomic():
            target.first_name = first_name
            target.last_name = last_name
            if email.lower() != (target.email or '').strip().lower():
                target.email_verified = False
                target.two_factor_enabled = False
            target.email = email
            target.phone = phone
            target.role = new_role
            target.is_superuser = (new_role == User.Role.SUPER_ADMIN)
            target.is_staff = new_role in (User.Role.SUPER_ADMIN, User.Role.ADMIN)
            target.is_active = is_active
            target.organization = next_org

            if branch_id and target.organization:
                target.branch = safe_get_by_pk(Branch.objects.all(), branch_id, organization=target.organization)
            elif not branch_id:
                target.branch = None

            if profile_image:
                target.profile_image = profile_image
            if new_password:
                target.set_password(new_password)
            target.save()

            if new_role == User.Role.CUSTOMER:
                _ensure_customer_profile_for_user(
                    target,
                    organization=target.organization,
                    branch=target.branch,
                    name=f'{first_name} {last_name}'.strip(),
                    phone=phone,
                    email=email,
                )
            elif new_role == User.Role.DRIVER:
                _ensure_driver_profile_for_user(
                    target,
                    organization=target.organization,
                    branch=target.branch,
                    name=f'{first_name} {last_name}'.strip(),
                    phone=phone,
                    email=email,
                )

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
    if target.email:
        send_email_reliable(
            to_email=target.email,
            subject=f'Smart-TMS Account {state_label.title()}',
            template_name='account_status',
            context={
                'recipient_name': target.get_full_name() or target.username,
                'status_message': f'Your Smart-TMS account ({target.username}) has been {state_label} by an administrator.',
                'badge_text': 'Account Status',
            },
            recipient=target,
            organization=target.organization,
            category=Notification.Category.SYSTEM,
            is_critical=True,
        )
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
    smtp_info = is_smtp_configured()
    sms_info = is_sms_configured()
    wa_info = is_whatsapp_configured()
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
            'name': 'Transactional Email Service',
            'configured': smtp_info['smtp_ready'],
            'env_var': (
                'EMAIL_BACKEND, BREVO_API_KEY, DEFAULT_FROM_EMAIL'
                if smtp_info.get('is_brevo_api')
                else 'EMAIL_BACKEND, EMAIL_HOST, EMAIL_PORT, EMAIL_HOST_USER, EMAIL_HOST_PASSWORD (or BREVO_API_KEY)'
            ),
            'purpose': (
                f"OTP & transactional emails via Brevo HTTPS API ({smtp_info['host']}:{smtp_info['port']}, sender {smtp_info['masked_user']})"
                if smtp_info['smtp_ready'] and smtp_info.get('is_brevo_api')
                else (
                    f"OTP & transactional emails ({smtp_info['host']}:{smtp_info['port']}, sender {smtp_info['masked_user']})"
                    if smtp_info['smtp_ready']
                    else 'OTP & automated email notifications (currently using local/console fallback backend)'
                )
            ),
            'fallback': 'Console email backend and in-app notification center.',
        },
        {
            'name': 'SMS Gateway (Twilio / MSG91)',
            'configured': sms_info['enabled'],
            'env_var': 'SMS_PROVIDER, TWILIO_ACCOUNT_SID/AUTH_TOKEN/FROM_NUMBER or MSG91_AUTH_KEY/TEMPLATE_ID/SENDER_ID',
            'purpose': f"Optional urgent SMS & OTP alerts ({sms_info['provider']})",
            'fallback': 'SMS alerts stay safely disabled until provider keys are set; Email + In-App remain active.',
        },
        {
            'name': 'WhatsApp Business Cloud API',
            'configured': wa_info['enabled'],
            'env_var': 'WHATSAPP_API_URL, WHATSAPP_ACCESS_TOKEN, WHATSAPP_PHONE_NUMBER_ID',
            'purpose': f"Optional official WhatsApp trip & payment updates ({wa_info['provider']})",
            'fallback': 'WhatsApp integration stays disabled until official Cloud API credentials are configured.',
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
        'smtp_info': smtp_info,
        'sms_info': sms_info,
        'wa_info': wa_info,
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


def verify_email_view(request):
    """Verify an email address using a cryptographically generated 6-digit single-use OTP."""
    if request.user.is_authenticated:
        initial_email = (request.user.email or '').strip().lower()
    else:
        initial_email = (
            request.GET.get('email')
            or request.session.get('pending_verify_email', '')
        ).strip().lower()

    if request.method == 'POST':
        action = request.POST.get('action', 'verify').strip()
        if request.user.is_authenticated:
            email = (request.user.email or '').strip().lower()
        else:
            email = (request.POST.get('email') or initial_email).strip().lower()
        if not email:
            messages.error(request, 'Please enter your email address.')
            return render(request, 'accounts/otp_verify.html', {
                'mode': 'email_verification',
                'page_title': 'Verify Email Address',
                'subtitle': 'Confirm your email address with a 6-digit one-time verification code.',
                'email': email,
                'masked_email': _mask_email(email),
                'purpose': OTPVerification.Purpose.EMAIL_VERIFICATION,
                'cooldown_seconds': 0,
                'allow_email_edit': not request.user.is_authenticated,
            })

        request.session['pending_verify_email'] = email
        if action == 'send':
            target_user = request.user if (request.user.is_authenticated and (request.user.email or '').lower() == email) else User.objects.filter(email__iexact=email, is_active=True).first()
            if target_user:
                ok, msg, _ = issue_otp(
                    destination=email,
                    purpose=OTPVerification.Purpose.EMAIL_VERIFICATION,
                    user=target_user,
                )
                if not ok and 'wait' in msg.lower():
                    messages.warning(request, msg)
                else:
                    messages.info(request, 'If an active account matches this email, a 6-digit verification code has been sent.')
            else:
                messages.info(request, 'If an active account matches this email, a 6-digit verification code has been sent.')
            return redirect('accounts:verify_email')

        otp_code = request.POST.get('otp_code', '').strip()
        ok, msg, otp_obj = verify_otp(
            destination=email,
            purpose=OTPVerification.Purpose.EMAIL_VERIFICATION,
            code=otp_code,
        )
        if ok:
            target_user = (otp_obj.user if otp_obj and otp_obj.user_id else None) or User.objects.filter(email__iexact=email, is_active=True).first()
            if target_user and not target_user.email_verified:
                target_user.email_verified = True
                target_user.save(update_fields=['email_verified', 'updated_at'])
            log_activity(
                request,
                ActivityLog.Action.SECURITY,
                'accounts',
                f'Verified email address via OTP for {target_user.username if target_user else email}',
                obj=target_user,
                user=target_user,
            )
            request.session.pop('pending_verify_email', None)
            messages.success(request, 'Email address verified successfully.')
            if request.user.is_authenticated:
                return redirect('accounts:profile')
            return redirect('accounts:login')
        messages.error(request, msg)
        initial_email = email

    return render(request, 'accounts/otp_verify.html', {
        'mode': 'email_verification',
        'page_title': 'Verify Email Address',
        'subtitle': 'Enter the 6-digit verification code sent to your email address.',
        'email': initial_email,
        'masked_email': _mask_email(initial_email),
        'purpose': OTPVerification.Purpose.EMAIL_VERIFICATION,
        'cooldown_seconds': get_resend_wait_seconds(initial_email, OTPVerification.Purpose.EMAIL_VERIFICATION) if initial_email else 0,
        'allow_email_edit': not request.user.is_authenticated,
        'expiry_minutes': getattr(settings, 'OTP_EXPIRY_MINUTES', 5),
    })


def login_otp_view(request):
    """Complete two-step login using a 6-digit OTP sent to the user's email."""
    user_id = request.session.get('pending_2fa_user_id')
    if not user_id:
        messages.error(request, 'No pending two-step verification session. Please sign in again.')
        return redirect('accounts:login')

    user = User.objects.filter(pk=user_id, is_active=True).first()
    if not user or not user.email:
        request.session.pop('pending_2fa_user_id', None)
        messages.error(request, 'Unable to verify two-step session. Please sign in again.')
        return redirect('accounts:login')

    if request.method == 'POST':
        otp_code = request.POST.get('otp_code', '').strip()
        ok, msg, _ = verify_otp(
            destination=user.email,
            purpose=OTPVerification.Purpose.LOGIN_2FA,
            code=otp_code,
        )
        if ok:
            next_url = request.session.pop('pending_2fa_next', '')
            request.session.pop('pending_2fa_user_id', None)
            messages.success(request, 'Two-step verification successful.')
            return _complete_login(request, user, next_url=next_url)
        messages.error(request, msg)

    return render(request, 'accounts/otp_verify.html', {
        'mode': 'login_2fa',
        'page_title': 'Two-Step Login Verification',
        'subtitle': 'Enter the 6-digit security OTP sent to your registered email to finish signing in.',
        'email': user.email.lower(),
        'masked_email': _mask_email(user.email),
        'purpose': OTPVerification.Purpose.LOGIN_2FA,
        'cooldown_seconds': get_resend_wait_seconds(user.email, OTPVerification.Purpose.LOGIN_2FA),
        'allow_email_edit': False,
        'expiry_minutes': getattr(settings, 'OTP_EXPIRY_MINUTES', 5),
    })


def resend_otp_view(request):
    """Safely resend OTP with server-side cooldown, rate limiting, and anti-enumeration."""
    if request.method != 'POST':
        return redirect('accounts:login')

    purpose = request.POST.get('purpose', '').strip()
    email = request.POST.get('email', '').strip().lower()
    valid_purposes = {
        OTPVerification.Purpose.EMAIL_VERIFICATION,
        OTPVerification.Purpose.PASSWORD_RESET,
        OTPVerification.Purpose.LOGIN_2FA,
    }
    if purpose not in valid_purposes:
        return JsonResponse({'ok': False, 'message': 'Invalid OTP purpose.'}, status=400) if request.headers.get('X-Requested-With') == 'XMLHttpRequest' else redirect('accounts:login')

    if purpose == OTPVerification.Purpose.LOGIN_2FA:
        uid = request.session.get('pending_2fa_user_id')
        target_user = User.objects.filter(pk=uid, is_active=True).first() if uid else None
        email = target_user.email.lower() if target_user and target_user.email else ''
    elif purpose == OTPVerification.Purpose.PASSWORD_RESET:
        email = (request.session.get('reset_otp_email') or email).strip().lower()
        target_user = User.objects.filter(email__iexact=email, is_active=True).first() if email else None
    else:
        email = (request.session.get('pending_verify_email') or (request.user.email if request.user.is_authenticated else '') or email).strip().lower()
        target_user = User.objects.filter(email__iexact=email, is_active=True).first() if email else None

    if not email:
        msg = 'No destination email found for resend.'
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'message': msg}, status=400)
        messages.error(request, msg)
        return redirect('accounts:login')

    wait_secs = get_resend_wait_seconds(email, purpose)
    if wait_secs > 0:
        msg = f'Please wait {wait_secs} second(s) before requesting a new OTP.'
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'message': msg, 'cooldown_seconds': wait_secs}, status=429)
        messages.warning(request, msg)
    elif target_user:
        ok, msg, _ = issue_otp(destination=email, purpose=purpose, user=target_user)
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({
                'ok': ok,
                'message': 'If an eligible account matches, a fresh OTP has been sent.' if purpose != OTPVerification.Purpose.LOGIN_2FA else msg,
                'cooldown_seconds': int(getattr(settings, 'OTP_RESEND_COOLDOWN_SECONDS', 60)) if ok else get_resend_wait_seconds(email, purpose),
            }, status=200 if ok else 429)
        messages.info(request, 'A fresh 6-digit OTP has been sent to your email.' if ok else msg)
    else:
        # Anti-enumeration neutral success response
        neutral_msg = 'If an eligible account matches that email, a fresh OTP has been sent.'
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': True, 'message': neutral_msg, 'cooldown_seconds': int(getattr(settings, 'OTP_RESEND_COOLDOWN_SECONDS', 60))})
        messages.info(request, neutral_msg)

    fallback_map = {
        OTPVerification.Purpose.LOGIN_2FA: 'accounts:login_otp',
        OTPVerification.Purpose.PASSWORD_RESET: 'accounts:password_reset_verify',
        OTPVerification.Purpose.EMAIL_VERIFICATION: 'accounts:verify_email',
    }
    return redirect(fallback_map.get(purpose, 'accounts:login'))


def password_reset_otp_request(request):
    """Step 1 of Password Recovery: accept email and issue hashed 6-digit OTP without user enumeration."""
    if request.method == 'POST':
        email = request.POST.get('email', '').strip().lower()
        if not email:
            messages.error(request, 'Please enter your registered email address.')
            return render(request, 'accounts/password_reset.html')

        request.session['reset_otp_email'] = email
        request.session.pop('reset_otp_verified_user_id', None)
        request.session.pop('reset_otp_verified_at', None)

        target_user = User.objects.filter(email__iexact=email, is_active=True).first()
        if target_user:
            issue_otp(
                destination=email,
                purpose=OTPVerification.Purpose.PASSWORD_RESET,
                user=target_user,
            )
            log_activity(
                request,
                ActivityLog.Action.SECURITY,
                'accounts',
                f'Requested password reset OTP for {target_user.username}',
                obj=target_user,
                user=target_user,
            )

        messages.info(
            request,
            'If an active account matches that email address, a 6-digit password reset code has been sent.',
        )
        return redirect('accounts:password_reset_verify')

    return render(request, 'accounts/password_reset.html')


def password_reset_otp_verify(request):
    """Step 2 of Password Recovery: verify the 6-digit OTP before allowing password entry."""
    email = (request.session.get('reset_otp_email') or '').strip().lower()
    if not email:
        messages.error(request, 'Please enter your email address first to receive a password reset OTP.')
        return redirect('accounts:password_reset')

    if request.method == 'POST':
        otp_code = request.POST.get('otp_code', '').strip()
        ok, msg, otp_obj = verify_otp(
            destination=email,
            purpose=OTPVerification.Purpose.PASSWORD_RESET,
            code=otp_code,
        )
        if ok and otp_obj and otp_obj.user_id and otp_obj.user.is_active:
            request.session['reset_otp_verified_user_id'] = otp_obj.user_id
            request.session['reset_otp_verified_id'] = otp_obj.pk
            request.session['reset_otp_verified_at'] = timezone.now().timestamp()
            messages.success(request, 'OTP verified. Choose a strong new password below.')
            return redirect('accounts:password_reset_set_new')
        messages.error(request, msg if not ok else 'Unable to locate an active account for this OTP.')

    return render(request, 'accounts/otp_verify.html', {
        'mode': 'password_reset',
        'page_title': 'Verify Password Reset OTP',
        'subtitle': 'Enter the 6-digit recovery code sent to your email address.',
        'email': email,
        'masked_email': _mask_email(email),
        'purpose': OTPVerification.Purpose.PASSWORD_RESET,
        'cooldown_seconds': get_resend_wait_seconds(email, OTPVerification.Purpose.PASSWORD_RESET),
        'allow_email_edit': False,
        'expiry_minutes': getattr(settings, 'OTP_EXPIRY_MINUTES', 5),
    })


def password_reset_otp_confirm(request):
    """Step 3 of Password Recovery: validate new password, update hash, invalidate OTPs, send confirmation email."""
    user_id = request.session.get('reset_otp_verified_user_id')
    verified_otp_id = request.session.get('reset_otp_verified_id')
    verified_at = request.session.get('reset_otp_verified_at')
    email = (request.session.get('reset_otp_email') or '').strip().lower()

    if not user_id or not verified_otp_id or not verified_at or (timezone.now().timestamp() - float(verified_at)) > 600:
        request.session.pop('reset_otp_verified_user_id', None)
        request.session.pop('reset_otp_verified_id', None)
        request.session.pop('reset_otp_verified_at', None)
        messages.error(request, 'Password reset verification session expired. Please request a new OTP.')
        return redirect('accounts:password_reset')

    user = User.objects.filter(pk=user_id, is_active=True).first()
    verified_otp = (
        OTPVerification.objects.filter(
            pk=verified_otp_id,
            user=user,
            purpose=OTPVerification.Purpose.PASSWORD_RESET,
            is_used=True,
            is_invalidated=False,
        ).first()
        if user
        else None
    )
    if not user or not verified_otp:
        request.session.pop('reset_otp_verified_user_id', None)
        request.session.pop('reset_otp_verified_id', None)
        request.session.pop('reset_otp_verified_at', None)
        messages.error(request, 'Valid OTP verification is required before resetting your password.')
        return redirect('accounts:password_reset')

    if request.method == 'POST':
        pw1 = request.POST.get('new_password1', '')
        pw2 = request.POST.get('new_password2', '')
        if pw1 != pw2:
            messages.error(request, 'The two password fields did not match.')
        else:
            try:
                validate_password(pw1, user=user)
            except ValidationError as exc:
                for err in exc.messages:
                    messages.error(request, err)
            else:
                user.set_password(pw1)
                user.save(update_fields=['password', 'updated_at'])
                verified_otp.is_invalidated = True
                verified_otp.save(update_fields=['is_invalidated'])
                if email:
                    invalidate_otps(email, OTPVerification.Purpose.PASSWORD_RESET)
                log_activity(
                    request,
                    ActivityLog.Action.SECURITY,
                    'accounts',
                    f'Completed OTP password reset for {user.username}',
                    obj=user,
                    user=user,
                )
                if user.email:
                    send_email_reliable(
                        to_email=user.email,
                        subject='Smart-TMS Security Alert: Password Reset Completed',
                        template_name='password_changed',
                        context={
                            'recipient_name': user.get_full_name() or user.username,
                            'method_label': 'OTP password recovery',
                            'badge_text': 'Security Notice',
                        },
                        recipient=user,
                        organization=user.organization,
                        category=Notification.Category.SYSTEM,
                        is_critical=True,
                    )
                request.session.pop('reset_otp_email', None)
                request.session.pop('reset_otp_verified_user_id', None)
                request.session.pop('reset_otp_verified_id', None)
                request.session.pop('reset_otp_verified_at', None)
                messages.success(request, 'Your password has been reset successfully. You can now sign in.')
                return redirect('accounts:login')

    return render(request, 'accounts/password_reset_confirm.html', {
        'validlink': True,
        'otp_mode': True,
        'masked_email': _mask_email(email or user.email),
    })
