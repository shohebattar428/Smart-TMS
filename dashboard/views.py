import json
from datetime import date, timedelta
from decimal import Decimal
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from accounts.models import ActivityLog, User
from accounts.permissions import STAFF_ROLES, get_active_organization, requires_email_verification, role_required, scope_queryset_to_org
from accounts.utils import (
    ALLOWED_DOCUMENT_EXTENSIONS,
    log_activity,
    parse_date_safe,
    parse_decimal,
    parse_int,
    safe_get_by_pk,
    validate_uploaded_file,
)
from bookings.models import Booking, CustomerFeedback
from customers.models import Customer
from drivers.models import Driver
from expenses.models import Expense, sync_fuel_expense
from finance.models import Invoice, Payment, RazorpayTransaction
from finance.pdf_utils import build_invoice_pdf, build_payment_receipt_pdf
from finance.razorpay_service import is_razorpay_configured
from fuel.models import FuelEntry
from maintenance.models import MaintenanceRecord
from notifications.models import Notification
from notifications.services import notify_org_staff
from trips.models import Trip
from trips.services import complete_trip_atomic, compute_gps_freshness, start_trip_atomic
from vehicles.models import Vehicle


def _month_series(months_back=6):
    today = timezone.localdate()
    result = []
    y, m = today.year, today.month
    for _ in range(months_back):
        result.append((y, m))
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    result.reverse()
    return result


@login_required
def home(request):
    user = request.user
    if user.is_driver:
        return redirect('dashboard:driver_portal')
    if user.is_customer:
        return redirect('dashboard:customer_portal')
    if user.effective_role not in STAFF_ROLES:
        raise PermissionDenied('Unsupported role.')

    today = date.today()
    cutoff_30 = today + timedelta(days=30)

    vehicles_qs = scope_queryset_to_org(Vehicle.objects.all(), request)
    drivers_qs = scope_queryset_to_org(Driver.objects.all(), request)
    customers_qs = scope_queryset_to_org(Customer.objects.all(), request)
    bookings_qs = scope_queryset_to_org(Booking.objects.all(), request)
    trips_qs = scope_queryset_to_org(Trip.objects.all(), request)
    invoices_qs = scope_queryset_to_org(Invoice.objects.exclude(status=Invoice.Status.CANCELLED), request)
    expenses_qs = scope_queryset_to_org(Expense.objects.all(), request)
    payments_qs = scope_queryset_to_org(
        Payment.objects.filter(party_type=Payment.PartyType.CUSTOMER, status=Payment.Status.COMPLETED).exclude(
            payment_category=Payment.Category.REFUND
        ),
        request,
    )
    maint_qs = scope_queryset_to_org(MaintenanceRecord.objects.select_related('vehicle'), request)

    total_vehicles = vehicles_qs.count()
    available_vehicles = vehicles_qs.filter(status=Vehicle.Status.AVAILABLE).count()
    vehicles_on_trip = vehicles_qs.filter(status=Vehicle.Status.ON_TRIP).count()
    vehicles_maintenance = vehicles_qs.filter(status=Vehicle.Status.MAINTENANCE).count()

    total_drivers = drivers_qs.count()
    total_customers = customers_qs.count()
    total_bookings = bookings_qs.count()
    pending_bookings = bookings_qs.filter(status=Booking.Status.PENDING).count()
    active_trips = trips_qs.filter(status__in=Trip.ACTIVE_STATUSES).count()
    completed_trips = trips_qs.filter(status=Trip.Status.COMPLETED).count()
    pending_deliveries = bookings_qs.filter(
        status__in=[Booking.Status.CONFIRMED, Booking.Status.VEHICLE_ASSIGNED, Booking.Status.IN_TRANSIT]
    ).count()

    total_revenue = invoices_qs.aggregate(total=Sum('total_amount'))['total'] or Decimal('0.00')
    total_collected = payments_qs.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    pending_receivables = invoices_qs.aggregate(total=Sum('pending_amount'))['total'] or Decimal('0.00')
    total_expenses = expenses_qs.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    net_profit = total_revenue - total_expenses

    # Monthly chart series (last 6 months)
    month_labels = []
    monthly_income = []
    monthly_expense = []
    monthly_profit = []
    for y, m in _month_series(6):
        month_labels.append(date(y, m, 1).strftime('%b %Y'))
        inc = invoices_qs.filter(invoice_date__year=y, invoice_date__month=m).aggregate(
            total=Sum('total_amount')
        )['total'] or Decimal('0.00')
        exp = expenses_qs.filter(expense_date__year=y, expense_date__month=m).aggregate(
            total=Sum('amount')
        )['total'] or Decimal('0.00')
        monthly_income.append(float(inc))
        monthly_expense.append(float(exp))
        monthly_profit.append(float(inc - exp))

    # Expense by category for doughnut chart
    cat_breakdown = expenses_qs.values('category').annotate(total=Sum('amount')).order_by('-total')
    cat_dict = dict(Expense.Category.choices)
    exp_cat_labels = [cat_dict.get(row['category'], row['category']) for row in cat_breakdown]
    exp_cat_values = [float(row['total'] or 0) for row in cat_breakdown]

    # Vehicle-wise Trip, Income, Expense, Pending & Net Profit summary (PDF Page 6 objective)
    vehicle_summary = []
    for v in vehicles_qs[:15]:
        v_trips = v.trips.exclude(status=Trip.Status.CANCELLED)
        v_trip_count = v_trips.count()
        v_income = sum((t.trip_income for t in v_trips), Decimal('0.00'))
        v_exp = v.expenses.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        v_pending = invoices_qs.filter(booking__trips__vehicle=v).distinct().aggregate(
            total=Sum('pending_amount')
        )['total'] or Decimal('0.00')
        vehicle_summary.append({
            'vehicle': v,
            'trips': v_trip_count,
            'income': v_income,
            'expense': v_exp,
            'pending': v_pending,
            'profit': v_income - v_exp,
        })

    # Upcoming document expiries & maintenance reminders
    doc_alerts = []
    for v in vehicles_qs.exclude(status=Vehicle.Status.INACTIVE):
        for alert in v.get_expiring_documents(within_days=30):
            doc_alerts.append({
                'entity': v.registration_number,
                'entity_type': 'Vehicle',
                'document': alert['document'],
                'expiry_date': alert['expiry_date'],
                'is_expired': alert['is_expired'],
                'url': f'/vehicles/{v.pk}/',
            })
    for d in drivers_qs.filter(licence_expiry__isnull=False, licence_expiry__lte=cutoff_30).exclude(status=Driver.Status.INACTIVE):
        doc_alerts.append({
            'entity': d.full_name,
            'entity_type': 'Driver',
            'document': 'Driving Licence',
            'expiry_date': d.licence_expiry,
            'is_expired': d.licence_expiry < today,
            'url': f'/drivers/{d.pk}/',
        })
    doc_alerts.sort(key=lambda x: x['expiry_date'])

    maint_reminders = maint_qs.filter(
        next_service_date__isnull=False,
        next_service_date__lte=cutoff_30,
    ).order_by('next_service_date')[:10]

    recent_bookings = bookings_qs.select_related('customer', 'assigned_vehicle').order_by('-created_at')[:6]
    recent_trips = trips_qs.select_related('vehicle', 'driver', 'booking').order_by('-created_at')[:6]
    pending_invoices = invoices_qs.filter(pending_amount__gt=0).select_related('customer').order_by('due_date', '-invoice_date')[:6]

    return render(request, 'dashboard/admin_dashboard.html', {
        'total_vehicles': total_vehicles,
        'available_vehicles': available_vehicles,
        'vehicles_on_trip': vehicles_on_trip,
        'vehicles_maintenance': vehicles_maintenance,
        'total_drivers': total_drivers,
        'total_customers': total_customers,
        'total_bookings': total_bookings,
        'pending_bookings': pending_bookings,
        'active_trips': active_trips,
        'completed_trips': completed_trips,
        'pending_deliveries': pending_deliveries,
        'total_revenue': total_revenue,
        'total_collected': total_collected,
        'pending_receivables': pending_receivables,
        'total_expenses': total_expenses,
        'net_profit': net_profit,
        'month_labels_json': json.dumps(month_labels),
        'monthly_income_json': json.dumps(monthly_income),
        'monthly_expense_json': json.dumps(monthly_expense),
        'monthly_profit_json': json.dumps(monthly_profit),
        'exp_cat_labels_json': json.dumps(exp_cat_labels),
        'exp_cat_values_json': json.dumps(exp_cat_values),
        'vehicle_summary': vehicle_summary,
        'doc_alerts': doc_alerts[:12],
        'maint_reminders': maint_reminders,
        'recent_bookings': recent_bookings,
        'recent_trips': recent_trips,
        'pending_invoices': pending_invoices,
    })


# ==================== DRIVER PORTAL ====================

def _get_driver_for_user(user):
    return Driver.objects.filter(user=user).select_related('organization', 'branch').first()


@role_required(User.Role.DRIVER)
def driver_portal(request):
    driver = _get_driver_for_user(request.user)
    if not driver:
        return render(request, 'dashboard/driver_portal.html', {'driver': None})

    assigned_trips = Trip.objects.filter(driver=driver).select_related('booking', 'booking__customer', 'vehicle').order_by('-created_at')
    active_trips = assigned_trips.filter(status__in=Trip.ACTIVE_STATUSES)
    completed_trips = assigned_trips.filter(status=Trip.Status.COMPLETED)
    total_km = completed_trips.aggregate(total=Sum('total_distance'))['total'] or 0
    total_paid = driver.payments.filter(status=Payment.Status.COMPLETED).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    recent_payments = driver.payments.order_by('-payment_date')[:6]
    salary_records = driver.salary_records.order_by('-year', '-month')[:6]

    return render(request, 'dashboard/driver_portal.html', {
        'driver': driver,
        'active_trips': active_trips,
        'completed_count': completed_trips.count(),
        'total_km': total_km,
        'total_paid': total_paid,
        'recent_payments': recent_payments,
        'salary_records': salary_records,
        'trip_history': assigned_trips[:12],
    })


@role_required(User.Role.DRIVER)
def driver_trip_detail(request, pk):
    driver = _get_driver_for_user(request.user)
    if not driver:
        raise PermissionDenied('No driver profile linked to this account.')
    trip = get_object_or_404(
        Trip.objects.select_related('booking', 'booking__customer', 'vehicle', 'driver', 'organization'),
        pk=pk,
        driver=driver,
    )

    if request.method == 'POST':
        action = request.POST.get('action', '').strip()
        if action == 'start':
            skm = parse_int(request.POST.get('starting_km')) if request.POST.get('starting_km', '').strip() else None
            try:
                start_trip_atomic(trip, starting_km=skm, user=request.user, request=request)
                messages.success(request, f'Trip {trip.trip_id} started!')
            except ValueError as exc:
                messages.error(request, str(exc))
            return redirect('dashboard:driver_trip_detail', pk=trip.pk)

        elif action == 'update_status':
            new_status = request.POST.get('status', '').strip()
            if new_status in (Trip.Status.IN_TRANSIT, Trip.Status.LOADING, Trip.Status.UNLOADING) and trip.status not in (Trip.Status.COMPLETED, Trip.Status.CANCELLED):
                if trip.status == Trip.Status.SCHEDULED:
                    try:
                        trip = start_trip_atomic(trip, user=request.user, request=request)
                    except ValueError as exc:
                        messages.error(request, str(exc))
                        return redirect('dashboard:driver_trip_detail', pk=trip.pk)
                if new_status != Trip.Status.IN_TRANSIT or request.POST.get('loading_details', '').strip() or request.POST.get('unloading_details', '').strip():
                    trip.status = new_status
                    if request.POST.get('loading_details', '').strip():
                        trip.loading_details = request.POST.get('loading_details', '').strip()
                    if request.POST.get('unloading_details', '').strip():
                        trip.unloading_details = request.POST.get('unloading_details', '').strip()
                    trip.save()
                log_activity(request, ActivityLog.Action.STATUS_CHANGE, 'driver_portal', f'Driver updated trip {trip.trip_id} -> {trip.get_status_display()}', obj=trip)
                messages.success(request, f'Trip status updated to {trip.get_status_display()}.')
            else:
                messages.error(request, 'Invalid status transition.')
            return redirect('dashboard:driver_trip_detail', pk=trip.pk)

        elif action == 'complete':
            ending_km = parse_int(request.POST.get('ending_km'))
            unloading_details = request.POST.get('unloading_details', '').strip()
            delivery_proof = request.FILES.get('delivery_proof')
            signature_data = request.POST.get('signature_data', '').strip()
            confirmed_by_name = request.POST.get('confirmed_by_name', '').strip()
            try:
                trip = complete_trip_atomic(
                    trip,
                    ending_km=ending_km,
                    unloading_details=unloading_details,
                    delivery_proof=delivery_proof,
                    signature_data_url=signature_data,
                    confirmed_by_name=confirmed_by_name,
                    user=request.user,
                    request=request,
                )
                messages.success(request, f'Trip {trip.trip_id} completed! Distance: {trip.total_distance} km.')
            except ValueError as exc:
                messages.error(request, str(exc))
            return redirect('dashboard:driver_trip_detail', pk=trip.pk)

        elif action == 'add_fuel':
            if trip.status in (Trip.Status.COMPLETED, Trip.Status.CANCELLED):
                messages.error(request, 'Cannot add fuel entries to a completed or cancelled trip.')
                return redirect('dashboard:driver_trip_detail', pk=trip.pk)
            qty = parse_decimal(request.POST.get('quantity_litres'))
            rate = parse_decimal(request.POST.get('rate_per_litre'))
            station = request.POST.get('fuel_station', '').strip()
            odo_raw = request.POST.get('odometer_reading', '').strip()
            odo = parse_int(odo_raw) if odo_raw else None
            fuel_type = request.POST.get('fuel_type', FuelEntry.FuelType.DIESEL).strip()
            if fuel_type not in FuelEntry.FuelType.values:
                fuel_type = FuelEntry.FuelType.DIESEL
            receipt = request.FILES.get('receipt')
            ok_file, err_file = validate_uploaded_file(receipt, ALLOWED_DOCUMENT_EXTENSIONS)
            if qty is None or qty <= 0 or rate is None or rate <= 0:
                messages.error(request, 'Enter valid fuel litres and rate.')
            elif odo_raw and (odo is None or odo < 0):
                messages.error(request, 'Enter a valid non-negative odometer reading.')
            elif not ok_file:
                messages.error(request, err_file)
            else:
                with transaction.atomic():
                    entry = FuelEntry.objects.create(
                        organization=trip.organization,
                        branch=trip.branch,
                        vehicle=trip.vehicle,
                        trip=trip,
                        driver=driver,
                        fuel_date=timezone.localdate(),
                        fuel_type=fuel_type,
                        quantity_litres=qty,
                        rate_per_litre=rate,
                        fuel_station=station,
                        odometer_reading=odo,
                        receipt=receipt,
                        created_by=request.user,
                    )
                    sync_fuel_expense(entry, user=request.user)
                    if odo and odo > trip.vehicle.current_odometer:
                        trip.vehicle.current_odometer = odo
                        trip.vehicle.save(update_fields=['current_odometer', 'updated_at'])
                        from maintenance.predictor import evaluate_and_notify_vehicle
                        evaluate_and_notify_vehicle(trip.vehicle)
                    log_activity(request, ActivityLog.Action.CREATE, 'driver_portal', f'Driver added fuel bill Rs.{entry.total_cost}', obj=entry)
                messages.success(request, f'Fuel bill added (Rs.{entry.total_cost}).')
            return redirect('dashboard:driver_trip_detail', pk=trip.pk)

        elif action == 'add_expense':
            if trip.status in (Trip.Status.COMPLETED, Trip.Status.CANCELLED):
                messages.error(request, 'Cannot add expenses to a completed or cancelled trip.')
                return redirect('dashboard:driver_trip_detail', pk=trip.pk)
            category = request.POST.get('category', Expense.Category.TOLL).strip()
            if category not in Expense.Category.values or category == Expense.Category.DIESEL:
                category = Expense.Category.OTHER
            amount = parse_decimal(request.POST.get('amount'))
            desc = request.POST.get('description', '').strip()
            receipt = request.FILES.get('receipt')
            ok_file, err_file = validate_uploaded_file(receipt, ALLOWED_DOCUMENT_EXTENSIONS)
            if amount is None or amount <= 0:
                messages.error(request, 'Expense amount must be greater than zero.')
            elif not ok_file:
                messages.error(request, err_file)
            else:
                exp = Expense.objects.create(
                    organization=trip.organization,
                    branch=trip.branch,
                    category=category,
                    vehicle=trip.vehicle,
                    trip=trip,
                    amount=amount,
                    expense_date=timezone.localdate(),
                    description=desc or f'Driver trip expense by {driver.full_name}',
                    payment_method=Expense.PaymentMethod.CASH,
                    receipt=receipt,
                    created_by=request.user,
                )
                log_activity(request, ActivityLog.Action.CREATE, 'driver_portal', f'Driver submitted expense Rs.{amount}', obj=exp)
                messages.success(request, f'Trip expense recorded (Rs.{amount}).')
            return redirect('dashboard:driver_trip_detail', pk=trip.pk)

    return render(request, 'dashboard/driver_trip_detail.html', {
        'driver': driver,
        'trip': trip,
        'expenses': trip.expenses.order_by('-expense_date'),
        'fuel_entries': trip.fuel_entries.order_by('-fuel_date'),
        'location_logs': trip.location_logs.all()[:15],
        'expense_categories': [
            (Expense.Category.TOLL, 'Toll'),
            (Expense.Category.FASTAG, 'FASTag'),
            (Expense.Category.DRIVER_PAYMENT, 'Driver Allowance / Food'),
            (Expense.Category.LOADING, 'Loading'),
            (Expense.Category.UNLOADING, 'Unloading'),
            (Expense.Category.PARKING, 'Parking'),
            (Expense.Category.OTHER, 'Other'),
        ],
    })


@role_required(User.Role.DRIVER)
def driver_payments_view(request):
    driver = _get_driver_for_user(request.user)
    if not driver:
        return render(request, 'dashboard/driver_payments.html', {'driver': None})
    payments = driver.payments.order_by('-payment_date', '-created_at')
    salary_records = driver.salary_records.order_by('-year', '-month')
    return render(request, 'dashboard/driver_payments.html', {
        'driver': driver,
        'payments': payments,
        'salary_records': salary_records,
    })


# ==================== CUSTOMER PORTAL ====================

def _get_customer_for_user(user):
    return Customer.objects.filter(user=user).select_related('organization', 'branch').first()


@role_required(User.Role.CUSTOMER)
def customer_portal(request):
    from dashboard.customer_dashboard_service import build_customer_dashboard_context

    customer = _get_customer_for_user(request.user)
    if not customer:
        return render(request, 'dashboard/customer_portal.html', {'customer': None})
    ctx = build_customer_dashboard_context(customer, request.user, request.GET)
    return render(request, 'dashboard/customer_portal.html', ctx)


@role_required(User.Role.CUSTOMER)
def customer_favorite_route_create(request):
    if request.method != 'POST':
        return redirect('dashboard:customer_portal')
    from bookings.models import CustomerFavoriteRoute

    customer = _get_customer_for_user(request.user)
    if not customer or not customer.is_active:
        raise PermissionDenied('Active customer profile required.')

    label = request.POST.get('label', '').strip()[:120]
    pickup = request.POST.get('pickup_address', '').strip()
    delivery = request.POST.get('delivery_address', '').strip()
    dist_raw = request.POST.get('estimated_distance_km', '').strip()
    dist = parse_decimal(dist_raw) if dist_raw else None
    goods_cat = request.POST.get('preferred_goods_category', Booking.GoodsCategory.GENERAL).strip()
    if goods_cat not in Booking.GoodsCategory.values:
        goods_cat = Booking.GoodsCategory.GENERAL
    priority = request.POST.get('preferred_priority', Booking.DeliveryPriority.STANDARD).strip()
    if priority not in Booking.DeliveryPriority.values:
        priority = Booking.DeliveryPriority.STANDARD

    if not label or not pickup or not delivery:
        messages.error(request, 'Route label, pickup address, and delivery address are required.')
    elif dist_raw and (dist is None or dist < 0):
        messages.error(request, 'Estimated distance must be a valid non-negative number.')
    else:
        CustomerFavoriteRoute.objects.create(
            organization=customer.organization,
            customer=customer,
            label=label,
            pickup_address=pickup,
            delivery_address=delivery,
            estimated_distance_km=dist,
            preferred_goods_category=goods_cat,
            preferred_priority=priority,
            default_loading_required=request.POST.get('default_loading_required') == 'on',
            default_unloading_required=request.POST.get('default_unloading_required') == 'on',
        )
        messages.success(request, f'Saved favorite route "{label}".')
    return redirect('dashboard:customer_portal')


@role_required(User.Role.CUSTOMER)
def customer_favorite_route_delete(request, pk):
    if request.method != 'POST':
        return redirect('dashboard:customer_portal')
    from bookings.models import CustomerFavoriteRoute

    customer = _get_customer_for_user(request.user)
    if not customer:
        raise PermissionDenied('No customer profile linked.')
    route = get_object_or_404(CustomerFavoriteRoute, pk=pk, customer=customer)
    label = route.label
    route.delete()
    messages.info(request, f'Removed favorite route "{label}".')
    return redirect('dashboard:customer_portal')


@role_required(User.Role.CUSTOMER)
def customer_bookings_list(request):
    """Filterable booking history for the logged-in customer."""
    from django.core.paginator import Paginator
    customer = _get_customer_for_user(request.user)
    if not customer:
        return render(request, 'dashboard/customer_bookings_list.html', {'customer': None})
    qs = customer.bookings.select_related('assigned_vehicle', 'assigned_driver').order_by('-booking_date', '-created_at')
    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip()
    if q:
        qs = qs.filter(
            Q(booking_id__icontains=q)
            | Q(pickup_address__icontains=q)
            | Q(delivery_address__icontains=q)
            | Q(material_description__icontains=q)
        )
    if status:
        qs = qs.filter(status=status)
    page_obj = Paginator(qs, 12).get_page(request.GET.get('page'))
    return render(request, 'dashboard/customer_bookings_list.html', {
        'customer': customer,
        'page_obj': page_obj,
        'status_choices': Booking.Status.choices,
        'q': q,
        'status': status,
    })


@role_required(User.Role.CUSTOMER)
def customer_booking_create(request):
    if requires_email_verification(request.user):
        request.session['pending_verify_email'] = (request.user.email or '').strip().lower()
        messages.warning(request, 'Please verify your email address via OTP before submitting bookings.')
        return redirect('accounts:verify_email')
    customer = _get_customer_for_user(request.user)
    if not customer:
        messages.error(request, 'No customer profile linked to your account.')
        return redirect('dashboard:customer_portal')
    if not customer.is_active:
        messages.error(request, 'Your customer account is currently inactive. Contact support.')
        return redirect('dashboard:customer_portal')

    if request.method == 'POST':
        pickup_address = request.POST.get('pickup_address', '').strip()
        delivery_address = request.POST.get('delivery_address', '').strip()
        material_description = request.POST.get('material_description', '').strip()
        weight = parse_decimal(request.POST.get('weight'), '0.00')
        weight_unit = request.POST.get('weight_unit', Booking.WeightUnit.TONS).strip()
        if weight_unit not in Booking.WeightUnit.values:
            weight_unit = Booking.WeightUnit.TONS
        quantity = parse_decimal(request.POST.get('quantity'), '1.00')
        expected_delivery_date = parse_date_safe(request.POST.get('expected_delivery_date'))
        special_instructions = request.POST.get('special_instructions', '').strip()

        if not pickup_address or not delivery_address or not material_description:
            messages.error(request, 'Pickup address, delivery address, and material description are required.')
        elif weight is None or weight < 0 or quantity is None or quantity <= 0:
            messages.error(request, 'Enter valid weight and quantity.')
        else:
            booking = Booking.objects.create(
                organization=customer.organization,
                branch=customer.branch,
                customer=customer,
                booking_date=timezone.localdate(),
                pickup_address=pickup_address,
                delivery_address=delivery_address,
                material_description=material_description,
                weight=weight,
                weight_unit=weight_unit,
                quantity=quantity,
                expected_delivery_date=expected_delivery_date,
                special_instructions=special_instructions,
                status=Booking.Status.PENDING,
                created_by=request.user,
            )
            log_activity(request, ActivityLog.Action.CREATE, 'customer_portal', f'Customer created booking request {booking.booking_id}', obj=booking)
            notify_org_staff(
                customer.organization,
                f'New Customer Booking: {booking.booking_id}',
                f'{customer.name} submitted a new booking request ({pickup_address} -> {delivery_address}).',
                category=Notification.Category.BOOKING,
                link=f'/bookings/{booking.pk}/',
            )
            messages.success(request, f'Booking request "{booking.booking_id}" submitted!')
            return redirect('dashboard:customer_booking_detail', pk=booking.pk)

    return render(request, 'dashboard/customer_booking_form.html', {
        'customer': customer,
        'weight_units': Booking.WeightUnit.choices,
    })


@role_required(User.Role.CUSTOMER)
def customer_booking_detail(request, pk):
    customer = _get_customer_for_user(request.user)
    if not customer:
        raise PermissionDenied('No customer profile linked.')
    booking = get_object_or_404(
        Booking.objects.select_related('assigned_vehicle', 'assigned_driver', 'organization'),
        pk=pk,
        customer=customer,
    )
    trips = booking.trips.select_related('vehicle', 'driver').prefetch_related('location_logs').order_by('-created_at')
    invoices = booking.invoices.exclude(status=Invoice.Status.CANCELLED).order_by('-invoice_date')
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
    unpaid_invoice = invoices.filter(pending_amount__gt=0).first()
    booking_payments = booking.payments.filter(party_type=Payment.PartyType.CUSTOMER).order_by('-payment_date', '-created_at')
    booking_rzp_txs = booking.razorpay_transactions.select_related('payment', 'invoice').order_by('-created_at')[:8]
    return render(request, 'dashboard/customer_booking_detail.html', {
        'customer': customer,
        'booking': booking,
        'trips': trips,
        'invoices': invoices,
        'unpaid_invoice': unpaid_invoice,
        'booking_payments': booking_payments,
        'booking_rzp_txs': booking_rzp_txs,
        'razorpay_configured': is_razorpay_configured(),
        'latest_log': latest_log,
        'freshness': freshness,
        'gps_points_json': json.dumps(gps_points),
    })


@role_required(User.Role.CUSTOMER)
def customer_booking_document(request, pk):
    """Customer-isolated printable Lorry Receipt / Booking Confirmation."""
    customer = _get_customer_for_user(request.user)
    if not customer:
        raise PermissionDenied('No customer profile linked.')
    booking = get_object_or_404(
        Booking.objects.select_related('customer', 'assigned_vehicle', 'assigned_driver', 'organization'),
        pk=pk,
        customer=customer,
    )
    invoice = booking.invoices.exclude(status=Invoice.Status.CANCELLED).first()
    if invoice:
        return render(request, 'finance/lr_print.html', {'invoice': invoice})
    return render(request, 'dashboard/customer_booking_summary_print.html', {'booking': booking})


@role_required(User.Role.CUSTOMER)
def customer_payment_receipt(request, pk):
    """Customer-isolated payment receipt view and PDF download."""
    customer = _get_customer_for_user(request.user)
    if not customer:
        raise PermissionDenied('No customer profile linked.')
    payment = get_object_or_404(
        Payment.objects.select_related('customer', 'invoice', 'booking', 'organization'),
        pk=pk,
        customer=customer,
        party_type=Payment.PartyType.CUSTOMER,
    )
    if request.GET.get('format') == 'pdf':
        pdf_bytes = build_payment_receipt_pdf(payment)
        resp = HttpResponse(pdf_bytes, content_type='application/pdf')
        resp['Content-Disposition'] = f'attachment; filename="{payment.receipt_number}.pdf"'
        return resp
    return render(request, 'finance/payment_receipt.html', {'payment': payment})


@role_required(User.Role.CUSTOMER)
def customer_invoices(request):
    customer = _get_customer_for_user(request.user)
    if not customer:
        return render(request, 'dashboard/customer_invoices.html', {'customer': None})
    invoices = customer.invoices.exclude(status=Invoice.Status.CANCELLED).order_by('-invoice_date')
    payments = customer.payments.filter(party_type=Payment.PartyType.CUSTOMER).order_by('-payment_date')
    rzp_transactions = customer.razorpay_transactions.select_related('invoice', 'booking', 'payment').order_by('-created_at')[:20]
    return render(request, 'dashboard/customer_invoices.html', {
        'customer': customer,
        'invoices': invoices,
        'payments': payments,
        'rzp_transactions': rzp_transactions,
        'razorpay_configured': is_razorpay_configured(),
    })


@role_required(User.Role.CUSTOMER)
def customer_invoice_detail(request, pk):
    customer = _get_customer_for_user(request.user)
    if not customer:
        raise PermissionDenied('No customer profile linked.')
    invoice = get_object_or_404(
        Invoice.objects.select_related('customer', 'booking', 'organization'),
        pk=pk,
        customer=customer,
    )
    if request.GET.get('format') == 'pdf':
        pdf_bytes = build_invoice_pdf(invoice)
        resp = HttpResponse(pdf_bytes, content_type='application/pdf')
        resp['Content-Disposition'] = f'attachment; filename="{invoice.invoice_number}.pdf"'
        return resp

    if request.method == 'POST':
        if invoice.status == Invoice.Status.CANCELLED:
            messages.error(request, 'Payments cannot be submitted for a cancelled invoice.')
            return redirect('dashboard:customer_invoice_detail', pk=invoice.pk)
        amount = parse_decimal(request.POST.get('amount'))
        method = request.POST.get('payment_method', Payment.PaymentMethod.ONLINE).strip()
        if method not in Payment.PaymentMethod.values:
            method = Payment.PaymentMethod.ONLINE
        ref = request.POST.get('reference_number', '').strip()[:100]
        if amount is None or amount <= 0 or amount > invoice.pending_amount:
            messages.error(request, 'Enter a valid payment amount not exceeding the pending balance.')
        elif not ref:
            messages.error(request, 'Please provide your transaction / UTR reference number for verification.')
        else:
            # Record as PENDING verification (never fake instant confirmed online payments without gateway callback!)
            Payment.objects.create(
                organization=invoice.organization,
                branch=invoice.branch,
                party_type=Payment.PartyType.CUSTOMER,
                payment_category=Payment.Category.INVOICE_PAYMENT,
                customer=customer,
                booking=invoice.booking,
                invoice=invoice,
                amount=amount,
                payment_date=timezone.localdate(),
                payment_method=method,
                reference_number=ref,
                status=Payment.Status.PENDING,
                notes='Submitted via Customer Portal (awaiting finance verification)',
                created_by=request.user,
            )
            notify_org_staff(
                invoice.organization,
                f'Customer Payment Submitted: {invoice.invoice_number}',
                f'{customer.name} submitted payment reference "{ref}" for Rs.{amount} on {invoice.invoice_number}.',
                category=Notification.Category.PAYMENT,
                link=f'/finance/invoices/{invoice.pk}/',
                roles=(User.Role.ADMIN, User.Role.ACCOUNTANT),
            )
            messages.success(request, 'Payment reference submitted for verification by Accounts.')
            return redirect('dashboard:customer_invoice_detail', pk=invoice.pk)

    return render(request, 'dashboard/customer_invoice_detail.html', {
        'customer': customer,
        'invoice': invoice,
        'payments': invoice.payments.order_by('-payment_date'),
        'rzp_transactions': invoice.razorpay_transactions.select_related('payment').order_by('-created_at')[:10],
        'razorpay_configured': is_razorpay_configured(),
    })


@role_required(User.Role.CUSTOMER)
def customer_feedbacks(request):
    customer = _get_customer_for_user(request.user)
    if not customer:
        return render(request, 'dashboard/customer_feedbacks.html', {'customer': None})
    bookings_qs = customer.bookings.order_by('-booking_date')
    bookings = bookings_qs[:30]

    if request.method == 'POST':
        ftype = request.POST.get('feedback_type', CustomerFeedback.FeedbackType.FEEDBACK).strip()
        if ftype not in CustomerFeedback.FeedbackType.values:
            ftype = CustomerFeedback.FeedbackType.FEEDBACK
        subject = request.POST.get('subject', '').strip()
        message = request.POST.get('message', '').strip()
        rating = parse_int(request.POST.get('rating')) if request.POST.get('rating', '').strip() else None
        booking_id = request.POST.get('booking', '').strip()
        booking = safe_get_by_pk(bookings_qs, booking_id) if booking_id else None

        if not subject or not message:
            messages.error(request, 'Subject and message are required.')
        else:
            fb = CustomerFeedback.objects.create(
                organization=customer.organization,
                customer=customer,
                booking=booking,
                feedback_type=ftype,
                subject=subject,
                message=message,
                rating=rating if rating and 1 <= rating <= 5 else None,
            )
            notify_org_staff(
                customer.organization,
                f'New {fb.get_feedback_type_display()}: {subject}',
                f'{customer.name} submitted a {fb.get_feedback_type_display().lower()}.',
                category=Notification.Category.COMPLAINT,
                link='/customers/feedbacks/',
            )
            messages.success(request, 'Your feedback has been submitted.')
            return redirect('dashboard:customer_feedbacks')

    feedbacks = customer.feedbacks.select_related('booking').order_by('-created_at')
    return render(request, 'dashboard/customer_feedbacks.html', {
        'customer': customer,
        'bookings': bookings,
        'feedbacks': feedbacks,
        'type_choices': CustomerFeedback.FeedbackType.choices,
    })
