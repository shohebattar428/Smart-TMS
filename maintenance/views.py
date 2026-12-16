from datetime import date, timedelta
from decimal import Decimal
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q, Sum
from django.shortcuts import redirect, render
from django.utils import timezone

from accounts.models import ActivityLog, User
from accounts.permissions import (
    OPERATIONS_ROLES,
    STAFF_ROLES,
    get_active_organization,
    get_org_object_or_404,
    role_required,
    scope_queryset_to_org,
)
from accounts.utils import (
    ALLOWED_DOCUMENT_EXTENSIONS,
    log_activity,
    parse_date_safe,
    parse_decimal,
    parse_int,
    safe_get_by_pk,
    validate_uploaded_file,
)
from expenses.models import sync_maintenance_expense
from maintenance.models import MaintenanceRecord, MaintenanceRuleConfig
from maintenance.predictor import (
    ensure_org_rules,
    evaluate_and_notify_vehicle,
    evaluate_vehicle_predictions,
    get_repeated_issue_vehicles,
    run_maintenance_prediction_alerts,
)
from trips.models import Trip
from vehicles.models import Vehicle


def _sync_vehicle_maintenance_status(vehicle):
    """Automatically toggle vehicle status between Maintenance and Available based on active records."""
    has_active_maint = MaintenanceRecord.objects.filter(
        vehicle=vehicle,
        status=MaintenanceRecord.Status.IN_PROGRESS,
    ).exists()
    if has_active_maint:
        if vehicle.status not in (Vehicle.Status.ON_TRIP, Vehicle.Status.INACTIVE):
            vehicle.status = Vehicle.Status.MAINTENANCE
            vehicle.save(update_fields=['status', 'updated_at'])
    else:
        if vehicle.status == Vehicle.Status.MAINTENANCE:
            has_active_trip = Trip.objects.filter(vehicle=vehicle, status__in=Trip.ACTIVE_STATUSES).exists()
            vehicle.status = Vehicle.Status.ON_TRIP if has_active_trip else Vehicle.Status.AVAILABLE
            vehicle.save(update_fields=['status', 'updated_at'])


@role_required(*STAFF_ROLES)
def maintenance_list(request):
    qs = scope_queryset_to_org(
        MaintenanceRecord.objects.select_related('vehicle', 'organization'),
        request,
    )
    q = request.GET.get('q', '').strip()
    vehicle_id = request.GET.get('vehicle', '').strip()
    mtype = request.GET.get('maintenance_type', '').strip()
    status = request.GET.get('status', '').strip()
    upcoming = request.GET.get('upcoming', '').strip()

    if q:
        qs = qs.filter(
            Q(vehicle__registration_number__icontains=q)
            | Q(garage_name__icontains=q)
            | Q(spare_parts_details__icontains=q)
            | Q(description__icontains=q)
        )
    if vehicle_id:
        veh_pk = parse_int(vehicle_id)
        qs = qs.filter(vehicle_id=veh_pk) if veh_pk is not None else qs.none()
    if mtype:
        qs = qs.filter(maintenance_type=mtype)
    if status:
        qs = qs.filter(status=status)
    if upcoming == '1':
        cutoff = timezone.localdate() + timedelta(days=30)
        qs = qs.filter(next_service_date__isnull=False, next_service_date__lte=cutoff)

    total_cost = qs.aggregate(total=Sum('service_cost'))['total'] or Decimal('0.00')
    paginator = Paginator(qs, 15)
    page_obj = paginator.get_page(request.GET.get('page'))
    vehicles = scope_queryset_to_org(Vehicle.objects.all(), request)

    return render(request, 'maintenance/maintenance_list.html', {
        'page_obj': page_obj,
        'vehicles': vehicles,
        'type_choices': MaintenanceRecord.MaintenanceType.choices,
        'status_choices': MaintenanceRecord.Status.choices,
        'total_cost': total_cost,
        'q': q,
        'vehicle_id': vehicle_id,
        'mtype': mtype,
        'status': status,
        'upcoming': upcoming,
    })


@role_required(*OPERATIONS_ROLES, User.Role.ACCOUNTANT)
def maintenance_create(request):
    vehicles = scope_queryset_to_org(Vehicle.objects.all(), request)

    if request.method == 'POST':
        vehicle = safe_get_by_pk(vehicles, request.POST.get('vehicle'))
        maintenance_type = request.POST.get('maintenance_type', MaintenanceRecord.MaintenanceType.SERVICING).strip()
        if maintenance_type not in MaintenanceRecord.MaintenanceType.values:
            maintenance_type = MaintenanceRecord.MaintenanceType.SERVICING
        service_date_raw = request.POST.get('service_date', '').strip()
        service_date = parse_date_safe(service_date_raw) if service_date_raw else timezone.localdate()
        odo_str = request.POST.get('odometer_reading', '').strip()
        odometer = parse_int(odo_str) if odo_str else None
        garage_name = request.POST.get('garage_name', '').strip()
        garage_contact = request.POST.get('garage_contact', '').strip()
        oil_change_details = request.POST.get('oil_change_details', '').strip()
        tyre_details = request.POST.get('tyre_details', '').strip()
        spare_parts_details = request.POST.get('spare_parts_details', '').strip()
        description = request.POST.get('description', '').strip()
        service_cost = parse_decimal(request.POST.get('service_cost'), '0.00')
        next_date_raw = request.POST.get('next_service_date', '').strip()
        next_service_date = parse_date_safe(next_date_raw) if next_date_raw else None
        next_km_str = request.POST.get('next_service_km', '').strip()
        next_service_km = parse_int(next_km_str) if next_km_str else None
        status = request.POST.get('status', MaintenanceRecord.Status.COMPLETED).strip()
        if status not in MaintenanceRecord.Status.values:
            status = MaintenanceRecord.Status.COMPLETED
        receipt = request.FILES.get('receipt')

        ok_file, err_file = validate_uploaded_file(receipt, ALLOWED_DOCUMENT_EXTENSIONS)
        if not vehicle or not garage_name:
            messages.error(request, 'Vehicle and garage name are required.')
        elif service_date is None or (next_date_raw and next_service_date is None):
            messages.error(request, 'Enter valid YYYY-MM-DD maintenance dates.')
        elif (odo_str and (odometer is None or odometer < 0)) or (next_km_str and (next_service_km is None or next_service_km < 0)):
            messages.error(request, 'Odometer and next service KM must be non-negative whole numbers.')
        elif service_cost is None or service_cost < 0:
            messages.error(request, 'Enter a valid non-negative service cost.')
        elif not ok_file:
            messages.error(request, err_file)
        else:
            with transaction.atomic():
                rec = MaintenanceRecord.objects.create(
                    organization=vehicle.organization,
                    branch=vehicle.branch,
                    vehicle=vehicle,
                    maintenance_type=maintenance_type,
                    service_date=service_date,
                    odometer_reading=odometer,
                    garage_name=garage_name,
                    garage_contact=garage_contact,
                    oil_change_details=oil_change_details,
                    tyre_details=tyre_details,
                    spare_parts_details=spare_parts_details,
                    description=description,
                    service_cost=service_cost,
                    next_service_date=next_service_date,
                    next_service_km=next_service_km,
                    status=status,
                    receipt=receipt,
                    created_by=request.user,
                )
                sync_maintenance_expense(rec, user=request.user)
                if odometer and odometer > vehicle.current_odometer:
                    vehicle.current_odometer = odometer
                    vehicle.save(update_fields=['current_odometer', 'updated_at'])
                _sync_vehicle_maintenance_status(vehicle)
                evaluate_and_notify_vehicle(vehicle)
                log_activity(request, ActivityLog.Action.CREATE, 'maintenance', f'Recorded maintenance for {vehicle.registration_number}', obj=rec)
            messages.success(request, f'Maintenance record saved for {vehicle.registration_number}.')
            return redirect('maintenance:list')

    return render(request, 'maintenance/maintenance_form.html', {
        'mode': 'create',
        'vehicles': vehicles,
        'type_choices': MaintenanceRecord.MaintenanceType.choices,
        'status_choices': MaintenanceRecord.Status.choices,
        'today': timezone.localdate().isoformat(),
    })


@role_required(*OPERATIONS_ROLES, User.Role.ACCOUNTANT)
def maintenance_edit(request, pk):
    rec = get_org_object_or_404(MaintenanceRecord, request, pk=pk)
    vehicles = scope_queryset_to_org(Vehicle.objects.filter(organization=rec.organization), request)

    if request.method == 'POST':
        old_vehicle = rec.vehicle
        vehicle = safe_get_by_pk(vehicles, request.POST.get('vehicle'))
        garage_name = request.POST.get('garage_name', '').strip()
        service_cost = parse_decimal(request.POST.get('service_cost'), '0.00')
        service_date_raw = request.POST.get('service_date', '').strip()
        parsed_service_date = parse_date_safe(service_date_raw) if service_date_raw else rec.service_date
        next_date_raw = request.POST.get('next_service_date', '').strip()
        parsed_next_date = parse_date_safe(next_date_raw) if next_date_raw else None
        odo_str = request.POST.get('odometer_reading', '').strip()
        parsed_odo = parse_int(odo_str) if odo_str else None
        next_km_str = request.POST.get('next_service_km', '').strip()
        parsed_next_km = parse_int(next_km_str) if next_km_str else None
        receipt = request.FILES.get('receipt')
        ok_file, err_file = validate_uploaded_file(receipt, ALLOWED_DOCUMENT_EXTENSIONS)

        if not vehicle or not garage_name:
            messages.error(request, 'Vehicle and garage name are required.')
        elif parsed_service_date is None or (next_date_raw and parsed_next_date is None):
            messages.error(request, 'Enter valid YYYY-MM-DD maintenance dates.')
        elif (odo_str and (parsed_odo is None or parsed_odo < 0)) or (next_km_str and (parsed_next_km is None or parsed_next_km < 0)):
            messages.error(request, 'Odometer and next service KM must be non-negative whole numbers.')
        elif service_cost is None or service_cost < 0:
            messages.error(request, 'Invalid service cost.')
        elif not ok_file:
            messages.error(request, err_file)
        else:
            mtype_val = request.POST.get('maintenance_type', rec.maintenance_type).strip()
            if mtype_val not in MaintenanceRecord.MaintenanceType.values:
                mtype_val = rec.maintenance_type
            status_val = request.POST.get('status', rec.status).strip()
            if status_val not in MaintenanceRecord.Status.values:
                status_val = rec.status
            with transaction.atomic():
                rec.vehicle = vehicle
                rec.branch = vehicle.branch
                rec.maintenance_type = mtype_val
                rec.service_date = parsed_service_date
                rec.odometer_reading = parsed_odo
                rec.garage_name = garage_name
                rec.garage_contact = request.POST.get('garage_contact', '').strip()
                rec.oil_change_details = request.POST.get('oil_change_details', '').strip()
                rec.tyre_details = request.POST.get('tyre_details', '').strip()
                rec.spare_parts_details = request.POST.get('spare_parts_details', '').strip()
                rec.description = request.POST.get('description', '').strip()
                rec.service_cost = service_cost
                rec.next_service_date = parsed_next_date
                rec.next_service_km = parsed_next_km
                rec.status = status_val
                if receipt:
                    rec.receipt = receipt
                rec.save()
                sync_maintenance_expense(rec, user=request.user)
                if parsed_odo and parsed_odo > vehicle.current_odometer:
                    vehicle.current_odometer = parsed_odo
                    vehicle.save(update_fields=['current_odometer', 'updated_at'])
                if old_vehicle.pk != vehicle.pk:
                    _sync_vehicle_maintenance_status(old_vehicle)
                _sync_vehicle_maintenance_status(vehicle)
                evaluate_and_notify_vehicle(vehicle)
                log_activity(request, ActivityLog.Action.UPDATE, 'maintenance', f'Updated maintenance #{rec.pk}', obj=rec)
            messages.success(request, 'Maintenance record updated.')
            return redirect('maintenance:list')

    return render(request, 'maintenance/maintenance_form.html', {
        'mode': 'edit',
        'record': rec,
        'vehicles': vehicles,
        'type_choices': MaintenanceRecord.MaintenanceType.choices,
        'status_choices': MaintenanceRecord.Status.choices,
        'today': timezone.localdate().isoformat(),
    })


@role_required(*OPERATIONS_ROLES, User.Role.ACCOUNTANT)
def maintenance_delete(request, pk):
    if request.method != 'POST':
        return redirect('maintenance:list')
    rec = get_org_object_or_404(MaintenanceRecord, request, pk=pk)
    vehicle = rec.vehicle
    org = rec.organization
    desc = str(rec)
    with transaction.atomic():
        rec.delete()
        _sync_vehicle_maintenance_status(vehicle)
        log_activity(request, ActivityLog.Action.DELETE, 'maintenance', f'Deleted maintenance: {desc}', organization=org)
    messages.success(request, 'Maintenance record removed.')
    return redirect('maintenance:list')


@role_required(*OPERATIONS_ROLES, User.Role.ACCOUNTANT)
def maintenance_predictions_dashboard(request):
    """Rule-based Vehicle Maintenance Prediction Dashboard with configurable thresholds."""
    vehicles_qs = scope_queryset_to_org(
        Vehicle.objects.exclude(status=Vehicle.Status.INACTIVE).select_related('organization'),
        request,
    )
    level_filter = request.GET.get('level', '').strip()
    vehicle_filter = request.GET.get('vehicle', '').strip()

    if vehicle_filter:
        eval_vehicles = vehicles_qs.filter(pk=parse_int(vehicle_filter) or 0)
    else:
        eval_vehicles = vehicles_qs

    all_alerts = []
    rules_cache = {}
    for v in eval_vehicles:
        if v.organization_id not in rules_cache:
            rules_cache[v.organization_id] = ensure_org_rules(v.organization)
        all_alerts.extend(evaluate_vehicle_predictions(v, rules=rules_cache[v.organization_id]))

    overdue_alerts = [a for a in all_alerts if a['level'] == 'overdue']
    due_today_alerts = [a for a in all_alerts if a['level'] == 'due_today']
    due_soon_alerts = [a for a in all_alerts if a['level'] == 'due_soon']
    upcoming_alerts = [a for a in all_alerts if a['level'] == 'upcoming']

    if level_filter:
        display_alerts = [a for a in all_alerts if a['level'] == level_filter]
    else:
        display_alerts = all_alerts

    repeated_issues = get_repeated_issue_vehicles(vehicles_qs, days=90, min_count=3)
    cost_by_vehicle = (
        vehicles_qs
        .annotate(total_maint_cost=Sum('maintenance_records__service_cost'))
        .filter(total_maint_cost__gt=0)
        .order_by('-total_maint_cost')[:10]
    )
    recent_history = scope_queryset_to_org(
        MaintenanceRecord.objects.select_related('vehicle').order_by('-service_date', '-created_at'),
        request,
    )[:12]

    active_org = get_active_organization(request)
    if not active_org and vehicles_qs.exists():
        active_org = vehicles_qs.first().organization
    org_rules = ensure_org_rules(active_org) if active_org else []

    return render(request, 'maintenance/predictions_dashboard.html', {
        'display_alerts': display_alerts,
        'overdue_count': len(overdue_alerts),
        'due_today_count': len(due_today_alerts),
        'due_soon_count': len(due_soon_alerts),
        'upcoming_count': len(upcoming_alerts),
        'immediate_alerts': overdue_alerts + due_today_alerts,
        'repeated_issues': repeated_issues,
        'cost_by_vehicle': cost_by_vehicle,
        'recent_history': recent_history,
        'vehicles': vehicles_qs,
        'org_rules': org_rules,
        'active_org': active_org,
        'level_filter': level_filter,
        'vehicle_filter': vehicle_filter,
    })


@role_required(*OPERATIONS_ROLES)
def run_prediction_check_view(request):
    if request.method != 'POST':
        return redirect('maintenance:predictions')
    org = get_active_organization(request)
    created = run_maintenance_prediction_alerts(organization=org)
    log_activity(request, ActivityLog.Action.CREATE, 'maintenance', f'Ran maintenance prediction check ({created} alert(s))')
    messages.success(request, f'Maintenance prediction check completed. {created} new notification(s) generated.')
    return redirect('maintenance:predictions')


@role_required(*OPERATIONS_ROLES)
def save_maintenance_rules(request):
    if request.method != 'POST':
        return redirect('maintenance:predictions')
    org = get_active_organization(request)
    if not org and request.user.is_super_admin:
        from organizations.models import Organization
        org = safe_get_by_pk(Organization.objects.filter(is_active=True), request.POST.get('organization_id'))
    if not org:
        messages.error(request, 'Select an organization to configure maintenance thresholds.')
        return redirect('maintenance:predictions')

    rules = ensure_org_rules(org)
    for rule in rules:
        ikm = parse_int(request.POST.get(f'interval_km_{rule.pk}'), rule.interval_km)
        idays = parse_int(request.POST.get(f'interval_days_{rule.pk}'), rule.interval_days)
        dskm = parse_int(request.POST.get(f'due_soon_km_{rule.pk}'), rule.due_soon_km)
        dsdays = parse_int(request.POST.get(f'due_soon_days_{rule.pk}'), rule.due_soon_days)
        updays = parse_int(request.POST.get(f'upcoming_days_{rule.pk}'), rule.upcoming_days)
        rule.interval_km = max(ikm or 0, 0)
        rule.interval_days = max(idays or 0, 0)
        rule.due_soon_km = max(dskm or 0, 0)
        rule.due_soon_days = max(dsdays or 0, 0)
        rule.upcoming_days = max(updays or 0, 0)
        rule.is_active = request.POST.get(f'active_{rule.pk}') == 'on'
        rule.save()

    log_activity(request, ActivityLog.Action.UPDATE, 'maintenance', f'Updated maintenance rule thresholds for {org.code}', organization=org)
    messages.success(request, f'Maintenance prediction thresholds updated for {org.name}.')
    return redirect('maintenance:predictions')
