import hmac
import json
from decimal import Decimal
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt

from accounts.models import ActivityLog, User
from accounts.permissions import (
    OPERATIONS_ROLES,
    STAFF_ROLES,
    get_org_object_or_404,
    role_required,
    scope_queryset_to_org,
)
from accounts.utils import log_activity, parse_date_safe, parse_decimal, parse_int, safe_get_by_pk
from bookings.models import Booking
from drivers.models import Driver
from notifications.models import Notification
from notifications.services import notify_user
from trips.models import Trip, TripLocationLog, VehicleGPSTracker
from trips.services import (
    cancel_trip_atomic,
    complete_trip_atomic,
    compute_gps_freshness,
    create_trip_atomic,
    hash_device_key,
    record_gps_location,
    register_gps_tracker,
    start_trip_atomic,
)
from vehicles.models import Vehicle


@role_required(*STAFF_ROLES)
def trip_list(request):
    qs = scope_queryset_to_org(
        Trip.objects.select_related('booking', 'booking__customer', 'vehicle', 'driver', 'organization'),
        request,
    )
    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip()
    vehicle_id = request.GET.get('vehicle', '').strip()
    driver_id = request.GET.get('driver', '').strip()

    if q:
        qs = qs.filter(
            Q(trip_id__icontains=q)
            | Q(booking__booking_id__icontains=q)
            | Q(starting_location__icontains=q)
            | Q(destination__icontains=q)
            | Q(vehicle__registration_number__icontains=q)
            | Q(driver__full_name__icontains=q)
        )
    if status:
        qs = qs.filter(status=status)
    vehicle_pk = parse_int(vehicle_id)
    if vehicle_id:
        qs = qs.filter(vehicle_id=vehicle_pk) if vehicle_pk is not None else qs.none()
    driver_pk = parse_int(driver_id)
    if driver_id:
        qs = qs.filter(driver_id=driver_pk) if driver_pk is not None else qs.none()

    paginator = Paginator(qs, 15)
    page_obj = paginator.get_page(request.GET.get('page'))
    vehicles = scope_queryset_to_org(Vehicle.objects.all(), request)
    drivers = scope_queryset_to_org(Driver.objects.all(), request)

    return render(request, 'trips/trip_list.html', {
        'page_obj': page_obj,
        'status_choices': Trip.Status.choices,
        'vehicles': vehicles,
        'drivers': drivers,
        'q': q,
        'status': status,
        'vehicle_id': vehicle_id,
        'driver_id': driver_id,
    })


@role_required(*OPERATIONS_ROLES)
def trip_create(request):
    bookings = scope_queryset_to_org(
        Booking.objects.exclude(status__in=[Booking.Status.CANCELLED, Booking.Status.DELIVERED]).select_related('customer', 'assigned_vehicle', 'assigned_driver'),
        request,
    )
    vehicles = scope_queryset_to_org(Vehicle.objects.filter(status=Vehicle.Status.AVAILABLE), request)
    drivers = scope_queryset_to_org(Driver.objects.filter(status=Driver.Status.AVAILABLE), request)

    selected_booking = None
    booking_pk = request.GET.get('booking') or request.POST.get('booking')
    if booking_pk:
        selected_booking = safe_get_by_pk(bookings, booking_pk)

    if request.method == 'POST':
        booking = safe_get_by_pk(bookings, request.POST.get('booking'))
        vehicle = safe_get_by_pk(scope_queryset_to_org(Vehicle.objects.all(), request), request.POST.get('vehicle'))
        driver = safe_get_by_pk(scope_queryset_to_org(Driver.objects.all(), request), request.POST.get('driver'))
        starting_location = request.POST.get('starting_location', '').strip()
        destination = request.POST.get('destination', '').strip()
        starting_km = parse_int(request.POST.get('starting_km'), 0)
        exp_str = request.POST.get('expected_arrival', '').strip()
        expected_arrival = parse_datetime(exp_str) if exp_str else None
        loading_details = request.POST.get('loading_details', '').strip()
        notes = request.POST.get('notes', '').strip()
        start_immediately = request.POST.get('start_immediately') == 'on'

        if not booking or not vehicle or not driver or not starting_location or not destination:
            messages.error(request, 'Booking, vehicle, driver, starting location, and destination are required.')
        elif starting_km is None or starting_km < 0:
            messages.error(request, 'Starting KM must be a valid non-negative integer.')
        else:
            try:
                trip = create_trip_atomic(
                    booking=booking,
                    vehicle=vehicle,
                    driver=driver,
                    starting_location=starting_location,
                    destination=destination,
                    starting_km=starting_km,
                    expected_arrival=expected_arrival,
                    loading_details=loading_details,
                    notes=notes,
                    start_immediately=start_immediately,
                    user=request.user,
                    request=request,
                )
                messages.success(request, f'Trip "{trip.trip_id}" created successfully.')
                return redirect('trips:detail', pk=trip.pk)
            except ValueError as exc:
                messages.error(request, str(exc))

    return render(request, 'trips/trip_form.html', {
        'bookings': bookings,
        'vehicles': vehicles,
        'drivers': drivers,
        'selected_booking': selected_booking,
    })


@role_required(*STAFF_ROLES)
def trip_detail(request, pk):
    trip = get_org_object_or_404(
        Trip.objects.select_related('booking', 'booking__customer', 'vehicle', 'driver', 'organization'),
        request,
        pk=pk,
    )
    expenses = trip.expenses.order_by('-expense_date')
    fuel_entries = trip.fuel_entries.order_by('-fuel_date')
    location_logs = trip.location_logs.all()[:30]
    latest_log = location_logs[0] if location_logs else None
    freshness = compute_gps_freshness(latest_log.recorded_at if latest_log else None)
    gps_points = [
        {
            'lat': float(log.latitude),
            'lng': float(log.longitude),
            'note': log.location_note,
            'speed': float(log.speed_kmh) if log.speed_kmh is not None else None,
            'source': log.get_source_display(),
            'recorded_at': log.recorded_at.strftime('%Y-%m-%d %H:%M'),
        }
        for log in reversed(list(location_logs))
    ]
    return render(request, 'trips/trip_detail.html', {
        'trip': trip,
        'expenses': expenses,
        'fuel_entries': fuel_entries,
        'location_logs': location_logs,
        'freshness': freshness,
        'gps_points_json': json.dumps(gps_points),
        'status_choices': [
            (Trip.Status.IN_TRANSIT, 'In Transit'),
            (Trip.Status.LOADING, 'Loading'),
            (Trip.Status.UNLOADING, 'Unloading'),
        ],
    })


@role_required(*OPERATIONS_ROLES)
def trip_start(request, pk):
    if request.method != 'POST':
        return redirect('trips:detail', pk=pk)
    trip = get_org_object_or_404(Trip, request, pk=pk)
    skm = parse_int(request.POST.get('starting_km')) if request.POST.get('starting_km', '').strip() else None
    try:
        start_trip_atomic(trip, starting_km=skm, user=request.user, request=request)
        messages.success(request, f'Trip "{trip.trip_id}" started. Vehicle & driver marked On Trip.')
    except ValueError as exc:
        messages.error(request, str(exc))
    return redirect('trips:detail', pk=trip.pk)


@role_required(*OPERATIONS_ROLES)
def trip_update_status(request, pk):
    if request.method != 'POST':
        return redirect('trips:detail', pk=pk)
    trip = get_org_object_or_404(Trip, request, pk=pk)
    new_status = request.POST.get('status', '').strip()
    if trip.status in (Trip.Status.COMPLETED, Trip.Status.CANCELLED):
        messages.error(request, 'Cannot change status of a completed or cancelled trip.')
    elif new_status in (Trip.Status.IN_TRANSIT, Trip.Status.LOADING, Trip.Status.UNLOADING):
        if trip.status == Trip.Status.SCHEDULED:
            try:
                trip = start_trip_atomic(trip, user=request.user, request=request)
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect('trips:detail', pk=trip.pk)
        has_notes = bool(request.POST.get('loading_details', '').strip() or request.POST.get('unloading_details', '').strip())
        if trip.status != new_status or has_notes:
            trip.status = new_status
            if request.POST.get('loading_details', '').strip():
                trip.loading_details = request.POST.get('loading_details', '').strip()
            if request.POST.get('unloading_details', '').strip():
                trip.unloading_details = request.POST.get('unloading_details', '').strip()
            trip.save()
            log_activity(request, ActivityLog.Action.STATUS_CHANGE, 'trips', f'Trip {trip.trip_id} status -> {trip.get_status_display()}', obj=trip)
            if trip.booking and trip.booking.customer and trip.booking.customer.user:
                notify_user(
                    trip.booking.customer.user,
                    f'Trip Update: {trip.trip_id} ({trip.get_status_display()})',
                    f'Your shipment for booking {trip.booking.booking_id} is now {trip.get_status_display()}.',
                    category=Notification.Category.TRIP,
                    link=f'/customer-portal/bookings/{trip.booking.pk}/',
                    organization=trip.organization,
                    send_email=True,
                )
        messages.success(request, f'Trip status updated to {trip.get_status_display()}.')
    else:
        messages.error(request, 'Invalid trip status selected.')
    return redirect('trips:detail', pk=trip.pk)


@role_required(*OPERATIONS_ROLES)
def trip_complete(request, pk):
    if request.method != 'POST':
        return redirect('trips:detail', pk=pk)
    trip = get_org_object_or_404(Trip, request, pk=pk)
    ending_km = parse_int(request.POST.get('ending_km'))
    unloading_details = request.POST.get('unloading_details', '').strip()
    delivery_proof = request.FILES.get('delivery_proof')
    signature_data_url = request.POST.get('signature_data', '').strip()
    confirmed_by_name = request.POST.get('confirmed_by_name', '').strip()

    try:
        trip = complete_trip_atomic(
            trip,
            ending_km=ending_km,
            unloading_details=unloading_details,
            delivery_proof=delivery_proof,
            signature_data_url=signature_data_url,
            confirmed_by_name=confirmed_by_name,
            user=request.user,
            request=request,
        )
        messages.success(request, f'Trip "{trip.trip_id}" completed. Distance: {trip.total_distance} km.')
    except ValueError as exc:
        messages.error(request, str(exc))
    return redirect('trips:detail', pk=trip.pk)


@role_required(*OPERATIONS_ROLES)
def trip_cancel(request, pk):
    if request.method != 'POST':
        return redirect('trips:detail', pk=pk)
    trip = get_org_object_or_404(Trip, request, pk=pk)
    try:
        cancel_trip_atomic(trip, user=request.user, request=request)
        messages.warning(request, f'Trip "{trip.trip_id}" cancelled.')
    except ValueError as exc:
        messages.error(request, str(exc))
    return redirect('trips:detail', pk=trip.pk)


@role_required(*OPERATIONS_ROLES, User.Role.DRIVER)
def trip_gps_update(request, pk):
    """GPS integration endpoint: stores real submitted coordinates (never fabricated)."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    if request.user.is_driver:
        trip = Trip.objects.filter(pk=pk, driver__user=request.user).first()
        if not trip:
            return JsonResponse({'error': 'Not authorized for this trip'}, status=403)
    else:
        trip = get_org_object_or_404(Trip, request, pk=pk)

    lat = parse_decimal(request.POST.get('latitude'))
    lng = parse_decimal(request.POST.get('longitude'))
    speed = parse_decimal(request.POST.get('speed_kmh')) if request.POST.get('speed_kmh', '').strip() else None
    heading = parse_decimal(request.POST.get('heading_deg')) if request.POST.get('heading_deg', '').strip() else None
    odo = parse_int(request.POST.get('odometer_reading')) if request.POST.get('odometer_reading', '').strip() else None
    note = request.POST.get('location_note', '').strip()

    if lat is None or lng is None or not (-90 <= lat <= 90) or not (-180 <= lng <= 180):
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'error': 'Valid latitude (-90..90) and longitude (-180..180) are required.'}, status=400)
        messages.error(request, 'Valid latitude (-90..90) and longitude (-180..180) are required.')
        return redirect('trips:detail', pk=trip.pk)
    if trip.status in (Trip.Status.COMPLETED, Trip.Status.CANCELLED):
        msg = 'Cannot record GPS updates on a completed or cancelled trip.'
        return JsonResponse({'error': msg}, status=400) if request.headers.get('X-Requested-With') == 'XMLHttpRequest' else redirect('trips:detail', pk=trip.pk)
    if speed is not None and speed < 0:
        return JsonResponse({'error': 'Speed cannot be negative.'}, status=400) if request.headers.get('X-Requested-With') == 'XMLHttpRequest' else redirect('trips:detail', pk=trip.pk)
    if odo is not None and odo < 0:
        return JsonResponse({'error': 'Odometer reading cannot be negative.'}, status=400) if request.headers.get('X-Requested-With') == 'XMLHttpRequest' else redirect('trips:detail', pk=trip.pk)

    source = TripLocationLog.Source.DRIVER_PORTAL if request.user.is_driver else TripLocationLog.Source.MANUAL
    log = record_gps_location(
        trip=trip,
        latitude=lat,
        longitude=lng,
        speed_kmh=speed,
        heading_deg=heading,
        odometer_km=odo,
        source=source,
        location_note=note,
        user=request.user,
    )
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({
            'ok': True,
            'latitude': str(log.latitude),
            'longitude': str(log.longitude),
            'recorded_at': log.recorded_at.isoformat(),
        })
    messages.success(request, 'GPS location update recorded.')
    if request.user.is_driver:
        return redirect('dashboard:driver_trip_detail', pk=trip.pk)
    return redirect('trips:detail', pk=trip.pk)


@role_required(*OPERATIONS_ROLES)
def live_tracking_dashboard(request):
    """Live Vehicle Tracking System map and fleet telemetry overview."""
    vehicles_qs = scope_queryset_to_org(
        Vehicle.objects.exclude(status=Vehicle.Status.INACTIVE).select_related('organization', 'branch'),
        request,
    )
    status_filter = request.GET.get('status', '').strip()
    if status_filter:
        vehicles_qs = vehicles_qs.filter(status=status_filter)

    fleet_rows = []
    map_markers = []
    live_count = 0
    outdated_count = 0
    no_signal_count = 0

    for v in vehicles_qs:
        active_trip = (
            v.trips
            .filter(status__in=Trip.ACTIVE_STATUSES)
            .select_related('driver', 'booking', 'booking__customer')
            .order_by('-created_at')
            .first()
        )
        latest_log = (
            TripLocationLog.objects
            .filter(Q(vehicle=v) | Q(trip__vehicle=v))
            .select_related('trip')
            .order_by('-recorded_at')
            .first()
        )
        freshness = compute_gps_freshness(latest_log.recorded_at if latest_log else None)
        if freshness['state'] == 'live':
            live_count += 1
        elif freshness['state'] == 'outdated':
            outdated_count += 1
        else:
            no_signal_count += 1

        fleet_rows.append({
            'vehicle': v,
            'active_trip': active_trip,
            'latest_log': latest_log,
            'freshness': freshness,
        })

        if latest_log:
            route_points = []
            if active_trip:
                route_points = [
                    [float(pt.latitude), float(pt.longitude)]
                    for pt in active_trip.location_logs.order_by('recorded_at')[:50]
                ]
            map_markers.append({
                'vehicle_id': v.pk,
                'reg': v.registration_number,
                'name': v.name,
                'vehicle_status': v.get_status_display(),
                'trip_id': active_trip.trip_id if active_trip else None,
                'trip_pk': active_trip.pk if active_trip else None,
                'trip_status': active_trip.get_status_display() if active_trip else 'Idle',
                'driver': active_trip.driver.full_name if active_trip else '-',
                'pickup': active_trip.starting_location if active_trip else '-',
                'destination': active_trip.destination if active_trip else '-',
                'pickup_lat': float(active_trip.booking.pickup_lat) if (active_trip and active_trip.booking.pickup_lat) else None,
                'pickup_lng': float(active_trip.booking.pickup_lng) if (active_trip and active_trip.booking.pickup_lng) else None,
                'delivery_lat': float(active_trip.booking.delivery_lat) if (active_trip and active_trip.booking.delivery_lat) else None,
                'delivery_lng': float(active_trip.booking.delivery_lng) if (active_trip and active_trip.booking.delivery_lng) else None,
                'lat': float(latest_log.latitude),
                'lng': float(latest_log.longitude),
                'speed': float(latest_log.speed_kmh) if latest_log.speed_kmh is not None else None,
                'note': latest_log.location_note,
                'last_update': latest_log.recorded_at.strftime('%Y-%m-%d %H:%M'),
                'freshness_state': freshness['state'],
                'freshness_label': freshness['label'],
                'route_points': route_points,
            })

    trackers = scope_queryset_to_org(
        VehicleGPSTracker.objects.select_related('vehicle'),
        request,
        org_field='vehicle__organization',
    )
    active_trips = scope_queryset_to_org(
        Trip.objects.filter(status__in=Trip.ACTIVE_STATUSES).select_related('vehicle', 'driver'),
        request,
    )

    return render(request, 'trips/live_tracking.html', {
        'fleet_rows': fleet_rows,
        'map_markers_json': json.dumps(map_markers),
        'live_count': live_count,
        'outdated_count': outdated_count,
        'no_signal_count': no_signal_count,
        'status_choices': Vehicle.Status.choices,
        'status_filter': status_filter,
        'active_trips': active_trips,
        'vehicles': vehicles_qs,
        'trackers': trackers,
    })


@role_required(*OPERATIONS_ROLES)
def manual_vehicle_gps_update(request):
    """Manual location update form from the Live Tracking Dashboard for demo/testing."""
    if request.method != 'POST':
        return redirect('trips:live_tracking')
    vehicle = get_org_object_or_404(Vehicle, request, pk=request.POST.get('vehicle'))
    trip_id = request.POST.get('trip', '').strip()
    trip = Trip.objects.filter(pk=trip_id, vehicle=vehicle).first() if trip_id else (
        vehicle.trips.filter(status__in=Trip.ACTIVE_STATUSES).order_by('-created_at').first()
    )
    lat = parse_decimal(request.POST.get('latitude'))
    lng = parse_decimal(request.POST.get('longitude'))
    speed = parse_decimal(request.POST.get('speed_kmh')) if request.POST.get('speed_kmh', '').strip() else None
    odo = parse_int(request.POST.get('odometer_km')) if request.POST.get('odometer_km', '').strip() else None
    note = request.POST.get('location_note', '').strip()

    if lat is None or lng is None or not (-90 <= lat <= 90) or not (-180 <= lng <= 180):
        messages.error(request, 'Valid latitude (-90..90) and longitude (-180..180) are required.')
        return redirect('trips:live_tracking')

    record_gps_location(
        trip=trip,
        vehicle=vehicle,
        latitude=lat,
        longitude=lng,
        speed_kmh=speed,
        odometer_km=odo,
        source=TripLocationLog.Source.MANUAL,
        location_note=note,
        user=request.user,
    )
    messages.success(request, f'Recorded GPS coordinate for {vehicle.registration_number}.')
    return redirect('trips:live_tracking')


@role_required(*OPERATIONS_ROLES)
def register_gps_tracker_view(request):
    """Register or rotate a VehicleGPSTracker device key."""
    if request.method != 'POST':
        return redirect('trips:live_tracking')
    vehicle = get_org_object_or_404(Vehicle, request, pk=request.POST.get('vehicle'))
    device_id = request.POST.get('device_id', '').strip()
    device_name = request.POST.get('device_name', '').strip()
    if not device_id:
        messages.error(request, 'Device ID / IMEI is required.')
        return redirect('trips:live_tracking')
    conflict = VehicleGPSTracker.objects.filter(device_id=device_id).exclude(vehicle=vehicle).exists()
    if conflict:
        messages.error(request, f'Device ID "{device_id}" is already linked to another vehicle.')
        return redirect('trips:live_tracking')
    tracker, raw_key = register_gps_tracker(vehicle, device_id, device_name)
    log_activity(request, ActivityLog.Action.UPDATE, 'trips', f'Registered GPS tracker {device_id} for {vehicle.registration_number}', obj=vehicle)
    messages.success(
        request,
        f'GPS Tracker "{tracker.device_id}" registered for {vehicle.registration_number}. One-time API Key: {raw_key}',
    )
    return redirect('trips:live_tracking')


@role_required(*STAFF_ROLES)
def tracking_history(request):
    """Movement history across vehicles and trips with date & vehicle filters + map polyline."""
    qs = scope_queryset_to_org(
        TripLocationLog.objects.select_related('vehicle', 'trip', 'trip__driver', 'recorded_by'),
        request,
        org_field='vehicle__organization',
    )
    vehicle_id = request.GET.get('vehicle', '').strip()
    trip_id = request.GET.get('trip', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    source = request.GET.get('source', '').strip()
    df_parsed = parse_date_safe(date_from)
    dt_parsed = parse_date_safe(date_to)

    if vehicle_id:
        v_pk = parse_int(vehicle_id)
        qs = qs.filter(vehicle_id=v_pk) if v_pk is not None else qs.none()
    if trip_id:
        t_pk = parse_int(trip_id)
        qs = qs.filter(trip_id=t_pk) if t_pk is not None else qs.none()
    if df_parsed:
        qs = qs.filter(recorded_at__date__gte=df_parsed)
    if dt_parsed:
        qs = qs.filter(recorded_at__date__lte=dt_parsed)
    if source:
        qs = qs.filter(source=source)

    map_points = [
        {
            'lat': float(log.latitude),
            'lng': float(log.longitude),
            'vehicle': log.vehicle.registration_number if log.vehicle else '-',
            'trip': log.trip.trip_id if log.trip else '-',
            'note': log.location_note,
            'recorded_at': log.recorded_at.strftime('%Y-%m-%d %H:%M'),
        }
        for log in reversed(list(qs[:150]))
    ]

    paginator = Paginator(qs, 25)
    page_obj = paginator.get_page(request.GET.get('page'))
    vehicles = scope_queryset_to_org(Vehicle.objects.all(), request)
    trips = scope_queryset_to_org(Trip.objects.order_by('-created_at'), request)[:100]

    return render(request, 'trips/tracking_history.html', {
        'page_obj': page_obj,
        'vehicles': vehicles,
        'trips': trips,
        'source_choices': TripLocationLog.Source.choices,
        'map_points_json': json.dumps(map_points),
        'vehicle_id': vehicle_id,
        'trip_id': trip_id,
        'date_from': date_from,
        'date_to': date_to,
        'source': source,
    })


@login_required
def trip_gps_data_api(request, pk):
    """Authorized JSON endpoint returning GPS points and freshness for a trip."""
    user = request.user
    if user.is_driver:
        trip = Trip.objects.filter(pk=pk, driver__user=user).select_related('vehicle', 'driver', 'booking').first()
        if not trip:
            raise PermissionDenied('Not authorized for this trip.')
    elif user.is_customer:
        trip = Trip.objects.filter(pk=pk, booking__customer__user=user).select_related('vehicle', 'driver', 'booking').first()
        if not trip:
            raise PermissionDenied('Not authorized for this trip.')
    elif user.effective_role in STAFF_ROLES:
        trip = get_org_object_or_404(Trip.objects.select_related('vehicle', 'driver', 'booking'), request, pk=pk)
    else:
        raise PermissionDenied('Insufficient permissions.')

    logs = list(trip.location_logs.order_by('-recorded_at')[:100])
    latest = logs[0] if logs else None
    freshness = compute_gps_freshness(latest.recorded_at if latest else None)
    return JsonResponse({
        'trip_id': trip.trip_id,
        'status': trip.get_status_display(),
        'vehicle': trip.vehicle.registration_number,
        'driver': trip.driver.full_name,
        'starting_location': trip.starting_location,
        'destination': trip.destination,
        'total_distance': trip.total_distance,
        'freshness': freshness,
        'points': [
            {
                'latitude': float(pt.latitude),
                'longitude': float(pt.longitude),
                'speed_kmh': float(pt.speed_kmh) if pt.speed_kmh is not None else None,
                'source': pt.get_source_display(),
                'location_note': pt.location_note,
                'recorded_at': pt.recorded_at.isoformat(),
            }
            for pt in reversed(logs)
        ],
    })


@csrf_exempt
def gps_device_ingest_api(request):
    """
    Authenticated telemetry ingestion endpoint for hardware GPS devices or authorized staff/driver sessions.
    Device auth uses headers: X-GPS-Device-ID and X-GPS-Device-Key.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST method required.'}, status=405)

    payload = {}
    if request.content_type and 'application/json' in request.content_type:
        try:
            payload = json.loads(request.body.decode('utf-8') or '{}')
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({'error': 'Invalid JSON payload.'}, status=400)
        if not isinstance(payload, dict):
            return JsonResponse({'error': 'JSON object payload required.'}, status=400)
    else:
        payload = request.POST

    device_id = (request.headers.get('X-GPS-Device-ID') or payload.get('device_id') or '').strip()
    device_key = (request.headers.get('X-GPS-Device-Key') or '').strip()

    tracker = None
    vehicle = None
    trip = None
    actor = None
    source = TripLocationLog.Source.API

    if device_id and device_key:
        tracker = VehicleGPSTracker.objects.filter(device_id=device_id, is_active=True).select_related('vehicle').first()
        if not tracker or not hmac.compare_digest(hash_device_key(device_key), tracker.api_key_hash):
            return JsonResponse({'error': 'Invalid GPS device credentials.'}, status=403)
        vehicle = tracker.vehicle
        trip = vehicle.trips.filter(status__in=Trip.ACTIVE_STATUSES).order_by('-created_at').first()
        source = TripLocationLog.Source.GPS_DEVICE
    elif request.user.is_authenticated:
        actor = request.user
        trip_pk = payload.get('trip_id')
        veh_pk = payload.get('vehicle_id')
        if request.user.is_driver:
            trip = safe_get_by_pk(Trip.objects.filter(driver__user=request.user).select_related('vehicle'), trip_pk)
            if not trip:
                return JsonResponse({'error': 'Authorized trip required for driver updates.'}, status=403)
            vehicle = trip.vehicle
            source = TripLocationLog.Source.DRIVER_PORTAL
        elif request.user.effective_role in OPERATIONS_ROLES:
            if trip_pk:
                trip = safe_get_by_pk(scope_queryset_to_org(Trip.objects.all(), request).select_related('vehicle'), trip_pk)
                if not trip:
                    return JsonResponse({'error': 'Trip not found in your organization.'}, status=404)
                if trip.status in (Trip.Status.COMPLETED, Trip.Status.CANCELLED):
                    return JsonResponse({'error': 'Cannot ingest telemetry for a closed trip.'}, status=400)
                vehicle = trip.vehicle
            elif veh_pk:
                vehicle = safe_get_by_pk(scope_queryset_to_org(Vehicle.objects.all(), request), veh_pk)
                if not vehicle:
                    return JsonResponse({'error': 'Vehicle not found in your organization.'}, status=404)
                trip = vehicle.trips.filter(status__in=Trip.ACTIVE_STATUSES).order_by('-created_at').first()
            else:
                return JsonResponse({'error': 'Provide trip_id or vehicle_id.'}, status=400)
        else:
            return JsonResponse({'error': 'Forbidden.'}, status=403)
    else:
        return JsonResponse({'error': 'Authentication or valid GPS device credentials required.'}, status=401)

    if vehicle and vehicle.status == Vehicle.Status.INACTIVE:
        return JsonResponse({'error': 'Cannot ingest GPS telemetry for an inactive vehicle.'}, status=400)

    lat = parse_decimal(payload.get('latitude'))
    lng = parse_decimal(payload.get('longitude'))
    speed = parse_decimal(payload.get('speed_kmh')) if str(payload.get('speed_kmh', '')).strip() else None
    heading = parse_decimal(payload.get('heading_deg')) if str(payload.get('heading_deg', '')).strip() else None
    odo = parse_int(payload.get('odometer_km')) if str(payload.get('odometer_km', '')).strip() else None
    note = str(payload.get('location_note', '')).strip()

    if lat is None or lng is None or not (-90 <= lat <= 90) or not (-180 <= lng <= 180):
        return JsonResponse({'error': 'Coordinates out of valid GPS range (-90..90, -180..180).'}, status=400)
    if speed is not None and speed < 0:
        return JsonResponse({'error': 'Speed cannot be negative.'}, status=400)
    if odo is not None and odo < 0:
        return JsonResponse({'error': 'Odometer cannot be negative.'}, status=400)

    log = record_gps_location(
        trip=trip,
        vehicle=vehicle,
        latitude=lat,
        longitude=lng,
        speed_kmh=speed,
        heading_deg=heading,
        odometer_km=odo,
        source=source,
        location_note=note,
        user=actor,
    )
    if tracker:
        tracker.last_ping_at = timezone.now()
        tracker.save(update_fields=['last_ping_at'])

    return JsonResponse({
        'ok': True,
        'log_id': log.pk,
        'vehicle': vehicle.registration_number if vehicle else None,
        'trip': trip.trip_id if trip else None,
        'recorded_at': log.recorded_at.isoformat(),
    }, status=201)
