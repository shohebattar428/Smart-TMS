from datetime import date, timedelta
from decimal import Decimal
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Q, Sum
from django.shortcuts import redirect, render

from accounts.models import ActivityLog, User
from accounts.permissions import (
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
from maintenance.models import MaintenanceRecord
from organizations.models import Branch, Organization
from trips.models import Trip
from vehicles.models import Vehicle


@role_required(*OPERATIONS_ROLES, User.Role.ACCOUNTANT)
def vehicle_list(request):
    qs = scope_queryset_to_org(
        Vehicle.objects.select_related('organization', 'branch'),
        request,
    )
    q = request.GET.get('q', '').strip()
    v_type = request.GET.get('vehicle_type', '').strip()
    ownership = request.GET.get('ownership_type', '').strip()
    status = request.GET.get('status', '').strip()
    expiry_filter = request.GET.get('expiry', '').strip()

    if q:
        qs = qs.filter(
            Q(registration_number__icontains=q)
            | Q(name__icontains=q)
            | Q(brand__icontains=q)
            | Q(model_name__icontains=q)
            | Q(owner_name__icontains=q)
        )
    if v_type:
        qs = qs.filter(vehicle_type=v_type)
    if ownership:
        qs = qs.filter(ownership_type=ownership)
    if status:
        qs = qs.filter(status=status)
    if expiry_filter == 'expiring':
        cutoff = date.today() + timedelta(days=30)
        qs = qs.filter(
            Q(insurance_expiry__lte=cutoff)
            | Q(puc_expiry__lte=cutoff)
            | Q(fitness_expiry__lte=cutoff)
            | Q(permit_expiry__lte=cutoff)
        )

    paginator = Paginator(qs, 15)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'vehicles/vehicle_list.html', {
        'page_obj': page_obj,
        'type_choices': Vehicle.VehicleType.choices,
        'ownership_choices': Vehicle.OwnershipType.choices,
        'status_choices': Vehicle.Status.choices,
        'q': q,
        'v_type': v_type,
        'ownership': ownership,
        'status': status,
        'expiry_filter': expiry_filter,
    })


def _extract_vehicle_data(request, org, existing_vehicle=None):
    reg_no = request.POST.get('registration_number', '').strip().upper()
    name = request.POST.get('name', '').strip()
    vehicle_type = request.POST.get('vehicle_type', Vehicle.VehicleType.TRUCK).strip()
    if vehicle_type not in Vehicle.VehicleType.values:
        vehicle_type = Vehicle.VehicleType.TRUCK
    brand = request.POST.get('brand', '').strip()
    model_name = request.POST.get('model_name', '').strip()
    mfg_raw = request.POST.get('manufacturing_year', '').strip()
    mfg_year = parse_int(mfg_raw) if mfg_raw else None
    ownership_type = request.POST.get('ownership_type', Vehicle.OwnershipType.OWN).strip()
    if ownership_type not in Vehicle.OwnershipType.values:
        ownership_type = Vehicle.OwnershipType.OWN
    owner_name = request.POST.get('owner_name', '').strip()
    owner_phone = request.POST.get('owner_phone', '').strip()
    owner_address = request.POST.get('owner_address', '').strip()
    owner_rate_per_trip = parse_decimal(request.POST.get('owner_rate_per_trip'), '0.00')
    capacity_tons = parse_decimal(request.POST.get('capacity_tons'), '0.00')
    cargo_volume_raw = request.POST.get('cargo_volume_cbm', '').strip()
    cargo_volume_cbm = parse_decimal(cargo_volume_raw) if cargo_volume_raw else None
    base_ov_raw = request.POST.get('base_rate_override', '').strip()
    base_rate_override = parse_decimal(base_ov_raw) if base_ov_raw else None
    km_ov_raw = request.POST.get('per_km_rate_override', '').strip()
    per_km_rate_override = parse_decimal(km_ov_raw) if km_ov_raw else None
    min_ov_raw = request.POST.get('min_charge_override', '').strip()
    min_charge_override = parse_decimal(min_ov_raw) if min_ov_raw else None
    odo_raw = request.POST.get('current_odometer', '').strip()
    default_odo = existing_vehicle.current_odometer if existing_vehicle else 0
    current_odometer = parse_int(odo_raw) if odo_raw else default_odo
    status = request.POST.get('status', existing_vehicle.status if existing_vehicle else Vehicle.Status.AVAILABLE).strip()
    if status not in Vehicle.Status.values:
        status = existing_vehicle.status if existing_vehicle else Vehicle.Status.AVAILABLE
    branch_id = request.POST.get('branch', '').strip()
    branch = safe_get_by_pk(Branch.objects.all(), branch_id, organization=org) if branch_id and org else None

    date_errors = []
    def _date(key):
        val = request.POST.get(key, '').strip()
        if not val:
            return None
        parsed = parse_date_safe(val)
        if parsed is None:
            date_errors.append(f'Invalid date format for {key.replace("_", " ")}. Use YYYY-MM-DD.')
        return parsed

    validation_error = ''
    if mfg_raw and (mfg_year is None or mfg_year < 0):
        validation_error = 'Manufacturing year must be a valid non-negative integer.'
    elif odo_raw and (current_odometer is None or current_odometer < 0):
        validation_error = 'Odometer reading must be a non-negative integer.'
    elif capacity_tons is None or capacity_tons < 0 or owner_rate_per_trip is None or owner_rate_per_trip < 0:
        validation_error = 'Capacity and owner rate must be non-negative decimals.'
    elif any(v is not None and v < 0 for v in (cargo_volume_cbm, base_rate_override, per_km_rate_override, min_charge_override)):
        validation_error = 'Cargo volume and commercial rate overrides must be non-negative decimals.'

    data = {
        'branch': branch,
        'registration_number': reg_no,
        'name': name,
        'vehicle_type': vehicle_type,
        'brand': brand,
        'model_name': model_name,
        'manufacturing_year': mfg_year,
        'ownership_type': ownership_type,
        'owner_name': owner_name,
        'owner_phone': owner_phone,
        'owner_address': owner_address,
        'owner_rate_per_trip': owner_rate_per_trip if owner_rate_per_trip is not None else Decimal('0.00'),
        'capacity_tons': capacity_tons if capacity_tons is not None else Decimal('0.00'),
        'body_type': request.POST.get('body_type', existing_vehicle.body_type if existing_vehicle else '').strip()[:60],
        'cargo_volume_cbm': cargo_volume_cbm if cargo_volume_raw else (existing_vehicle.cargo_volume_cbm if existing_vehicle and 'cargo_volume_cbm' not in request.POST else cargo_volume_cbm),
        'suitable_goods_categories': request.POST.get('suitable_goods_categories', existing_vehicle.suitable_goods_categories if existing_vehicle else '').strip()[:255],
        'base_rate_override': base_rate_override if base_ov_raw else (existing_vehicle.base_rate_override if existing_vehicle and 'base_rate_override' not in request.POST else base_rate_override),
        'per_km_rate_override': per_km_rate_override if km_ov_raw else (existing_vehicle.per_km_rate_override if existing_vehicle and 'per_km_rate_override' not in request.POST else per_km_rate_override),
        'min_charge_override': min_charge_override if min_ov_raw else (existing_vehicle.min_charge_override if existing_vehicle and 'min_charge_override' not in request.POST else min_charge_override),
        'supports_early_delivery': (request.POST.get('supports_early_delivery') == 'on') if 'body_type' in request.POST or 'supports_early_delivery' in request.POST else (existing_vehicle.supports_early_delivery if existing_vehicle else True),
        'supports_express_delivery': (request.POST.get('supports_express_delivery') == 'on') if 'body_type' in request.POST or 'supports_express_delivery' in request.POST else (existing_vehicle.supports_express_delivery if existing_vehicle else True),
        'current_odometer': current_odometer if current_odometer is not None else default_odo,
        'rc_number': request.POST.get('rc_number', '').strip(),
        'insurance_provider': request.POST.get('insurance_provider', '').strip(),
        'insurance_number': request.POST.get('insurance_number', '').strip(),
        'insurance_expiry': _date('insurance_expiry'),
        'puc_number': request.POST.get('puc_number', '').strip(),
        'puc_expiry': _date('puc_expiry'),
        'fitness_number': request.POST.get('fitness_number', '').strip(),
        'fitness_expiry': _date('fitness_expiry'),
        'permit_number': request.POST.get('permit_number', '').strip(),
        'permit_expiry': _date('permit_expiry'),
        'status': status,
        'notes': request.POST.get('notes', '').strip(),
    }
    if not validation_error and date_errors:
        validation_error = date_errors[0]
    return data, validation_error


def _validate_vehicle_files(request):
    image = request.FILES.get('image')
    ok, err = validate_uploaded_file(image, allowed_extensions=ALLOWED_IMAGE_EXTENSIONS)
    if not ok:
        return False, err
    for field in ('rc_document', 'insurance_document', 'puc_document', 'fitness_document', 'permit_document'):
        f = request.FILES.get(field)
        ok, err = validate_uploaded_file(f, allowed_extensions=ALLOWED_DOCUMENT_EXTENSIONS)
        if not ok:
            return False, err
    return True, ''


@role_required(*OPERATIONS_ROLES)
def vehicle_create(request):
    organizations = Organization.objects.filter(is_active=True).order_by('name')
    if not request.user.is_super_admin:
        organizations = organizations.filter(pk=request.user.organization_id)
    branches = scope_queryset_to_org(Branch.objects.filter(is_active=True), request)

    if request.method == 'POST':
        org = get_target_organization_for_create(request)
        if request.user.is_super_admin and request.POST.get('organization'):
            org = safe_get_by_pk(Organization.objects.filter(is_active=True), request.POST.get('organization')) or org

        if not org:
            messages.error(request, 'Please create/select an organization before adding a vehicle.')
            return redirect('organizations:list')

        data, val_err = _extract_vehicle_data(request, org)
        ok_files, file_err = _validate_vehicle_files(request)
        if not data['registration_number'] or not data['name']:
            messages.error(request, 'Registration number and vehicle name are required.')
        elif val_err:
            messages.error(request, val_err)
        elif data['status'] == Vehicle.Status.ON_TRIP:
            messages.error(request, 'On Trip status is managed automatically by active trips.')
        elif Vehicle.objects.filter(organization=org, registration_number=data['registration_number']).exists():
            messages.error(request, f'Vehicle "{data["registration_number"]}" already exists in {org.name}.')
        elif not ok_files:
            messages.error(request, file_err)
        else:
            vehicle = Vehicle(organization=org, **data)
            for field in ('image', 'rc_document', 'insurance_document', 'puc_document', 'fitness_document', 'permit_document'):
                if field in request.FILES:
                    setattr(vehicle, field, request.FILES[field])
            vehicle.save()
            log_activity(request, ActivityLog.Action.CREATE, 'vehicles', f'Added vehicle {vehicle.registration_number}', obj=vehicle)
            messages.success(request, f'Vehicle "{vehicle.registration_number}" added successfully.')
            return redirect('vehicles:detail', pk=vehicle.pk)

    return render(request, 'vehicles/vehicle_form.html', {
        'mode': 'create',
        'organizations': organizations,
        'branches': branches,
        'type_choices': Vehicle.VehicleType.choices,
        'ownership_choices': Vehicle.OwnershipType.choices,
        'status_choices': Vehicle.Status.choices,
    })


@role_required(*OPERATIONS_ROLES, User.Role.ACCOUNTANT)
def vehicle_detail(request, pk):
    vehicle = get_org_object_or_404(Vehicle.objects.select_related('organization', 'branch'), request, pk=pk)
    trips = vehicle.trips.select_related('booking', 'driver').order_by('-created_at')[:15]
    expenses = vehicle.expenses.select_related('trip').order_by('-expense_date')[:15]
    maintenance_records = vehicle.maintenance_records.order_by('-service_date')[:15]
    fuel_entries = vehicle.fuel_entries.order_by('-fuel_date')[:15]
    owner_payments = vehicle.owner_payments.order_by('-payment_date')[:15]

    total_km = vehicle.trips.filter(status='completed').aggregate(total=Sum('total_distance'))['total'] or 0
    total_fuel_litres = vehicle.fuel_entries.aggregate(total=Sum('quantity_litres'))['total'] or Decimal('0.00')
    total_expense = vehicle.expenses.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    total_income = sum((t.trip_income for t in vehicle.trips.exclude(status='cancelled')), Decimal('0.00'))
    mileage = round(float(total_km) / float(total_fuel_litres), 2) if total_fuel_litres > 0 and total_km > 0 else None

    return render(request, 'vehicles/vehicle_detail.html', {
        'vehicle': vehicle,
        'expiring_docs': vehicle.get_expiring_documents(within_days=30),
        'trips': trips,
        'expenses': expenses,
        'maintenance_records': maintenance_records,
        'fuel_entries': fuel_entries,
        'owner_payments': owner_payments,
        'total_km': total_km,
        'total_fuel_litres': total_fuel_litres,
        'total_expense': total_expense,
        'total_income': total_income,
        'net_profit': total_income - total_expense,
        'mileage': mileage,
    })


@role_required(*OPERATIONS_ROLES)
def vehicle_edit(request, pk):
    vehicle = get_org_object_or_404(Vehicle, request, pk=pk)
    branches = scope_queryset_to_org(Branch.objects.filter(is_active=True), request).filter(
        organization=vehicle.organization
    )

    if request.method == 'POST':
        data, val_err = _extract_vehicle_data(request, vehicle.organization, existing_vehicle=vehicle)
        ok_files, file_err = _validate_vehicle_files(request)
        has_running_trip = Trip.objects.filter(
            vehicle=vehicle,
            status__in=[Trip.Status.IN_TRANSIT, Trip.Status.LOADING, Trip.Status.UNLOADING],
        ).exists()
        has_active_maint = MaintenanceRecord.objects.filter(
            vehicle=vehicle,
            status=MaintenanceRecord.Status.IN_PROGRESS,
        ).exists()

        if not data['registration_number'] or not data['name']:
            messages.error(request, 'Registration number and vehicle name are required.')
        elif val_err:
            messages.error(request, val_err)
        elif has_running_trip and data['status'] != Vehicle.Status.ON_TRIP:
            messages.error(request, 'Cannot manually change status while this vehicle has an active trip in progress.')
        elif not has_running_trip and data['status'] == Vehicle.Status.ON_TRIP:
            messages.error(request, 'On Trip status is managed automatically by active trips.')
        elif has_active_maint and data['status'] == Vehicle.Status.AVAILABLE:
            messages.error(request, 'Cannot mark vehicle Available while a maintenance record is In Progress.')
        elif Vehicle.objects.filter(
            organization=vehicle.organization,
            registration_number=data['registration_number'],
        ).exclude(pk=vehicle.pk).exists():
            messages.error(request, f'Another vehicle with registration "{data["registration_number"]}" already exists.')
        elif not ok_files:
            messages.error(request, file_err)
        else:
            for key, val in data.items():
                setattr(vehicle, key, val)
            for field in ('image', 'rc_document', 'insurance_document', 'puc_document', 'fitness_document', 'permit_document'):
                if field in request.FILES:
                    setattr(vehicle, field, request.FILES[field])
            vehicle.save()
            log_activity(request, ActivityLog.Action.UPDATE, 'vehicles', f'Updated vehicle {vehicle.registration_number}', obj=vehicle)
            messages.success(request, f'Vehicle "{vehicle.registration_number}" updated.')
            return redirect('vehicles:detail', pk=vehicle.pk)

    return render(request, 'vehicles/vehicle_form.html', {
        'mode': 'edit',
        'vehicle': vehicle,
        'branches': branches,
        'type_choices': Vehicle.VehicleType.choices,
        'ownership_choices': Vehicle.OwnershipType.choices,
        'status_choices': Vehicle.Status.choices,
    })


@role_required(*OPERATIONS_ROLES)
def vehicle_delete(request, pk):
    if request.method != 'POST':
        return redirect('vehicles:list')
    vehicle = get_org_object_or_404(Vehicle, request, pk=pk)
    if (
        vehicle.trips.exists()
        or vehicle.bookings.exists()
        or vehicle.fuel_entries.exists()
        or vehicle.maintenance_records.exists()
        or vehicle.expenses.exists()
        or vehicle.owner_payments.exists()
    ):
        messages.error(
            request,
            f'Vehicle "{vehicle.registration_number}" has historical records and cannot be deleted. Set its status to Inactive instead.',
        )
        return redirect('vehicles:detail', pk=vehicle.pk)

    reg = vehicle.registration_number
    org = vehicle.organization
    vehicle.delete()
    log_activity(request, ActivityLog.Action.DELETE, 'vehicles', f'Deleted vehicle {reg}', organization=org)
    messages.success(request, f'Vehicle "{reg}" deleted.')
    return redirect('vehicles:list')
