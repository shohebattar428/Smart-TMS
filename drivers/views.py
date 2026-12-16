from datetime import date, timedelta
from decimal import Decimal
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.shortcuts import redirect, render
from django.utils import timezone

from accounts.models import ActivityLog, User
from accounts.permissions import (
    FINANCE_ROLES,
    OPERATIONS_ROLES,
    get_org_object_or_404,
    get_target_organization_for_create,
    role_required,
    scope_queryset_to_org,
)
from accounts.utils import (
    ALLOWED_DOCUMENT_EXTENSIONS,
    ALLOWED_IMAGE_EXTENSIONS,
    log_activity,
    parse_date_safe,
    parse_decimal,
    parse_int,
    safe_get_by_pk,
    validate_uploaded_file,
)
from drivers.models import Driver, DriverAttendance, DriverSalaryRecord
from organizations.models import Branch, Organization
from trips.models import Trip


@role_required(*OPERATIONS_ROLES, User.Role.ACCOUNTANT)
def driver_list(request):
    qs = scope_queryset_to_org(
        Driver.objects.select_related('organization', 'branch', 'user'),
        request,
    )
    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip()
    salary_type = request.GET.get('salary_type', '').strip()
    expiry = request.GET.get('expiry', '').strip()

    if q:
        qs = qs.filter(
            Q(full_name__icontains=q)
            | Q(phone__icontains=q)
            | Q(licence_number__icontains=q)
            | Q(aadhaar_number__icontains=q)
        )
    if status:
        qs = qs.filter(status=status)
    if salary_type:
        qs = qs.filter(salary_type=salary_type)
    if expiry == 'expiring':
        cutoff = date.today() + timedelta(days=30)
        qs = qs.filter(licence_expiry__isnull=False, licence_expiry__lte=cutoff)

    paginator = Paginator(qs, 15)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'drivers/driver_list.html', {
        'page_obj': page_obj,
        'status_choices': Driver.Status.choices,
        'salary_type_choices': Driver.SalaryType.choices,
        'q': q,
        'status': status,
        'salary_type': salary_type,
        'expiry': expiry,
    })


@role_required(*OPERATIONS_ROLES)
def driver_create(request):
    organizations = Organization.objects.filter(is_active=True).order_by('name')
    if not request.user.is_super_admin:
        organizations = organizations.filter(pk=request.user.organization_id)
    branches = scope_queryset_to_org(Branch.objects.filter(is_active=True), request)

    if request.method == 'POST':
        org = get_target_organization_for_create(request)
        if request.user.is_super_admin and request.POST.get('organization'):
            org = Organization.objects.filter(pk=request.POST.get('organization'), is_active=True).first() or org
        if not org:
            messages.error(request, 'Please create/select an organization first.')
            return redirect('organizations:list')

        full_name = request.POST.get('full_name', '').strip()
        phone = request.POST.get('phone', '').strip()
        email = request.POST.get('email', '').strip()
        address = request.POST.get('address', '').strip()
        dob_raw = request.POST.get('date_of_birth', '').strip()
        dob = parse_date_safe(dob_raw) if dob_raw else None
        aadhaar_number = request.POST.get('aadhaar_number', '').strip()
        licence_number = request.POST.get('licence_number', '').strip().upper()
        lic_exp_raw = request.POST.get('licence_expiry', '').strip()
        licence_expiry = parse_date_safe(lic_exp_raw) if lic_exp_raw else None
        join_raw = request.POST.get('joining_date', '').strip()
        joining_date = parse_date_safe(join_raw) if join_raw else None
        salary_type = request.POST.get('salary_type', Driver.SalaryType.MONTHLY).strip()
        if salary_type not in Driver.SalaryType.values:
            salary_type = Driver.SalaryType.MONTHLY
        base_salary = parse_decimal(request.POST.get('base_salary'), '0.00')
        status = request.POST.get('status', Driver.Status.AVAILABLE).strip()
        if status not in Driver.Status.values or status == Driver.Status.ON_TRIP:
            status = Driver.Status.AVAILABLE
        branch_id = request.POST.get('branch', '').strip()
        branch = safe_get_by_pk(Branch.objects.all(), branch_id, organization=org) if branch_id else None
        notes = request.POST.get('notes', '').strip()

        create_login = request.POST.get('create_login') == 'on'
        portal_username = request.POST.get('portal_username', '').strip()
        portal_password = request.POST.get('portal_password', '').strip()

        profile_image = request.FILES.get('profile_image')
        licence_doc = request.FILES.get('licence_document')
        aadhaar_doc = request.FILES.get('aadhaar_document')

        ok1, err1 = validate_uploaded_file(profile_image, ALLOWED_IMAGE_EXTENSIONS)
        ok2, err2 = validate_uploaded_file(licence_doc, ALLOWED_DOCUMENT_EXTENSIONS)
        ok3, err3 = validate_uploaded_file(aadhaar_doc, ALLOWED_DOCUMENT_EXTENSIONS)

        if not full_name or not phone or not licence_number:
            messages.error(request, 'Full name, mobile number, and driving licence number are required.')
        elif (dob_raw and dob is None) or (lic_exp_raw and licence_expiry is None) or (join_raw and joining_date is None):
            messages.error(request, 'Enter valid YYYY-MM-DD dates for DOB, licence expiry, and joining date.')
        elif Driver.objects.filter(organization=org, licence_number=licence_number).exists():
            messages.error(request, f'A driver with licence "{licence_number}" already exists in {org.name}.')
        elif base_salary is None or base_salary < 0:
            messages.error(request, 'Enter a valid salary/rate.')
        elif not ok1 or not ok2 or not ok3:
            messages.error(request, err1 or err2 or err3)
        elif create_login and (not portal_username or not portal_password):
            messages.error(request, 'Provide username and password to create driver portal login.')
        elif create_login and User.objects.filter(username__iexact=portal_username).exists():
            messages.error(request, f'Username "{portal_username}" is already taken.')
        else:
            with transaction.atomic():
                linked_user = None
                if create_login:
                    parts = full_name.split(None, 1)
                    linked_user = User.objects.create_user(
                        username=portal_username,
                        email=email,
                        password=portal_password,
                        first_name=parts[0],
                        last_name=parts[1] if len(parts) > 1 else '',
                        phone=phone,
                        role=User.Role.DRIVER,
                        organization=org,
                        branch=branch,
                        is_active=(status != Driver.Status.INACTIVE),
                    )
                driver = Driver.objects.create(
                    organization=org,
                    branch=branch,
                    user=linked_user,
                    full_name=full_name,
                    phone=phone,
                    email=email,
                    address=address,
                    date_of_birth=dob,
                    aadhaar_number=aadhaar_number,
                    licence_number=licence_number,
                    licence_expiry=licence_expiry,
                    joining_date=joining_date,
                    salary_type=salary_type,
                    base_salary=base_salary,
                    status=status,
                    notes=notes,
                    profile_image=profile_image,
                    licence_document=licence_doc,
                    aadhaar_document=aadhaar_doc,
                )
                log_activity(request, ActivityLog.Action.CREATE, 'drivers', f'Added driver {driver.full_name}', obj=driver)
            messages.success(request, f'Driver "{driver.full_name}" added successfully.')
            return redirect('drivers:detail', pk=driver.pk)

    return render(request, 'drivers/driver_form.html', {
        'mode': 'create',
        'organizations': organizations,
        'branches': branches,
        'salary_type_choices': Driver.SalaryType.choices,
        'status_choices': Driver.Status.choices,
    })


@role_required(*OPERATIONS_ROLES, User.Role.ACCOUNTANT)
def driver_detail(request, pk):
    driver = get_org_object_or_404(Driver.objects.select_related('organization', 'branch', 'user'), request, pk=pk)
    trips = driver.trips.select_related('booking', 'vehicle').order_by('-created_at')[:15]
    attendance = driver.attendance_records.order_by('-date')[:20]
    salary_records = driver.salary_records.order_by('-year', '-month')[:12]
    payments = driver.payments.order_by('-payment_date')[:15]

    completed_trips = driver.trips.filter(status=Trip.Status.COMPLETED)
    total_trips = completed_trips.count()
    total_km = completed_trips.aggregate(total=Sum('total_distance'))['total'] or 0
    total_paid = driver.payments.filter(status='completed').aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

    return render(request, 'drivers/driver_detail.html', {
        'driver': driver,
        'trips': trips,
        'attendance': attendance,
        'salary_records': salary_records,
        'payments': payments,
        'total_trips': total_trips,
        'total_km': total_km,
        'total_paid': total_paid,
    })


@role_required(*OPERATIONS_ROLES)
def driver_edit(request, pk):
    driver = get_org_object_or_404(Driver, request, pk=pk)
    branches = scope_queryset_to_org(Branch.objects.filter(is_active=True), request).filter(
        organization=driver.organization
    )

    if request.method == 'POST':
        full_name = request.POST.get('full_name', '').strip()
        phone = request.POST.get('phone', '').strip()
        email = request.POST.get('email', '').strip()
        address = request.POST.get('address', '').strip()
        dob_raw = request.POST.get('date_of_birth', '').strip()
        dob = parse_date_safe(dob_raw) if dob_raw else None
        aadhaar_number = request.POST.get('aadhaar_number', '').strip()
        licence_number = request.POST.get('licence_number', '').strip().upper()
        lic_exp_raw = request.POST.get('licence_expiry', '').strip()
        licence_expiry = parse_date_safe(lic_exp_raw) if lic_exp_raw else None
        join_raw = request.POST.get('joining_date', '').strip()
        joining_date = parse_date_safe(join_raw) if join_raw else None
        salary_type = request.POST.get('salary_type', driver.salary_type).strip()
        if salary_type not in Driver.SalaryType.values:
            salary_type = driver.salary_type
        base_salary = parse_decimal(request.POST.get('base_salary'), '0.00')
        status = request.POST.get('status', driver.status).strip()
        if status not in Driver.Status.values:
            status = driver.status
        branch_id = request.POST.get('branch', '').strip()
        branch = safe_get_by_pk(Branch.objects.all(), branch_id, organization=driver.organization) if branch_id else None
        notes = request.POST.get('notes', '').strip()

        profile_image = request.FILES.get('profile_image')
        licence_doc = request.FILES.get('licence_document')
        aadhaar_doc = request.FILES.get('aadhaar_document')

        ok1, err1 = validate_uploaded_file(profile_image, ALLOWED_IMAGE_EXTENSIONS)
        ok2, err2 = validate_uploaded_file(licence_doc, ALLOWED_DOCUMENT_EXTENSIONS)
        ok3, err3 = validate_uploaded_file(aadhaar_doc, ALLOWED_DOCUMENT_EXTENSIONS)

        has_running_trip = Trip.objects.filter(
            driver=driver,
            status__in=[Trip.Status.IN_TRANSIT, Trip.Status.LOADING, Trip.Status.UNLOADING],
        ).exists()

        if not full_name or not phone or not licence_number:
            messages.error(request, 'Full name, phone, and licence number are required.')
        elif (dob_raw and dob is None) or (lic_exp_raw and licence_expiry is None) or (join_raw and joining_date is None):
            messages.error(request, 'Enter valid YYYY-MM-DD dates for DOB, licence expiry, and joining date.')
        elif has_running_trip and status != Driver.Status.ON_TRIP:
            messages.error(request, 'Cannot manually change status while this driver has an active trip in progress.')
        elif not has_running_trip and status == Driver.Status.ON_TRIP:
            messages.error(request, 'On Trip status is managed automatically by active trips.')
        elif Driver.objects.filter(organization=driver.organization, licence_number=licence_number).exclude(pk=driver.pk).exists():
            messages.error(request, f'Another driver with licence "{licence_number}" already exists.')
        elif base_salary is None or base_salary < 0:
            messages.error(request, 'Invalid salary/rate amount.')
        elif not ok1 or not ok2 or not ok3:
            messages.error(request, err1 or err2 or err3)
        else:
            prev_status = driver.status
            driver.branch = branch
            driver.full_name = full_name
            driver.phone = phone
            driver.email = email
            driver.address = address
            driver.date_of_birth = dob
            driver.aadhaar_number = aadhaar_number
            driver.licence_number = licence_number
            driver.licence_expiry = licence_expiry
            driver.joining_date = joining_date
            driver.salary_type = salary_type
            driver.base_salary = base_salary
            driver.status = status
            driver.notes = notes
            if profile_image:
                driver.profile_image = profile_image
            if licence_doc:
                driver.licence_document = licence_doc
            if aadhaar_doc:
                driver.aadhaar_document = aadhaar_doc
            with transaction.atomic():
                driver.save()
                if driver.user_id and driver.user.effective_role == User.Role.DRIVER:
                    should_be_active = status != Driver.Status.INACTIVE
                    if status == Driver.Status.INACTIVE and driver.user.is_active:
                        driver.user.is_active = False
                        driver.user.save(update_fields=['is_active'])
                    elif prev_status == Driver.Status.INACTIVE and should_be_active and not driver.user.is_active:
                        driver.user.is_active = True
                        driver.user.save(update_fields=['is_active'])
                log_activity(request, ActivityLog.Action.UPDATE, 'drivers', f'Updated driver {driver.full_name}', obj=driver)
            messages.success(request, f'Driver "{driver.full_name}" updated.')
            return redirect('drivers:detail', pk=driver.pk)

    return render(request, 'drivers/driver_form.html', {
        'mode': 'edit',
        'driver': driver,
        'branches': branches,
        'salary_type_choices': Driver.SalaryType.choices,
        'status_choices': Driver.Status.choices,
    })


@role_required(*OPERATIONS_ROLES)
def driver_delete(request, pk):
    if request.method != 'POST':
        return redirect('drivers:list')
    driver = get_org_object_or_404(Driver, request, pk=pk)
    if driver.trips.exists() or driver.bookings.exists() or driver.payments.exists() or driver.salary_records.exists():
        messages.error(
            request,
            f'Driver "{driver.full_name}" has trip or financial records and cannot be deleted. Set status to Inactive instead.',
        )
        return redirect('drivers:detail', pk=driver.pk)
    name = driver.full_name
    org = driver.organization
    driver.delete()
    log_activity(request, ActivityLog.Action.DELETE, 'drivers', f'Deleted driver {name}', organization=org)
    messages.success(request, f'Driver "{name}" deleted.')
    return redirect('drivers:list')


@role_required(*OPERATIONS_ROLES, User.Role.ACCOUNTANT)
def attendance_list(request):
    selected_date_str = request.GET.get('date', '').strip()
    try:
        selected_date = date.fromisoformat(selected_date_str) if selected_date_str else timezone.localdate()
    except ValueError:
        selected_date = timezone.localdate()

    drivers_qs = scope_queryset_to_org(Driver.objects.exclude(status=Driver.Status.INACTIVE), request)

    if request.method == 'POST':
        if request.user.effective_role not in OPERATIONS_ROLES:
            messages.error(request, 'Only operations staff can mark attendance.')
            return redirect('drivers:attendance')
        post_date_str = request.POST.get('attendance_date', '').strip()
        try:
            att_date = date.fromisoformat(post_date_str) if post_date_str else timezone.localdate()
        except ValueError:
            att_date = timezone.localdate()

        saved = 0
        for drv in drivers_qs:
            status_val = request.POST.get(f'status_{drv.pk}')
            note_val = request.POST.get(f'notes_{drv.pk}', '').strip()
            if status_val in dict(DriverAttendance.Status.choices):
                DriverAttendance.objects.update_or_create(
                    driver=drv,
                    date=att_date,
                    defaults={
                        'organization': drv.organization,
                        'status': status_val,
                        'notes': note_val,
                        'marked_by': request.user,
                    },
                )
                saved += 1
        log_activity(request, ActivityLog.Action.UPDATE, 'drivers', f'Marked attendance for {saved} drivers on {att_date}')
        messages.success(request, f'Attendance saved for {saved} driver(s) on {att_date}.')
        return redirect(f"{request.path}?date={att_date.isoformat()}")

    existing = {
        att.driver_id: att
        for att in DriverAttendance.objects.filter(driver__in=drivers_qs, date=selected_date)
    }
    rows = [
        {'driver': d, 'attendance': existing.get(d.pk)}
        for d in drivers_qs
    ]
    return render(request, 'drivers/attendance.html', {
        'rows': rows,
        'selected_date': selected_date,
        'status_choices': DriverAttendance.Status.choices,
    })


@role_required(*FINANCE_ROLES, User.Role.TRANSPORT_MANAGER)
def salary_list(request):
    today = timezone.localdate()
    raw_m = request.POST.get('month') or request.GET.get('month')
    raw_y = request.POST.get('year') or request.GET.get('year')
    month = parse_int(raw_m, today.month) or today.month
    year = parse_int(raw_y, today.year) or today.year
    if not (1 <= month <= 12):
        month = today.month
    if not (2000 <= year <= 2100):
        year = today.year

    if request.method == 'POST':
        action = request.POST.get('action', 'generate')
        if action == 'generate':
            drivers_qs = scope_queryset_to_org(Driver.objects.exclude(status=Driver.Status.INACTIVE), request)
            created_or_updated = 0
            for drv in drivers_qs:
                present_days = DriverAttendance.objects.filter(
                    driver=drv,
                    date__year=year,
                    date__month=month,
                    status__in=[DriverAttendance.Status.PRESENT, DriverAttendance.Status.HALF_DAY],
                ).count()
                trips_done = Trip.objects.filter(
                    driver=drv,
                    status=Trip.Status.COMPLETED,
                    actual_arrival__year=year,
                    actual_arrival__month=month,
                ).count()
                if drv.salary_type == Driver.SalaryType.PER_TRIP:
                    gross = (drv.base_salary * Decimal(trips_done)).quantize(Decimal('0.01'))
                else:
                    gross = drv.base_salary

                rec, _ = DriverSalaryRecord.objects.get_or_create(
                    driver=drv,
                    month=month,
                    year=year,
                    defaults={
                        'organization': drv.organization,
                        'present_days': present_days,
                        'trips_completed': trips_done,
                        'gross_salary': gross,
                    },
                )
                rec.present_days = present_days
                rec.trips_completed = trips_done
                rec.gross_salary = gross
                rec.recalculate_net()
                rec.save()
                created_or_updated += 1
            log_activity(request, ActivityLog.Action.CREATE, 'drivers', f'Generated salary records for {month:02d}/{year}')
            messages.success(request, f'Salary sheet generated/refreshed for {created_or_updated} driver(s).')
            return redirect(f"{request.path}?month={month}&year={year}")

    records = scope_queryset_to_org(
        DriverSalaryRecord.objects.select_related('driver', 'organization').filter(month=month, year=year),
        request,
    )
    return render(request, 'drivers/salary_list.html', {
        'records': records,
        'month': month,
        'year': year,
        'months': range(1, 13),
        'years': range(today.year - 2, today.year + 2),
    })
