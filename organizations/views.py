from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme

from accounts.models import ActivityLog, User
from accounts.permissions import get_active_organization, role_required, scope_queryset_to_org
from accounts.utils import ALLOWED_IMAGE_EXTENSIONS, log_activity, parse_decimal, safe_get_by_pk, validate_uploaded_file
from organizations.models import Branch, Organization


@role_required(User.Role.SUPER_ADMIN, User.Role.ADMIN)
def organization_list(request):
    if request.user.is_super_admin:
        orgs = Organization.objects.annotate(branch_count=Count('branches')).order_by('name')
    else:
        if request.user.organization_id:
            orgs = Organization.objects.filter(pk=request.user.organization_id).annotate(branch_count=Count('branches'))
        else:
            orgs = Organization.objects.none()
    return render(request, 'organizations/organization_list.html', {'organizations': orgs})


@role_required(User.Role.SUPER_ADMIN)
def organization_create(request):
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        code = request.POST.get('code', '').strip().upper()
        phone = request.POST.get('phone', '').strip()
        alternate_phone = request.POST.get('alternate_phone', '').strip()
        email = request.POST.get('email', '').strip()
        gst_number = request.POST.get('gst_number', '').strip().upper()
        pan_number = request.POST.get('pan_number', '').strip().upper()
        address = request.POST.get('address', '').strip()
        city = request.POST.get('city', '').strip()
        state = request.POST.get('state', '').strip()
        pincode = request.POST.get('pincode', '').strip()
        website = request.POST.get('website', '').strip()
        default_gst_rate = parse_decimal(request.POST.get('default_gst_rate'), '5.00')
        invoice_terms = request.POST.get('invoice_terms', '').strip()
        logo = request.FILES.get('logo')

        if not name or not code or not phone or not address:
            messages.error(request, 'Company name, code, phone, and address are required.')
        elif Organization.objects.filter(code=code).exists():
            messages.error(request, f'Organization code "{code}" already exists.')
        elif default_gst_rate is None or default_gst_rate < 0:
            messages.error(request, 'Enter a valid GST rate.')
        else:
            valid, err = validate_uploaded_file(logo, allowed_extensions=ALLOWED_IMAGE_EXTENSIONS)
            if not valid:
                messages.error(request, err)
            else:
                org = Organization.objects.create(
                    name=name,
                    code=code,
                    phone=phone,
                    alternate_phone=alternate_phone,
                    email=email,
                    gst_number=gst_number,
                    pan_number=pan_number,
                    address=address,
                    city=city,
                    state=state,
                    pincode=pincode,
                    website=website,
                    default_gst_rate=default_gst_rate,
                    invoice_terms=invoice_terms or Organization._meta.get_field('invoice_terms').default,
                    logo=logo,
                )
                Branch.objects.create(
                    organization=org,
                    name=f'{org.name} - Head Office',
                    code='HO',
                    phone=phone,
                    email=email,
                    address=address,
                    city=city,
                    state=state,
                    pincode=pincode,
                    is_head_office=True,
                )
                log_activity(request, ActivityLog.Action.CREATE, 'organizations', f'Registered company {org.name}', obj=org, organization=org)
                messages.success(request, f'Organization "{org.name}" registered with default Head Office branch.')
                return redirect('organizations:list')

    return render(request, 'organizations/organization_form.html', {'mode': 'create'})


@role_required(User.Role.SUPER_ADMIN, User.Role.ADMIN)
def organization_edit(request, pk):
    org = get_object_or_404(Organization, pk=pk)
    if not request.user.is_super_admin and request.user.organization_id != org.pk:
        raise PermissionDenied('You can only edit your own organization.')

    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        phone = request.POST.get('phone', '').strip()
        alternate_phone = request.POST.get('alternate_phone', '').strip()
        email = request.POST.get('email', '').strip()
        gst_number = request.POST.get('gst_number', '').strip().upper()
        pan_number = request.POST.get('pan_number', '').strip().upper()
        address = request.POST.get('address', '').strip()
        city = request.POST.get('city', '').strip()
        state = request.POST.get('state', '').strip()
        pincode = request.POST.get('pincode', '').strip()
        website = request.POST.get('website', '').strip()
        default_gst_rate = parse_decimal(request.POST.get('default_gst_rate'), '5.00')
        invoice_terms = request.POST.get('invoice_terms', '').strip()
        is_active = request.POST.get('is_active') == 'on' if request.user.is_super_admin else org.is_active
        logo = request.FILES.get('logo')

        if not name or not phone or not address:
            messages.error(request, 'Name, phone, and address are required.')
        elif default_gst_rate is None or default_gst_rate < 0:
            messages.error(request, 'Invalid default GST rate.')
        else:
            valid, err = validate_uploaded_file(logo, allowed_extensions=ALLOWED_IMAGE_EXTENSIONS)
            if not valid:
                messages.error(request, err)
            else:
                org.name = name
                org.phone = phone
                org.alternate_phone = alternate_phone
                org.email = email
                org.gst_number = gst_number
                org.pan_number = pan_number
                org.address = address
                org.city = city
                org.state = state
                org.pincode = pincode
                org.website = website
                org.default_gst_rate = default_gst_rate
                org.invoice_terms = invoice_terms
                org.is_active = is_active
                if logo:
                    org.logo = logo
                org.save()
                log_activity(request, ActivityLog.Action.UPDATE, 'organizations', f'Updated organization {org.name}', obj=org, organization=org)
                messages.success(request, f'Organization "{org.name}" updated.')
                return redirect('organizations:list')

    return render(request, 'organizations/organization_form.html', {'mode': 'edit', 'org': org})


@role_required(User.Role.SUPER_ADMIN)
def switch_organization(request):
    if request.method == 'POST':
        org_id = request.POST.get('organization_id', '').strip()
        if org_id == 'all' or not org_id:
            request.session.pop('active_org_id', None)
            messages.info(request, 'Switched view to All Organizations.')
        else:
            org = get_object_or_404(Organization, pk=org_id, is_active=True)
            request.session['active_org_id'] = org.pk
            messages.info(request, f'Active organization set to {org.name}.')
    next_url = request.POST.get('next') or request.META.get('HTTP_REFERER') or '/'
    if not url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        next_url = '/'
    return redirect(next_url)


@role_required(User.Role.SUPER_ADMIN, User.Role.ADMIN)
def branch_list(request):
    branches = scope_queryset_to_org(Branch.objects.select_related('organization'), request)
    return render(request, 'organizations/branch_list.html', {'branches': branches})


@role_required(User.Role.SUPER_ADMIN, User.Role.ADMIN)
def branch_create(request):
    organizations = Organization.objects.filter(is_active=True).order_by('name')
    if not request.user.is_super_admin:
        organizations = organizations.filter(pk=request.user.organization_id)

    if request.method == 'POST':
        org_id = request.POST.get('organization', '').strip()
        if request.user.is_super_admin:
            org = safe_get_by_pk(Organization.objects.filter(is_active=True), org_id) or get_active_organization(request)
        else:
            org = request.user.organization

        name = request.POST.get('name', '').strip()
        code = request.POST.get('code', '').strip().upper()
        phone = request.POST.get('phone', '').strip()
        email = request.POST.get('email', '').strip()
        manager_name = request.POST.get('manager_name', '').strip()
        address = request.POST.get('address', '').strip()
        city = request.POST.get('city', '').strip()
        state = request.POST.get('state', '').strip()
        pincode = request.POST.get('pincode', '').strip()
        is_head_office = request.POST.get('is_head_office') == 'on'

        if not org or not name or not code or not address:
            messages.error(request, 'Organization, branch name, code, and address are required.')
        elif Branch.objects.filter(organization=org, code=code).exists():
            messages.error(request, f'Branch code "{code}" already exists in {org.name}.')
        else:
            branch = Branch.objects.create(
                organization=org,
                name=name,
                code=code,
                phone=phone,
                email=email,
                manager_name=manager_name,
                address=address,
                city=city,
                state=state,
                pincode=pincode,
                is_head_office=is_head_office,
            )
            log_activity(request, ActivityLog.Action.CREATE, 'organizations', f'Created branch {branch.name}', obj=branch, organization=org)
            messages.success(request, f'Branch "{branch.name}" created.')
            return redirect('organizations:branch_list')

    return render(request, 'organizations/branch_form.html', {
        'mode': 'create',
        'organizations': organizations,
    })


@role_required(User.Role.SUPER_ADMIN, User.Role.ADMIN)
def branch_edit(request, pk):
    branch = get_object_or_404(
        scope_queryset_to_org(Branch.objects.select_related('organization'), request),
        pk=pk,
    )
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        code = request.POST.get('code', '').strip().upper()
        phone = request.POST.get('phone', '').strip()
        email = request.POST.get('email', '').strip()
        manager_name = request.POST.get('manager_name', '').strip()
        address = request.POST.get('address', '').strip()
        city = request.POST.get('city', '').strip()
        state = request.POST.get('state', '').strip()
        pincode = request.POST.get('pincode', '').strip()
        is_head_office = request.POST.get('is_head_office') == 'on'
        is_active = request.POST.get('is_active') == 'on'

        if not name or not code or not address:
            messages.error(request, 'Branch name, code, and address are required.')
        elif Branch.objects.filter(organization=branch.organization, code=code).exclude(pk=branch.pk).exists():
            messages.error(request, f'Branch code "{code}" already exists in {branch.organization.name}.')
        else:
            branch.name = name
            branch.code = code
            branch.phone = phone
            branch.email = email
            branch.manager_name = manager_name
            branch.address = address
            branch.city = city
            branch.state = state
            branch.pincode = pincode
            branch.is_head_office = is_head_office
            branch.is_active = is_active
            branch.save()
            log_activity(request, ActivityLog.Action.UPDATE, 'organizations', f'Updated branch {branch.name}', obj=branch)
            messages.success(request, f'Branch "{branch.name}" updated.')
            return redirect('organizations:branch_list')

    return render(request, 'organizations/branch_form.html', {
        'mode': 'edit',
        'branch': branch,
    })


@role_required(User.Role.SUPER_ADMIN, User.Role.ADMIN)
def branch_delete(request, pk):
    if request.method != 'POST':
        return redirect('organizations:branch_list')
    branch = get_object_or_404(
        scope_queryset_to_org(Branch.objects.all(), request),
        pk=pk,
    )
    name = branch.name
    org = branch.organization
    branch.delete()
    log_activity(request, ActivityLog.Action.DELETE, 'organizations', f'Deleted branch {name}', organization=org)
    messages.success(request, f'Branch "{name}" deleted.')
    return redirect('organizations:branch_list')
