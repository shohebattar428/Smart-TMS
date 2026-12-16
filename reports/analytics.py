from datetime import date, timedelta
from decimal import Decimal
from django.db.models import Count, Q, Sum
from django.utils import timezone

from accounts.permissions import scope_queryset_to_org
from accounts.utils import parse_date_safe, parse_int
from bookings.models import Booking
from customers.models import Customer
from drivers.models import Driver
from expenses.models import Expense
from finance.models import Invoice
from fuel.models import FuelEntry
from maintenance.models import MaintenanceRecord
from trips.models import Trip
from vehicles.models import Vehicle


def resolve_date_preset(preset, date_from_str='', date_to_str=''):
    """Convert preset ('today', 'week', 'month', 'prev_month', 'year', 'custom', 'all') to (start_date, end_date)."""
    today = timezone.localdate()
    if preset == 'today':
        return today, today
    if preset == 'week':
        start = today - timedelta(days=today.weekday())
        return start, today
    if preset == 'month':
        return today.replace(day=1), today
    if preset == 'prev_month':
        first_this = today.replace(day=1)
        last_prev = first_this - timedelta(days=1)
        return last_prev.replace(day=1), last_prev
    if preset == 'year':
        return today.replace(month=1, day=1), today
    if preset == 'custom':
        df = parse_date_safe(date_from_str)
        dt = parse_date_safe(date_to_str)
        return df, dt
    # Default: 'all'
    return None, None


def _month_buckets(months_back=6):
    today = timezone.localdate()
    buckets = []
    y, m = today.year, today.month
    for _ in range(months_back):
        buckets.append((y, m))
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    buckets.reverse()
    return buckets


def compute_bi_analytics(request, *, preset='all', date_from_str='', date_to_str='',
                         org_id='', branch_id='', vehicle_id='', driver_id='', customer_id=''):
    """Compute real database KPIs, 10 chart series, and automated BI insights."""
    start_date, end_date = resolve_date_preset(preset, date_from_str, date_to_str)

    # Base org-isolated querysets
    vehicles_qs = scope_queryset_to_org(Vehicle.objects.all(), request)
    drivers_qs = scope_queryset_to_org(Driver.objects.all(), request)
    customers_qs = scope_queryset_to_org(Customer.objects.all(), request)
    bookings_qs = scope_queryset_to_org(Booking.objects.all(), request)
    trips_qs = scope_queryset_to_org(Trip.objects.all(), request)
    invoices_qs = scope_queryset_to_org(Invoice.objects.exclude(status=Invoice.Status.CANCELLED), request)
    expenses_qs = scope_queryset_to_org(Expense.objects.all(), request)
    fuel_qs = scope_queryset_to_org(FuelEntry.objects.all(), request)
    maint_qs = scope_queryset_to_org(MaintenanceRecord.objects.all(), request)

    org_pk = parse_int(org_id)
    branch_pk = parse_int(branch_id)
    veh_pk = parse_int(vehicle_id)
    drv_pk = parse_int(driver_id)
    cust_pk = parse_int(customer_id)

    if request.user.is_super_admin and org_pk:
        vehicles_qs = vehicles_qs.filter(organization_id=org_pk)
        drivers_qs = drivers_qs.filter(organization_id=org_pk)
        customers_qs = customers_qs.filter(organization_id=org_pk)
        bookings_qs = bookings_qs.filter(organization_id=org_pk)
        trips_qs = trips_qs.filter(organization_id=org_pk)
        invoices_qs = invoices_qs.filter(organization_id=org_pk)
        expenses_qs = expenses_qs.filter(organization_id=org_pk)
        fuel_qs = fuel_qs.filter(organization_id=org_pk)
        maint_qs = maint_qs.filter(organization_id=org_pk)

    if branch_pk:
        vehicles_qs = vehicles_qs.filter(branch_id=branch_pk)
        drivers_qs = drivers_qs.filter(branch_id=branch_pk)
        customers_qs = customers_qs.filter(branch_id=branch_pk)
        bookings_qs = bookings_qs.filter(branch_id=branch_pk)
        trips_qs = trips_qs.filter(branch_id=branch_pk)
        invoices_qs = invoices_qs.filter(branch_id=branch_pk)
        expenses_qs = expenses_qs.filter(branch_id=branch_pk)
        fuel_qs = fuel_qs.filter(branch_id=branch_pk)
        maint_qs = maint_qs.filter(branch_id=branch_pk)

    if veh_pk:
        bookings_qs = bookings_qs.filter(Q(assigned_vehicle_id=veh_pk) | Q(trips__vehicle_id=veh_pk)).distinct()
        trips_qs = trips_qs.filter(vehicle_id=veh_pk)
        invoices_qs = invoices_qs.filter(Q(trip__vehicle_id=veh_pk) | Q(booking__trips__vehicle_id=veh_pk)).distinct()
        expenses_qs = expenses_qs.filter(vehicle_id=veh_pk)
        fuel_qs = fuel_qs.filter(vehicle_id=veh_pk)
        maint_qs = maint_qs.filter(vehicle_id=veh_pk)

    if drv_pk:
        bookings_qs = bookings_qs.filter(Q(assigned_driver_id=drv_pk) | Q(trips__driver_id=drv_pk)).distinct()
        trips_qs = trips_qs.filter(driver_id=drv_pk)
        invoices_qs = invoices_qs.filter(Q(trip__driver_id=drv_pk) | Q(booking__trips__driver_id=drv_pk)).distinct()
        expenses_qs = expenses_qs.filter(trip__driver_id=drv_pk)
        fuel_qs = fuel_qs.filter(driver_id=drv_pk)

    if cust_pk:
        bookings_qs = bookings_qs.filter(customer_id=cust_pk)
        trips_qs = trips_qs.filter(booking__customer_id=cust_pk)
        invoices_qs = invoices_qs.filter(customer_id=cust_pk)
        expenses_qs = expenses_qs.filter(trip__booking__customer_id=cust_pk)

    # Apply date filters
    if start_date:
        bookings_qs = bookings_qs.filter(booking_date__gte=start_date)
        trips_qs = trips_qs.filter(created_at__date__gte=start_date)
        invoices_qs = invoices_qs.filter(invoice_date__gte=start_date)
        expenses_qs = expenses_qs.filter(expense_date__gte=start_date)
        fuel_qs = fuel_qs.filter(fuel_date__gte=start_date)
        maint_qs = maint_qs.filter(service_date__gte=start_date)
    if end_date:
        bookings_qs = bookings_qs.filter(booking_date__lte=end_date)
        trips_qs = trips_qs.filter(created_at__date__lte=end_date)
        invoices_qs = invoices_qs.filter(invoice_date__lte=end_date)
        expenses_qs = expenses_qs.filter(expense_date__lte=end_date)
        fuel_qs = fuel_qs.filter(fuel_date__lte=end_date)
        maint_qs = maint_qs.filter(service_date__lte=end_date)

    # KPIs
    total_revenue = invoices_qs.aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
    total_expenses = expenses_qs.aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
    net_profit = total_revenue - total_expenses
    outstanding_payments = invoices_qs.aggregate(s=Sum('pending_amount'))['s'] or Decimal('0.00')

    total_bookings = bookings_qs.count()
    completed_trips = trips_qs.filter(status=Trip.Status.COMPLETED).count()
    pending_trips = trips_qs.filter(status__in=Trip.ACTIVE_STATUSES).count()

    active_fleet = vehicles_qs.exclude(status=Vehicle.Status.INACTIVE)
    active_fleet_count = active_fleet.count()
    active_vehicles = active_fleet.filter(status=Vehicle.Status.ON_TRIP).count()
    available_vehicles = active_fleet.filter(status=Vehicle.Status.AVAILABLE).count()
    utilization_pct = round((active_vehicles / active_fleet_count) * 100, 1) if active_fleet_count > 0 else 0.0

    # Driver performance summary KPI
    completed_km = trips_qs.filter(status=Trip.Status.COMPLETED).aggregate(s=Sum('total_distance'))['s'] or 0
    avg_km_per_trip = round(completed_km / completed_trips, 1) if completed_trips > 0 else 0.0

    # Monthly Revenue Growth (this month vs previous month, using base org/branch/entity filters without preset clipping)
    today = timezone.localdate()
    first_this_month = today.replace(day=1)
    last_prev_month = first_this_month - timedelta(days=1)
    base_inv_qs = scope_queryset_to_org(Invoice.objects.exclude(status=Invoice.Status.CANCELLED), request)
    base_exp_qs = scope_queryset_to_org(Expense.objects.all(), request)
    if request.user.is_super_admin and org_id:
        base_inv_qs = base_inv_qs.filter(organization_id=org_id)
        base_exp_qs = base_exp_qs.filter(organization_id=org_id)
    if branch_id:
        base_inv_qs = base_inv_qs.filter(branch_id=branch_id)
        base_exp_qs = base_exp_qs.filter(branch_id=branch_id)

    this_month_rev = base_inv_qs.filter(invoice_date__year=today.year, invoice_date__month=today.month).aggregate(
        s=Sum('total_amount')
    )['s'] or Decimal('0.00')
    prev_month_rev = base_inv_qs.filter(
        invoice_date__year=last_prev_month.year, invoice_date__month=last_prev_month.month
    ).aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
    this_month_exp = base_exp_qs.filter(expense_date__year=today.year, expense_date__month=today.month).aggregate(
        s=Sum('amount')
    )['s'] or Decimal('0.00')
    prev_month_exp = base_exp_qs.filter(
        expense_date__year=last_prev_month.year, expense_date__month=last_prev_month.month
    ).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')

    if prev_month_rev > 0:
        revenue_growth_pct = float(((this_month_rev - prev_month_rev) / prev_month_rev * 100).quantize(Decimal('0.1')))
    else:
        revenue_growth_pct = 100.0 if this_month_rev > 0 else 0.0

    # 1, 2, 3, 9, 10: Monthly Trends (6 months)
    month_labels = []
    m_revenue = []
    m_expense = []
    m_profit = []
    m_fuel_litres = []
    m_mileage = []
    m_maintenance = []
    base_fuel_qs = scope_queryset_to_org(FuelEntry.objects.all(), request)
    base_trip_qs = scope_queryset_to_org(Trip.objects.filter(status=Trip.Status.COMPLETED), request)
    base_maint_qs = scope_queryset_to_org(MaintenanceRecord.objects.all(), request)
    if request.user.is_super_admin and org_id:
        base_fuel_qs = base_fuel_qs.filter(organization_id=org_id)
        base_trip_qs = base_trip_qs.filter(organization_id=org_id)
        base_maint_qs = base_maint_qs.filter(organization_id=org_id)
    if branch_id:
        base_fuel_qs = base_fuel_qs.filter(branch_id=branch_id)
        base_trip_qs = base_trip_qs.filter(branch_id=branch_id)
        base_maint_qs = base_maint_qs.filter(branch_id=branch_id)

    for y, m in _month_buckets(6):
        month_labels.append(date(y, m, 1).strftime('%b %Y'))
        rev = base_inv_qs.filter(invoice_date__year=y, invoice_date__month=m).aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
        exp = base_exp_qs.filter(expense_date__year=y, expense_date__month=m).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
        litres = base_fuel_qs.filter(fuel_date__year=y, fuel_date__month=m).aggregate(s=Sum('quantity_litres'))['s'] or Decimal('0.00')
        km = base_trip_qs.filter(actual_arrival__year=y, actual_arrival__month=m).aggregate(s=Sum('total_distance'))['s'] or 0
        maint = base_maint_qs.filter(service_date__year=y, service_date__month=m).aggregate(s=Sum('service_cost'))['s'] or Decimal('0.00')

        m_revenue.append(float(rev))
        m_expense.append(float(exp))
        m_profit.append(float(rev - exp))
        m_fuel_litres.append(float(litres))
        m_mileage.append(round(float(km) / float(litres), 2) if litres > 0 and km > 0 else 0.0)
        m_maintenance.append(float(maint))

    # 4: Vehicle-wise Profitability
    veh_profit_rows = []
    for v in vehicles_qs:
        v_trips = trips_qs.filter(vehicle=v).exclude(status=Trip.Status.CANCELLED)
        v_inc = sum((t.trip_income for t in v_trips), Decimal('0.00'))
        v_exp = expenses_qs.filter(vehicle=v).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
        v_maint = maint_qs.filter(vehicle=v).aggregate(s=Sum('service_cost'))['s'] or Decimal('0.00')
        veh_profit_rows.append({
            'vehicle': v,
            'reg': v.registration_number,
            'trips': v_trips.count(),
            'income': v_inc,
            'expense': v_exp,
            'maintenance': v_maint,
            'profit': v_inc - v_exp,
        })
    veh_profit_rows.sort(key=lambda r: r['profit'], reverse=True)
    veh_profit_rows = veh_profit_rows[:15]

    # 5: Driver-wise Performance
    drv_perf_rows = []
    for d in drivers_qs:
        d_trips = trips_qs.filter(driver=d, status=Trip.Status.COMPLETED)
        d_cnt = d_trips.count()
        d_km = d_trips.aggregate(s=Sum('total_distance'))['s'] or 0
        drv_perf_rows.append({
            'driver': d,
            'name': d.full_name,
            'trips': d_cnt,
            'km': d_km,
        })
    drv_perf_rows.sort(key=lambda r: (r['trips'], r['km']), reverse=True)
    drv_perf_rows = drv_perf_rows[:15]

    # 6: Customer-wise Revenue
    cust_rev_rows = []
    for c in customers_qs:
        c_invs = invoices_qs.filter(customer=c)
        c_rev = c_invs.aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
        c_pend = c_invs.aggregate(s=Sum('pending_amount'))['s'] or Decimal('0.00')
        if c_rev > 0 or c_pend > 0:
            cust_rev_rows.append({
                'customer': c,
                'name': c.name,
                'revenue': c_rev,
                'pending': c_pend,
            })
    cust_rev_rows.sort(key=lambda r: r['revenue'], reverse=True)
    cust_rev_rows = cust_rev_rows[:15]

    # 7: Booking Status Distribution
    b_status_map = dict(Booking.Status.choices)
    b_counts = bookings_qs.values('status').annotate(cnt=Count('id'))
    booking_status_labels = [b_status_map.get(r['status'], r['status']) for r in b_counts]
    booking_status_values = [r['cnt'] for r in b_counts]

    # 8: Trip Completion Statistics
    trip_stat_labels = ['Completed', 'Active / In Progress', 'Cancelled']
    trip_stat_values = [
        completed_trips,
        pending_trips,
        trips_qs.filter(status=Trip.Status.CANCELLED).count(),
    ]

    # Business Insights
    most_profitable_vehicle = max(veh_profit_rows, key=lambda r: r['profit'], default=None)
    highest_maint_vehicle = max(veh_profit_rows, key=lambda r: r['maintenance'], default=None)
    highest_rev_customer = cust_rev_rows[0] if cust_rev_rows else None
    top_driver = drv_perf_rows[0] if drv_perf_rows else None
    outstanding_customers = sorted(
        [r for r in cust_rev_rows if r['pending'] > 0],
        key=lambda r: r['pending'],
        reverse=True,
    )[:5]

    return {
        'kpis': {
            'total_revenue': total_revenue,
            'total_expenses': total_expenses,
            'net_profit': net_profit,
            'total_bookings': total_bookings,
            'completed_trips': completed_trips,
            'pending_trips': pending_trips,
            'active_vehicles': active_vehicles,
            'available_vehicles': available_vehicles,
            'utilization_pct': utilization_pct,
            'avg_km_per_trip': avg_km_per_trip,
            'outstanding_payments': outstanding_payments,
            'revenue_growth_pct': revenue_growth_pct,
            'this_month_rev': this_month_rev,
            'prev_month_rev': prev_month_rev,
            'this_month_exp': this_month_exp,
            'prev_month_exp': prev_month_exp,
        },
        'charts': {
            'month_labels': month_labels,
            'monthly_revenue': m_revenue,
            'monthly_expense': m_expense,
            'monthly_profit': m_profit,
            'vehicle_labels': [r['reg'] for r in veh_profit_rows[:10]],
            'vehicle_profits': [float(r['profit']) for r in veh_profit_rows[:10]],
            'driver_labels': [r['name'] for r in drv_perf_rows[:10]],
            'driver_trips': [r['trips'] for r in drv_perf_rows[:10]],
            'driver_kms': [r['km'] for r in drv_perf_rows[:10]],
            'customer_labels': [r['name'] for r in cust_rev_rows[:10]],
            'customer_revenues': [float(r['revenue']) for r in cust_rev_rows[:10]],
            'booking_status_labels': booking_status_labels,
            'booking_status_values': booking_status_values,
            'trip_stat_labels': trip_stat_labels,
            'trip_stat_values': trip_stat_values,
            'fuel_litres': m_fuel_litres,
            'fuel_mileage': m_mileage,
            'maintenance_costs': m_maintenance,
        },
        'insights': {
            'most_profitable_vehicle': most_profitable_vehicle,
            'highest_maint_vehicle': highest_maint_vehicle if (highest_maint_vehicle and highest_maint_vehicle['maintenance'] > 0) else None,
            'highest_rev_customer': highest_rev_customer,
            'top_driver': top_driver if (top_driver and top_driver['trips'] > 0) else None,
            'outstanding_customers': outstanding_customers,
        },
        'veh_profit_rows': veh_profit_rows,
        'drv_perf_rows': drv_perf_rows,
        'cust_rev_rows': cust_rev_rows,
    }
