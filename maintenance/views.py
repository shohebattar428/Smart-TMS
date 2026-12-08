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
    get_org_object_or_404,
    role_required,
    scope_queryset_to_org,
)
from accounts.utils import (
    ALLOWED_DOCUMENT_EXTENSIONS,
    log_activity,
    parse_decimal,
    parse_int,
    validate_uploaded_file,
)
from expenses.models import sync_maintenance_expense
from maintenance.models import MaintenanceRecord
from trips.models import Trip
from vehicles.models import Vehicle


def _sync_vehicle_maintenance_status(vehicle):
    """Automatically toggle vehicle status between Maintenance and Available based on active records."""
    has_active_maint = MaintenanceRecord.objects.filter(
        vehicle=vehicle,
        status=MaintenanceRecord.Status.IN_PROGRESS,
    ).exists()
    if has_active_maint:
        if vehicle.status != Vehicle.Status.ON_TRIP:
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
        qs = qs.filter(vehicle_id=vehicle_id)
    if mtype:
        qs = qs.filter(maintenance_type=mtype)
    if status:
        qs = qs.filter(status=status)
    if upcoming == '1':
        cutoff = date.today() + timedelta(days=30)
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
        vehicle = vehicles.filter(pk=request.POST.get('vehicle')).first()
        maintenance_type = request.POST.get('maintenance_type', MaintenanceRecord.MaintenanceType.SERVICING)
        service_date = request.POST.get('service_date', '').strip() or timezone.localdate().isoformat()
        odo_str = request.POST.get('odometer_reading', '').strip()
        odometer = parse_int(odo_str) if odo_str else None
        garage_name = request.POST.get('garage_name', '').strip()
        garage_contact = request.POST.get('garage_contact', '').strip()
        oil_change_details = request.POST.get('oil_change_details', '').strip()
        tyre_details = request.POST.get('tyre_details', '').strip()
        spare_parts_details = request.POST.get('spare_parts_details', '').strip()
        description = request.POST.get('description', '').strip()
        service_cost = parse_decimal(request.POST.get('service_cost'), '0.00')
        next_service_date = request.POST.get('next_service_date', '').strip() or None
        next_km_str = request.POST.get('next_service_km', '').strip()
        next_service_km = parse_int(next_km_str) if next_km_str else None
        status = request.POST.get('status', MaintenanceRecord.Status.COMPLETED)
        receipt = request.FILES.get('receipt')

        ok_file, err_file = validate_uploaded_file(receipt, ALLOWED_DOCUMENT_EXTENSIONS)
        if not vehicle or not garage_name:
            messages.error(request, 'Vehicle and garage name are required.')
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
                _sync_vehicle_maintenance_status(vehicle)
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
        vehicle = vehicles.filter(pk=request.POST.get('vehicle')).first()
        garage_name = request.POST.get('garage_name', '').strip()
        service_cost = parse_decimal(request.POST.get('service_cost'), '0.00')
        receipt = request.FILES.get('receipt')
        ok_file, err_file = validate_uploaded_file(receipt, ALLOWED_DOCUMENT_EXTENSIONS)

        if not vehicle or not garage_name:
            messages.error(request, 'Vehicle and garage name are required.')
        elif service_cost is None or service_cost < 0:
            messages.error(request, 'Invalid service cost.')
        elif not ok_file:
            messages.error(request, err_file)
        else:
            with transaction.atomic():
                rec.vehicle = vehicle
                rec.maintenance_type = request.POST.get('maintenance_type', rec.maintenance_type)
                rec.service_date = request.POST.get('service_date') or rec.service_date
                odo_str = request.POST.get('odometer_reading', '').strip()
                rec.odometer_reading = parse_int(odo_str) if odo_str else None
                rec.garage_name = garage_name
                rec.garage_contact = request.POST.get('garage_contact', '').strip()
                rec.oil_change_details = request.POST.get('oil_change_details', '').strip()
                rec.tyre_details = request.POST.get('tyre_details', '').strip()
                rec.spare_parts_details = request.POST.get('spare_parts_details', '').strip()
                rec.description = request.POST.get('description', '').strip()
                rec.service_cost = service_cost
                rec.next_service_date = request.POST.get('next_service_date', '').strip() or None
                next_km_str = request.POST.get('next_service_km', '').strip()
                rec.next_service_km = parse_int(next_km_str) if next_km_str else None
                rec.status = request.POST.get('status', rec.status)
                if receipt:
                    rec.receipt = receipt
                rec.save()
                sync_maintenance_expense(rec, user=request.user)
                _sync_vehicle_maintenance_status(vehicle)
                log_activity(request, ActivityLog.Action.UPDATE, 'maintenance', f'Updated maintenance #{rec.pk}', obj=rec)
            messages.success(request, 'Maintenance record updated.')
            return redirect('maintenance:list')

    return render(request, 'maintenance/maintenance_form.html', {
        'mode': 'edit',
        'record': rec,
        'vehicles': vehicles,
        'type_choices': MaintenanceRecord.MaintenanceType.choices,
        'status_choices': MaintenanceRecord.Status.choices,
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
