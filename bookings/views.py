import io
import math
import qrcode
from datetime import date
from decimal import Decimal
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from accounts.models import ActivityLog, User
from accounts.permissions import (
    OPERATIONS_ROLES,
    STAFF_ROLES,
    get_org_object_or_404,
    get_target_organization_for_create,
    role_required,
    scope_queryset_to_org,
)
from accounts.utils import log_activity, parse_date_safe, parse_decimal, safe_get_by_pk
from bookings.models import Booking, BookingDocument
from customers.models import Customer
from drivers.models import Driver
from finance.models import Payment, record_customer_payment_atomic
from notifications.models import Notification
from notifications.services import notify_org_staff, notify_user
from organizations.models import Branch, Organization
from vehicles.models import Vehicle


def _haversine_km(lat1, lng1, lat2, lng2):
    """Compute straight-line geodesic distance in km when coordinates are available."""
    if None in (lat1, lng1, lat2, lng2):
        return None
    r = 6371.0
    p1, p2 = math.radians(float(lat1)), math.radians(float(lat2))
    dp = math.radians(float(lat2) - float(lat1))
    dl = math.radians(float(lng2) - float(lng1))
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    a = min(1.0, max(0.0, a))
    return Decimal(str(round(2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 2)))


@role_required(*STAFF_ROLES)
def booking_list(request):
    qs = scope_queryset_to_org(
        Booking.objects.select_related('customer', 'assigned_vehicle', 'assigned_driver', 'organization', 'branch'),
        request,
    )
    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    df_parsed = parse_date_safe(date_from)
    dt_parsed = parse_date_safe(date_to)

    if q:
        qs = qs.filter(
            Q(booking_id__icontains=q)
            | Q(customer__name__icontains=q)
            | Q(pickup_address__icontains=q)
            | Q(delivery_address__icontains=q)
            | Q(material_description__icontains=q)
        )
    if status:
        qs = qs.filter(status=status)
    if df_parsed:
        qs = qs.filter(booking_date__gte=df_parsed)
    if dt_parsed:
        qs = qs.filter(booking_date__lte=dt_parsed)

    paginator = Paginator(qs, 15)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'bookings/booking_list.html', {
        'page_obj': page_obj,
        'status_choices': Booking.Status.choices,
        'q': q,
        'status': status,
        'date_from': date_from,
        'date_to': date_to,
    })


@role_required(*OPERATIONS_ROLES)
def booking_create(request):
    customers = scope_queryset_to_org(Customer.objects.filter(is_active=True), request)
    vehicles = scope_queryset_to_org(Vehicle.objects.filter(status=Vehicle.Status.AVAILABLE), request)
    drivers = scope_queryset_to_org(Driver.objects.filter(status=Driver.Status.AVAILABLE), request)
    branches = scope_queryset_to_org(Branch.objects.filter(is_active=True), request)
    organizations = Organization.objects.filter(is_active=True).order_by('name')
    if not request.user.is_super_admin:
        organizations = organizations.filter(pk=request.user.organization_id)

    if request.method == 'POST':
        org = get_target_organization_for_create(request)
        if request.user.is_super_admin and request.POST.get('organization'):
            org = Organization.objects.filter(pk=request.POST.get('organization'), is_active=True).first() or org
        if not org:
            messages.error(request, 'Please create/select an organization first.')
            return redirect('organizations:list')

        customer_id = request.POST.get('customer')
        customer = safe_get_by_pk(Customer.objects.filter(organization=org), customer_id)
        booking_date = parse_date_safe(request.POST.get('booking_date'), timezone.localdate())
        pickup_address = request.POST.get('pickup_address', '').strip()
        delivery_address = request.POST.get('delivery_address', '').strip()
        pickup_lat = parse_decimal(request.POST.get('pickup_lat')) if request.POST.get('pickup_lat', '').strip() else None
        pickup_lng = parse_decimal(request.POST.get('pickup_lng')) if request.POST.get('pickup_lng', '').strip() else None
        delivery_lat = parse_decimal(request.POST.get('delivery_lat')) if request.POST.get('delivery_lat', '').strip() else None
        delivery_lng = parse_decimal(request.POST.get('delivery_lng')) if request.POST.get('delivery_lng', '').strip() else None
        est_dist = parse_decimal(request.POST.get('estimated_distance_km')) if request.POST.get('estimated_distance_km', '').strip() else None
        if est_dist is None and None not in (pickup_lat, pickup_lng, delivery_lat, delivery_lng):
            est_dist = _haversine_km(pickup_lat, pickup_lng, delivery_lat, delivery_lng)

        material_description = request.POST.get('material_description', '').strip()
        weight = parse_decimal(request.POST.get('weight'), '0.00')
        weight_unit = request.POST.get('weight_unit', Booking.WeightUnit.TONS)
        quantity = parse_decimal(request.POST.get('quantity'), '1.00')
        transport_charges = parse_decimal(request.POST.get('transport_charges'), '0.00')
        loading_charges = parse_decimal(request.POST.get('loading_charges'), '0.00')
        unloading_charges = parse_decimal(request.POST.get('unloading_charges'), '0.00')
        other_charges = parse_decimal(request.POST.get('other_charges'), '0.00')
        advance_amount = parse_decimal(request.POST.get('advance_amount'), '0.00')
        expected_delivery_date = parse_date_safe(request.POST.get('expected_delivery_date'))
        special_instructions = request.POST.get('special_instructions', '').strip()
        branch_id = request.POST.get('branch', '').strip()
        branch = Branch.objects.filter(pk=branch_id, organization=org).first() if branch_id else None

        vehicle_id = request.POST.get('assigned_vehicle', '').strip()
        driver_id = request.POST.get('assigned_driver', '').strip()
        vehicle = Vehicle.objects.filter(pk=vehicle_id, organization=org).first() if vehicle_id else None
        driver = Driver.objects.filter(pk=driver_id, organization=org).first() if driver_id else None

        errors = []
        if not customer:
            errors.append('Please select a valid customer from this organization.')
        if not pickup_address or not delivery_address or not material_description:
            errors.append('Pickup address, delivery address, and material description are required.')
        for val, label in [
            (weight, 'Weight'),
            (quantity, 'Quantity'),
            (transport_charges, 'Transport charges'),
            (loading_charges, 'Loading charges'),
            (unloading_charges, 'Unloading charges'),
            (other_charges, 'Other charges'),
            (advance_amount, 'Advance amount'),
        ]:
            if val is None or val < 0:
                errors.append(f'{label} must be a valid non-negative amount.')
        if vehicle and not vehicle.is_available_for_trip:
            errors.append(f'Vehicle {vehicle.registration_number} is currently {vehicle.get_status_display()} and cannot be assigned.')
        if driver and not driver.is_available_for_trip:
            errors.append(f'Driver {driver.full_name} is currently {driver.get_status_display()} and cannot be assigned.')

        if errors:
            for e in errors:
                messages.error(request, e)
        else:
            status = request.POST.get('status', Booking.Status.CONFIRMED)
            if vehicle and status in (Booking.Status.PENDING, Booking.Status.CONFIRMED):
                status = Booking.Status.VEHICLE_ASSIGNED

            with transaction.atomic():
                booking = Booking.objects.create(
                    organization=org,
                    branch=branch,
                    customer=customer,
                    booking_date=booking_date,
                    pickup_address=pickup_address,
                    pickup_lat=pickup_lat,
                    pickup_lng=pickup_lng,
                    delivery_address=delivery_address,
                    delivery_lat=delivery_lat,
                    delivery_lng=delivery_lng,
                    estimated_distance_km=est_dist,
                    material_description=material_description,
                    weight=weight,
                    weight_unit=weight_unit,
                    quantity=quantity,
                    transport_charges=transport_charges,
                    loading_charges=loading_charges,
                    unloading_charges=unloading_charges,
                    other_charges=other_charges,
                    advance_amount=advance_amount,
                    expected_delivery_date=expected_delivery_date,
                    assigned_vehicle=vehicle,
                    assigned_driver=driver,
                    status=status,
                    special_instructions=special_instructions,
                    created_by=request.user,
                )
                if advance_amount > Decimal('0.00'):
                    record_customer_payment_atomic(
                        booking=booking,
                        customer=customer,
                        organization=org,
                        branch=branch,
                        amount=advance_amount,
                        payment_date=date.fromisoformat(booking_date) if isinstance(booking_date, str) else booking_date,
                        payment_method=request.POST.get('advance_payment_method', Payment.PaymentMethod.CASH),
                        payment_category=Payment.Category.ADVANCE,
                        notes=f'Advance received on booking {booking.booking_id}',
                        user=request.user,
                        booking_initial_advance_included=True,
                    )
                log_activity(request, ActivityLog.Action.CREATE, 'bookings', f'Created booking {booking.booking_id}', obj=booking)
                if customer.user:
                    notify_user(
                        customer.user,
                        f'Booking Created: {booking.booking_id}',
                        f'Your transport booking {booking.booking_id} ({pickup_address} -> {delivery_address}) is {booking.get_status_display()}.',
                        category=Notification.Category.BOOKING,
                        link=f'/customer-portal/bookings/{booking.pk}/',
                        organization=org,
                        send_email=True,
                        email_context={
                            'details': [
                                ('Booking ID', booking.booking_id),
                                ('Route', f'{pickup_address} -> {delivery_address}'),
                                ('Status', booking.get_status_display()),
                                ('Total Charge', f'Rs.{booking.total_charges}'),
                            ],
                        },
                    )
            messages.success(request, f'Booking "{booking.booking_id}" created successfully.')
            return redirect('bookings:detail', pk=booking.pk)

    return render(request, 'bookings/booking_form.html', {
        'mode': 'create',
        'customers': customers,
        'vehicles': vehicles,
        'drivers': drivers,
        'branches': branches,
        'organizations': organizations,
        'status_choices': [
            (Booking.Status.PENDING, 'Pending'),
            (Booking.Status.CONFIRMED, 'Confirmed'),
            (Booking.Status.VEHICLE_ASSIGNED, 'Vehicle Assigned'),
        ],
        'weight_units': Booking.WeightUnit.choices,
        'payment_methods': Payment.PaymentMethod.choices,
        'today': timezone.localdate().isoformat(),
    })


@role_required(*STAFF_ROLES)
def booking_detail(request, pk):
    booking = get_org_object_or_404(
        Booking.objects.select_related('customer', 'assigned_vehicle', 'assigned_driver', 'requested_vehicle', 'organization', 'branch'),
        request,
        pk=pk,
    )
    trips = booking.trips.select_related('vehicle', 'driver').order_by('-created_at')
    invoices = booking.invoices.order_by('-invoice_date')
    payments = booking.payments.order_by('-payment_date')
    change_requests = booking.change_requests.order_by('-created_at')
    documents = booking.documents.order_by('-created_at')
    available_vehicles = Vehicle.objects.filter(
        organization=booking.organization,
        status=Vehicle.Status.AVAILABLE,
    )
    available_drivers = Driver.objects.filter(
        organization=booking.organization,
        status=Driver.Status.AVAILABLE,
    )
    return render(request, 'bookings/booking_detail.html', {
        'booking': booking,
        'trips': trips,
        'invoices': invoices,
        'payments': payments,
        'change_requests': change_requests,
        'documents': documents,
        'doc_type_choices': BookingDocument.DocType.choices,
        'available_vehicles': available_vehicles,
        'available_drivers': available_drivers,
    })


@role_required(*OPERATIONS_ROLES)
def booking_edit(request, pk):
    booking = get_org_object_or_404(Booking, request, pk=pk)
    customers = Customer.objects.filter(organization=booking.organization, is_active=True)
    vehicles = Vehicle.objects.filter(organization=booking.organization).filter(
        Q(status=Vehicle.Status.AVAILABLE) | Q(pk=booking.assigned_vehicle_id)
    )
    drivers = Driver.objects.filter(organization=booking.organization).filter(
        Q(status=Driver.Status.AVAILABLE) | Q(pk=booking.assigned_driver_id)
    )
    branches = Branch.objects.filter(organization=booking.organization, is_active=True)

    if request.method == 'POST':
        customer = safe_get_by_pk(Customer.objects.filter(organization=booking.organization), request.POST.get('customer'))
        pickup_address = request.POST.get('pickup_address', '').strip()
        delivery_address = request.POST.get('delivery_address', '').strip()
        material_description = request.POST.get('material_description', '').strip()
        weight = parse_decimal(request.POST.get('weight'), '0.00')
        quantity = parse_decimal(request.POST.get('quantity'), '1.00')
        transport_charges = parse_decimal(request.POST.get('transport_charges'), '0.00')
        loading_charges = parse_decimal(request.POST.get('loading_charges'), '0.00')
        unloading_charges = parse_decimal(request.POST.get('unloading_charges'), '0.00')
        other_charges = parse_decimal(request.POST.get('other_charges'), '0.00')
        vehicle_id = request.POST.get('assigned_vehicle', '').strip()
        driver_id = request.POST.get('assigned_driver', '').strip()

        vehicle = Vehicle.objects.filter(pk=vehicle_id, organization=booking.organization).first() if vehicle_id else None
        driver = Driver.objects.filter(pk=driver_id, organization=booking.organization).first() if driver_id else None

        if not customer or not pickup_address or not delivery_address or not material_description:
            messages.error(request, 'Customer, pickup, delivery, and material description are required.')
        elif any(v is None or v < 0 for v in (weight, quantity, transport_charges, loading_charges, unloading_charges, other_charges)):
            messages.error(request, 'Numeric fields must be valid non-negative numbers.')
        elif vehicle and vehicle.pk != booking.assigned_vehicle_id and not vehicle.is_available_for_trip:
            messages.error(request, f'Vehicle {vehicle.registration_number} is not available.')
        elif driver and driver.pk != booking.assigned_driver_id and not driver.is_available_for_trip:
            messages.error(request, f'Driver {driver.full_name} is not available.')
        else:
            booking.customer = customer
            booking.booking_date = parse_date_safe(request.POST.get('booking_date'), booking.booking_date)
            booking.pickup_address = pickup_address
            booking.delivery_address = delivery_address
            booking.pickup_lat = parse_decimal(request.POST.get('pickup_lat')) if request.POST.get('pickup_lat', '').strip() else None
            booking.pickup_lng = parse_decimal(request.POST.get('pickup_lng')) if request.POST.get('pickup_lng', '').strip() else None
            booking.delivery_lat = parse_decimal(request.POST.get('delivery_lat')) if request.POST.get('delivery_lat', '').strip() else None
            booking.delivery_lng = parse_decimal(request.POST.get('delivery_lng')) if request.POST.get('delivery_lng', '').strip() else None
            est = request.POST.get('estimated_distance_km', '').strip()
            booking.estimated_distance_km = parse_decimal(est) if est else _haversine_km(booking.pickup_lat, booking.pickup_lng, booking.delivery_lat, booking.delivery_lng)
            booking.material_description = material_description
            booking.weight = weight
            booking.weight_unit = request.POST.get('weight_unit', booking.weight_unit)
            booking.quantity = quantity
            booking.transport_charges = transport_charges
            booking.loading_charges = loading_charges
            booking.unloading_charges = unloading_charges
            booking.other_charges = other_charges
            booking.expected_delivery_date = parse_date_safe(request.POST.get('expected_delivery_date'))
            booking.assigned_vehicle = vehicle
            booking.assigned_driver = driver
            booking.special_instructions = request.POST.get('special_instructions', '').strip()
            branch_id = request.POST.get('branch', '').strip()
            booking.branch = Branch.objects.filter(pk=branch_id, organization=booking.organization).first() if branch_id else None
            if vehicle and booking.status in (Booking.Status.PENDING, Booking.Status.CONFIRMED):
                booking.status = Booking.Status.VEHICLE_ASSIGNED
            booking.save()
            log_activity(request, ActivityLog.Action.UPDATE, 'bookings', f'Updated booking {booking.booking_id}', obj=booking)
            messages.success(request, f'Booking "{booking.booking_id}" updated.')
            return redirect('bookings:detail', pk=booking.pk)

    return render(request, 'bookings/booking_form.html', {
        'mode': 'edit',
        'booking': booking,
        'customers': customers,
        'vehicles': vehicles,
        'drivers': drivers,
        'branches': branches,
        'weight_units': Booking.WeightUnit.choices,
        'today': timezone.localdate().isoformat(),
    })


@role_required(*OPERATIONS_ROLES)
def booking_confirm(request, pk):
    if request.method != 'POST':
        return redirect('bookings:detail', pk=pk)
    booking = get_org_object_or_404(Booking, request, pk=pk)
    if booking.status in (Booking.Status.CANCELLED, Booking.Status.IN_TRANSIT, Booking.Status.DELIVERED):
        messages.error(request, f'Bookings in "{booking.get_status_display()}" state cannot be reverted to Confirmed.')
        return redirect('bookings:detail', pk=booking.pk)
    booking.status = Booking.Status.VEHICLE_ASSIGNED if booking.assigned_vehicle else Booking.Status.CONFIRMED
    booking.save()
    log_activity(request, ActivityLog.Action.STATUS_CHANGE, 'bookings', f'Confirmed booking {booking.booking_id}', obj=booking)
    if booking.customer.user:
        notify_user(
            booking.customer.user,
            f'Booking Confirmed: {booking.booking_id}',
            f'Your booking {booking.booking_id} has been confirmed.',
            category=Notification.Category.BOOKING,
            link=f'/customer-portal/bookings/{booking.pk}/',
            organization=booking.organization,
            send_email=True,
            email_context={
                'details': [
                    ('Booking ID', booking.booking_id),
                    ('Status', booking.get_status_display()),
                    ('Route', f'{booking.pickup_address} -> {booking.delivery_address}'),
                ],
            },
        )
    messages.success(request, f'Booking "{booking.booking_id}" confirmed.')
    return redirect('bookings:detail', pk=booking.pk)


@role_required(*OPERATIONS_ROLES)
def booking_assign(request, pk):
    if request.method != 'POST':
        return redirect('bookings:detail', pk=pk)
    booking = get_org_object_or_404(Booking, request, pk=pk)
    if booking.status in (Booking.Status.IN_TRANSIT, Booking.Status.DELIVERED, Booking.Status.CANCELLED):
        messages.error(request, 'Cannot assign vehicle/driver to an in-transit, delivered, or cancelled booking.')
        return redirect('bookings:detail', pk=booking.pk)

    vehicle = safe_get_by_pk(Vehicle.objects.all(), request.POST.get('assigned_vehicle'), organization=booking.organization)
    driver = safe_get_by_pk(Driver.objects.all(), request.POST.get('assigned_driver'), organization=booking.organization)

    if not vehicle or not driver:
        messages.error(request, 'Select both an available vehicle and an available driver.')
        return redirect('bookings:detail', pk=booking.pk)
    from trips.models import Trip
    from trips.services import check_vehicle_and_driver_conflict
    own_trip = booking.trips.filter(status__in=Trip.ACTIVE_STATUSES).first()
    conflict_err = check_vehicle_and_driver_conflict(vehicle, driver, exclude_trip_pk=own_trip.pk if own_trip else None)
    if conflict_err:
        messages.error(request, conflict_err)
        return redirect('bookings:detail', pk=booking.pk)

    booking.assigned_vehicle = vehicle
    booking.assigned_driver = driver
    if booking.status in (Booking.Status.PENDING, Booking.Status.CONFIRMED):
        booking.status = Booking.Status.VEHICLE_ASSIGNED
    booking.save()

    log_activity(
        request,
        ActivityLog.Action.UPDATE,
        'bookings',
        f'Assigned {vehicle.registration_number} & {driver.full_name} to {booking.booking_id}',
        obj=booking,
    )
    if driver.user:
        notify_user(
            driver.user,
            f'Assigned to Booking {booking.booking_id}',
            f'You and vehicle {vehicle.registration_number} have been assigned to booking {booking.booking_id}.',
            category=Notification.Category.BOOKING,
            link='/driver-portal/',
            organization=booking.organization,
            send_email=True,
        )
    if booking.customer.user:
        notify_user(
            booking.customer.user,
            f'Vehicle Assigned: {booking.booking_id}',
            f'Vehicle {vehicle.registration_number} has been assigned for your booking {booking.booking_id}.',
            category=Notification.Category.BOOKING,
            link=f'/customer-portal/bookings/{booking.pk}/',
            organization=booking.organization,
            send_email=True,
        )
    messages.success(request, f'Vehicle {vehicle.registration_number} and driver {driver.full_name} assigned.')
    return redirect('bookings:detail', pk=booking.pk)


@role_required(*OPERATIONS_ROLES)
def booking_cancel(request, pk):
    if request.method != 'POST':
        return redirect('bookings:detail', pk=pk)
    booking = get_org_object_or_404(Booking, request, pk=pk)
    if booking.status in (Booking.Status.DELIVERED, Booking.Status.CANCELLED):
        messages.error(request, 'Delivered or already cancelled bookings cannot be cancelled.')
        return redirect('bookings:detail', pk=booking.pk)
    if booking.trips.exclude(status='cancelled').exists():
        messages.error(request, 'Cancel active trips before cancelling this booking.')
        return redirect('bookings:detail', pk=booking.pk)
    booking.status = Booking.Status.CANCELLED
    booking.cancellation_reason = request.POST.get('cancellation_reason', '').strip()
    booking.save()
    log_activity(request, ActivityLog.Action.STATUS_CHANGE, 'bookings', f'Cancelled booking {booking.booking_id}', obj=booking)
    if booking.customer.user:
        notify_user(
            booking.customer.user,
            f'Booking Cancelled: {booking.booking_id}',
            f'Your booking {booking.booking_id} was cancelled.' + (f' Reason: {booking.cancellation_reason}' if booking.cancellation_reason else ''),
            category=Notification.Category.BOOKING,
            link=f'/customer-portal/bookings/{booking.pk}/',
            organization=booking.organization,
            send_email=True,
        )
    messages.warning(request, f'Booking "{booking.booking_id}" has been cancelled.')
    return redirect('bookings:detail', pk=booking.pk)


@login_required
def booking_qr_code(request, pk):
    """Generate a scannable QR code PNG for authorized staff or the owning customer."""
    if request.user.is_customer:
        booking = get_object_or_404(Booking, pk=pk, customer__user=request.user)
    elif request.user.effective_role in STAFF_ROLES:
        booking = get_org_object_or_404(Booking, request, pk=pk)
    else:
        raise PermissionDenied('You do not have permission to access this booking QR code.')
    track_url = request.build_absolute_uri(reverse('bookings:track', args=[booking.tracking_token]))
    qr = qrcode.QRCode(version=1, box_size=6, border=2)
    qr.add_data(track_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color='#0d3b66', back_color='white')
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return HttpResponse(buf.getvalue(), content_type='image/png')


def booking_track_public(request, token):
    """Public/QR shipment tracking page showing real booking, trip, and GPS status (no fake data)."""
    import json
    from trips.services import compute_gps_freshness

    booking = get_object_or_404(
        Booking.objects.select_related('organization', 'assigned_vehicle', 'assigned_driver'),
        tracking_token=token,
    )
    trips = booking.trips.select_related('vehicle', 'driver').prefetch_related('location_logs').order_by('-created_at')
    latest_log = None
    gps_points = []
    for t in trips:
        logs = list(t.location_logs.order_by('-recorded_at')[:50])
        if logs and not latest_log:
            latest_log = logs[0]
        for pt in reversed(logs):
            gps_points.append({
                'lat': float(pt.latitude),
                'lng': float(pt.longitude),
                'note': pt.location_note,
                'recorded_at': pt.recorded_at.strftime('%Y-%m-%d %H:%M'),
            })
    freshness = compute_gps_freshness(latest_log.recorded_at if latest_log else None)
    return render(request, 'bookings/track_public.html', {
        'booking': booking,
        'trips': trips,
        'latest_log': latest_log,
        'freshness': freshness,
        'gps_points_json': json.dumps(gps_points),
    })
