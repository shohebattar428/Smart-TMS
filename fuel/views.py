from decimal import Decimal
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q, Sum
from django.shortcuts import redirect, render
from django.utils import timezone

from accounts.models import ActivityLog, User
from accounts.permissions import (
    STAFF_ROLES,
    get_org_object_or_404,
    get_target_organization_for_create,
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
from drivers.models import Driver
from expenses.models import sync_fuel_expense
from fuel.models import FuelEntry
from trips.models import Trip
from vehicles.models import Vehicle


@role_required(*STAFF_ROLES)
def fuel_list(request):
    qs = scope_queryset_to_org(
        FuelEntry.objects.select_related('vehicle', 'trip', 'driver', 'organization'),
        request,
    )
    q = request.GET.get('q', '').strip()
    vehicle_id = request.GET.get('vehicle', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    df_parsed = parse_date_safe(date_from)
    dt_parsed = parse_date_safe(date_to)

    if q:
        qs = qs.filter(
            Q(vehicle__registration_number__icontains=q)
            | Q(fuel_station__icontains=q)
            | Q(trip__trip_id__icontains=q)
            | Q(driver__full_name__icontains=q)
        )
    if vehicle_id:
        veh_pk = parse_int(vehicle_id)
        qs = qs.filter(vehicle_id=veh_pk) if veh_pk is not None else qs.none()
    if df_parsed:
        qs = qs.filter(fuel_date__gte=df_parsed)
    if dt_parsed:
        qs = qs.filter(fuel_date__lte=dt_parsed)

    totals = qs.aggregate(
        total_litres=Sum('quantity_litres'),
        total_cost=Sum('total_cost'),
    )

    # Vehicle-wise mileage summary
    vehicles = scope_queryset_to_org(Vehicle.objects.all(), request)
    vehicle_stats = []
    for v in vehicles:
        v_fuel = qs.filter(vehicle=v).aggregate(
            litres=Sum('quantity_litres'),
            cost=Sum('total_cost'),
        )
        litres = v_fuel['litres'] or Decimal('0.00')
        if litres > 0:
            km_qs = v.trips.filter(status=Trip.Status.COMPLETED)
            if df_parsed:
                km_qs = km_qs.filter(actual_arrival__date__gte=df_parsed)
            if dt_parsed:
                km_qs = km_qs.filter(actual_arrival__date__lte=dt_parsed)
            km = km_qs.aggregate(total=Sum('total_distance'))['total'] or 0
            mileage = round(float(km) / float(litres), 2) if km > 0 else None
            vehicle_stats.append({
                'vehicle': v,
                'litres': litres,
                'cost': v_fuel['cost'] or Decimal('0.00'),
                'km': km,
                'mileage': mileage,
            })

    paginator = Paginator(qs, 15)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'fuel/fuel_list.html', {
        'page_obj': page_obj,
        'vehicles': vehicles,
        'total_litres': totals['total_litres'] or Decimal('0.00'),
        'total_cost': totals['total_cost'] or Decimal('0.00'),
        'vehicle_stats': vehicle_stats,
        'q': q,
        'vehicle_id': vehicle_id,
        'date_from': date_from,
        'date_to': date_to,
    })


@role_required(*STAFF_ROLES)
def fuel_create(request):
    vehicles = scope_queryset_to_org(Vehicle.objects.all(), request)
    trips = scope_queryset_to_org(Trip.objects.select_related('vehicle', 'driver').order_by('-created_at'), request)
    drivers = scope_queryset_to_org(Driver.objects.all(), request)

    if request.method == 'POST':
        vehicle = safe_get_by_pk(vehicles, request.POST.get('vehicle'))
        trip_id = request.POST.get('trip', '').strip()
        driver_id = request.POST.get('driver', '').strip()
        trip = safe_get_by_pk(trips, trip_id) if trip_id else None
        driver = safe_get_by_pk(drivers, driver_id) if driver_id else (trip.driver if trip else None)

        fuel_date_raw = request.POST.get('fuel_date', '').strip()
        fuel_date = parse_date_safe(fuel_date_raw) if fuel_date_raw else timezone.localdate()
        fuel_type = request.POST.get('fuel_type', FuelEntry.FuelType.DIESEL).strip()
        if fuel_type not in FuelEntry.FuelType.values:
            fuel_type = FuelEntry.FuelType.DIESEL
        qty = parse_decimal(request.POST.get('quantity_litres'))
        rate = parse_decimal(request.POST.get('rate_per_litre'))
        fuel_station = request.POST.get('fuel_station', '').strip()
        odo_raw = request.POST.get('odometer_reading', '').strip()
        odometer = parse_int(odo_raw) if odo_raw else None
        notes = request.POST.get('notes', '').strip()
        receipt = request.FILES.get('receipt')

        ok_file, err_file = validate_uploaded_file(receipt, ALLOWED_DOCUMENT_EXTENSIONS)
        if not vehicle:
            messages.error(request, 'Please select a valid vehicle.')
        elif trip and trip.organization_id != vehicle.organization_id:
            messages.error(request, 'Selected trip does not belong to the vehicle organization.')
        elif driver and driver.organization_id != vehicle.organization_id:
            messages.error(request, 'Selected driver does not belong to the vehicle organization.')
        elif fuel_date is None:
            messages.error(request, 'Enter a valid YYYY-MM-DD fuel date.')
        elif odo_raw and (odometer is None or odometer < 0):
            messages.error(request, 'Odometer reading must be a valid non-negative integer.')
        elif qty is None or qty <= 0 or rate is None or rate <= 0:
            messages.error(request, 'Quantity (litres) and rate per litre must be greater than zero.')
        elif not ok_file:
            messages.error(request, err_file)
        else:
            with transaction.atomic():
                entry = FuelEntry.objects.create(
                    organization=vehicle.organization,
                    branch=vehicle.branch,
                    vehicle=vehicle,
                    trip=trip,
                    driver=driver,
                    fuel_date=fuel_date,
                    fuel_type=fuel_type,
                    quantity_litres=qty,
                    rate_per_litre=rate,
                    fuel_station=fuel_station,
                    odometer_reading=odometer,
                    receipt=receipt,
                    notes=notes,
                    created_by=request.user,
                )
                sync_fuel_expense(entry, user=request.user)
                if odometer and odometer > vehicle.current_odometer:
                    vehicle.current_odometer = odometer
                    vehicle.save(update_fields=['current_odometer', 'updated_at'])
                    from maintenance.predictor import evaluate_and_notify_vehicle
                    evaluate_and_notify_vehicle(vehicle)
                log_activity(request, ActivityLog.Action.CREATE, 'fuel', f'Recorded fuel entry {qty}L for {vehicle.registration_number}', obj=entry)
            messages.success(request, f'Fuel entry saved (Total: Rs.{entry.total_cost}).')
            return redirect('fuel:list')

    return render(request, 'fuel/fuel_form.html', {
        'mode': 'create',
        'vehicles': vehicles,
        'trips': trips[:100],
        'drivers': drivers,
        'fuel_types': FuelEntry.FuelType.choices,
        'today': timezone.localdate().isoformat(),
    })


@role_required(*STAFF_ROLES)
def fuel_edit(request, pk):
    entry = get_org_object_or_404(FuelEntry, request, pk=pk)
    vehicles = scope_queryset_to_org(Vehicle.objects.filter(organization=entry.organization), request)
    trips = scope_queryset_to_org(Trip.objects.filter(organization=entry.organization).order_by('-created_at'), request)
    drivers = scope_queryset_to_org(Driver.objects.filter(organization=entry.organization), request)

    if request.method == 'POST':
        vehicle = safe_get_by_pk(vehicles, request.POST.get('vehicle'))
        trip_id = request.POST.get('trip', '').strip()
        driver_id = request.POST.get('driver', '').strip()
        trip = safe_get_by_pk(trips, trip_id) if trip_id else None
        driver = safe_get_by_pk(drivers, driver_id) if driver_id else None

        fuel_date_raw = request.POST.get('fuel_date', '').strip()
        parsed_date = parse_date_safe(fuel_date_raw) if fuel_date_raw else entry.fuel_date
        fuel_type_val = request.POST.get('fuel_type', entry.fuel_type).strip()
        if fuel_type_val not in FuelEntry.FuelType.values:
            fuel_type_val = entry.fuel_type
        qty = parse_decimal(request.POST.get('quantity_litres'))
        rate = parse_decimal(request.POST.get('rate_per_litre'))
        odo_str = request.POST.get('odometer_reading', '').strip()
        parsed_odo = parse_int(odo_str) if odo_str else None
        receipt = request.FILES.get('receipt')
        ok_file, err_file = validate_uploaded_file(receipt, ALLOWED_DOCUMENT_EXTENSIONS)

        if not vehicle:
            messages.error(request, 'Please select a valid vehicle.')
        elif parsed_date is None:
            messages.error(request, 'Enter a valid YYYY-MM-DD fuel date.')
        elif odo_str and (parsed_odo is None or parsed_odo < 0):
            messages.error(request, 'Odometer reading must be a valid non-negative integer.')
        elif qty is None or qty <= 0 or rate is None or rate <= 0:
            messages.error(request, 'Quantity and rate must be greater than zero.')
        elif not ok_file:
            messages.error(request, err_file)
        else:
            with transaction.atomic():
                entry.vehicle = vehicle
                entry.branch = vehicle.branch
                entry.trip = trip
                entry.driver = driver
                entry.fuel_date = parsed_date
                entry.fuel_type = fuel_type_val
                entry.quantity_litres = qty
                entry.rate_per_litre = rate
                entry.fuel_station = request.POST.get('fuel_station', '').strip()
                entry.odometer_reading = parsed_odo
                entry.notes = request.POST.get('notes', '').strip()
                if receipt:
                    entry.receipt = receipt
                entry.save()
                sync_fuel_expense(entry, user=request.user)
                if parsed_odo and parsed_odo > vehicle.current_odometer:
                    vehicle.current_odometer = parsed_odo
                    vehicle.save(update_fields=['current_odometer', 'updated_at'])
                    from maintenance.predictor import evaluate_and_notify_vehicle
                    evaluate_and_notify_vehicle(vehicle)
                log_activity(request, ActivityLog.Action.UPDATE, 'fuel', f'Updated fuel entry #{entry.pk}', obj=entry)
            messages.success(request, 'Fuel entry updated.')
            return redirect('fuel:list')

    return render(request, 'fuel/fuel_form.html', {
        'mode': 'edit',
        'entry': entry,
        'vehicles': vehicles,
        'trips': trips[:100],
        'drivers': drivers,
        'fuel_types': FuelEntry.FuelType.choices,
        'today': timezone.localdate().isoformat(),
    })


@role_required(*STAFF_ROLES)
def fuel_delete(request, pk):
    if request.method != 'POST':
        return redirect('fuel:list')
    entry = get_org_object_or_404(FuelEntry, request, pk=pk)
    org = entry.organization
    desc = str(entry)
    with transaction.atomic():
        entry.delete()  # Cascades to linked_expense automatically
        log_activity(request, ActivityLog.Action.DELETE, 'fuel', f'Deleted fuel entry: {desc}', organization=org)
    messages.success(request, 'Fuel entry and linked expense removed.')
    return redirect('fuel:list')
