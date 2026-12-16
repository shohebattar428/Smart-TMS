from functools import wraps
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from accounts.models import ActivityLog, User
from organizations.models import Organization


STAFF_ROLES = (
    User.Role.SUPER_ADMIN,
    User.Role.ADMIN,
    User.Role.TRANSPORT_MANAGER,
    User.Role.ACCOUNTANT,
)

OPERATIONS_ROLES = (
    User.Role.SUPER_ADMIN,
    User.Role.ADMIN,
    User.Role.TRANSPORT_MANAGER,
)

FINANCE_ROLES = (
    User.Role.SUPER_ADMIN,
    User.Role.ADMIN,
    User.Role.ACCOUNTANT,
)

REPORT_ROLES = (
    User.Role.SUPER_ADMIN,
    User.Role.ADMIN,
    User.Role.TRANSPORT_MANAGER,
    User.Role.ACCOUNTANT,
)


def role_required(*allowed_roles):
    """Decorator enforcing backend role-based access control."""
    def decorator(view_func):
        @login_required
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            user = request.user
            if user.effective_role in allowed_roles:
                return view_func(request, *args, **kwargs)
            messages.error(request, 'You do not have permission to access that section.')
            raise PermissionDenied('Insufficient role permissions.')
        return _wrapped
    return decorator


def get_active_organization(request):
    """
    Resolve the active organization for the current request.
    - Super Admins can switch active organization via session or view all (None).
    - All other users are strictly locked to their assigned organization.
    """
    user = request.user
    if not user.is_authenticated:
        return None
    if user.is_super_admin:
        org_id = request.session.get('active_org_id')
        if org_id:
            org = Organization.objects.filter(pk=org_id, is_active=True).first()
            if org:
                return org
            request.session.pop('active_org_id', None)
        return None
    if user.organization_id and user.organization.is_active:
        return user.organization
    return None


def get_target_organization_for_create(request):
    """
    Determine organization when creating a new record.
    For Super Admin: uses active session org, else user.organization, else first active org.
    For others: strictly user.organization (only when active).
    """
    user = request.user
    if user.is_super_admin:
        active = get_active_organization(request)
        if active:
            return active
        if user.organization and user.organization.is_active:
            return user.organization
        return Organization.objects.filter(is_active=True).first()
    if user.organization_id and user.organization.is_active:
        return user.organization
    return None


def scope_queryset_to_org(queryset, request, org_field='organization'):
    """Restrict any queryset to the user's authorized organization."""
    user = request.user
    if not user.is_authenticated:
        return queryset.none()
    if user.is_super_admin:
        active_org = get_active_organization(request)
        if active_org is not None:
            return queryset.filter(**{org_field: active_org})
        return queryset
    if not user.organization_id or not user.organization.is_active:
        return queryset.none()
    return queryset.filter(**{org_field: user.organization})


def get_org_object_or_404(model_or_qs, request, org_field='organization', **lookup):
    """IDOR-safe object lookup scoped to the user's authorized organization."""
    qs = model_or_qs.objects.all() if hasattr(model_or_qs, 'objects') else model_or_qs
    scoped = scope_queryset_to_org(qs, request, org_field=org_field)
    return get_object_or_404(scoped, **lookup)


def active_super_admin_count():
    return User.objects.filter(is_active=True).filter(
        Q(is_superuser=True) | Q(role=User.Role.SUPER_ADMIN)
    ).count()


def can_manage_target_user(actor, target_user):
    """Enforce Super Admin protection and organization isolation on user management."""
    if actor.is_super_admin:
        return True
    if actor.effective_role == User.Role.ADMIN:
        if target_user.is_super_admin or target_user.effective_role == User.Role.ADMIN:
            return actor.pk == target_user.pk
        if actor.organization_id is None:
            return target_user.organization_id is None
        return actor.organization_id == target_user.organization_id
    return False


def requires_email_verification(user):
    """
    Self-registered customer accounts must verify their email via OTP before
    accessing account login, portal booking/payment creation, or 2FA settings.
    Pre-existing/seeded/admin-created accounts remain unaffected for login while
    still requiring verified email before enabling email-based 2FA.
    """
    if not user or not getattr(user, 'pk', None):
        return False
    if user.email_verified:
        return False
    if user.role != User.Role.CUSTOMER:
        return False
    return user.activity_logs.filter(
        module='accounts',
        action=ActivityLog.Action.CREATE,
        description__startswith='Customer registered account:',
    ).exists()
