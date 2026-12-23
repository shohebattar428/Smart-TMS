"""
Customer Dashboard 2.0 aggregation & analytics service.

Computes customer-owned, organization-isolated KPIs, 6-month booking & spending
trends, truthful delivery performance stats, active shipment timelines, upcoming
schedule calendar data, recent activity feed, and filterable booking preview.
"""

import calendar
import json
from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal

from django.core.paginator import Paginator
from django.db.models import Count, Prefetch, Q, Sum
from django.utils import timezone

from accounts.utils import parse_date_safe, parse_int
from bookings.models import Booking, BookingChangeRequest, BookingDocument, CustomerFeedback
from bookings.pricing_service import build_booking_timeline
from finance.models import Invoice, Payment
from finance.razorpay_service import is_razorpay_configured
from notifications.models import Notification
from trips.models import Trip
from vehicles.models import Vehicle


def _shift_month(year, month, offset):
    idx = (year * 12 + (month - 1)) + offset
    return idx // 12, (idx % 12) + 1


def build_customer_dashboard_context(customer, user, query_params):
    """Build the complete Customer Dashboard 2.0 context using efficient scoped queries."""
    today = timezone.localdate()

    # Core organization- and customer-scoped querysets
    bookings_base = customer.bookings.select_related(
        'assigned_vehicle',
        'requested_vehicle',
        'organization',
    ).prefetch_related(
        Prefetch('trips', queryset=Trip.objects.select_related('vehicle').order_by('-created_at')),
        Prefetch('invoices', queryset=Invoice.objects.exclude(status=Invoice.Status.CANCELLED).order_by('-invoice_date')),
    ).order_by('-booking_date', '-created_at')

    invoices_base = customer.invoices.exclude(
        status=Invoice.Status.CANCELLED
    ).select_related('booking').order_by('-invoice_date', '-created_at')

    payments_base = customer.payments.filter(
        party_type=Payment.PartyType.CUSTOMER
    ).select_related('invoice', 'booking').order_by('-payment_date', '-created_at')

    # 1. Overview KPI counts (single status aggregation query for bookings)
    status_counts_raw = customer.bookings.values('status').annotate(cnt=Count('id'))
    status_counts = {row['status']: row['cnt'] for row in status_counts_raw}

    total_bookings = sum(status_counts.values())
    pending_bookings_count = status_counts.get(Booking.Status.PENDING, 0)
    confirmed_count = status_counts.get(Booking.Status.CONFIRMED, 0)
    assigned_count = status_counts.get(Booking.Status.VEHICLE_ASSIGNED, 0)
    in_transit_count = status_counts.get(Booking.Status.IN_TRANSIT, 0)
    completed_bookings = status_counts.get(Booking.Status.DELIVERED, 0)
    cancelled_bookings = status_counts.get(Booking.Status.CANCELLED, 0)
    active_bookings = confirmed_count + assigned_count + in_transit_count

    # Month-over-month booking comparison
    curr_m_start = today.replace(day=1)
    prev_y, prev_m = _shift_month(today.year, today.month, -1)
    prev_m_start = today.replace(year=prev_y, month=prev_m, day=1)
    this_month_bookings = customer.bookings.filter(booking_date__gte=curr_m_start).count()
    last_month_bookings = customer.bookings.filter(
        booking_date__gte=prev_m_start,
        booking_date__lt=curr_m_start,
    ).count()
    booking_mom_delta = this_month_bookings - last_month_bookings

    # Financial aggregates (strictly separating real invoices/payments from booking estimates)
    inv_agg = invoices_base.aggregate(
        total_billed=Sum('total_amount'),
        total_outstanding=Sum('pending_amount'),
    )
    total_billed = inv_agg['total_billed'] or Decimal('0.00')
    outstanding = inv_agg['total_outstanding'] or Decimal('0.00')
    unpaid_invoices_count = invoices_base.filter(pending_amount__gt=0).count()

    total_paid = payments_base.filter(status=Payment.Status.COMPLETED).exclude(
        payment_category=Payment.Category.REFUND
    ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

    estimated_bookings_total = customer.bookings.exclude(
        status=Booking.Status.CANCELLED
    ).aggregate(total=Sum('total_charges'))['total'] or Decimal('0.00')

    upcoming_deliveries_count = customer.bookings.exclude(
        status__in=[Booking.Status.DELIVERED, Booking.Status.CANCELLED]
    ).filter(
        Q(pickup_date__gte=today) | Q(expected_delivery_date__gte=today)
    ).count()

    pending_change_requests_count = customer.booking_change_requests.filter(
        status=BookingChangeRequest.Status.PENDING
    ).count()

    saved_drafts = list(customer.booking_drafts.select_related('requested_vehicle').order_by('-updated_at')[:5])
    saved_drafts_count = customer.booking_drafts.count()

    # 2. Analytics (Last 6 months window)
    months = []
    for offset in range(-5, 1):
        y, m = _shift_month(today.year, today.month, offset)
        start_d = today.replace(year=y, month=m, day=1)
        months.append({
            'ym': f'{y:04d}-{m:02d}',
            'label': start_d.strftime('%b %Y'),
            'total': 0,
            'completed': 0,
            'pending': 0,
            'cancelled': 0,
            'invoiced': Decimal('0.00'),
            'paid': Decimal('0.00'),
            'outstanding': Decimal('0.00'),
        })
    month_map = {m['ym']: m for m in months}
    window_start = today.replace(year=_shift_month(today.year, today.month, -5)[0], month=_shift_month(today.year, today.month, -5)[1], day=1)

    for b_date, b_status in customer.bookings.filter(booking_date__gte=window_start).values_list('booking_date', 'status'):
        key = b_date.strftime('%Y-%m')
        if key in month_map:
            bucket = month_map[key]
            bucket['total'] += 1
            if b_status == Booking.Status.DELIVERED:
                bucket['completed'] += 1
            elif b_status == Booking.Status.PENDING:
                bucket['pending'] += 1
            elif b_status == Booking.Status.CANCELLED:
                bucket['cancelled'] += 1

    for i_date, i_total, i_pending in invoices_base.filter(invoice_date__gte=window_start).values_list('invoice_date', 'total_amount', 'pending_amount'):
        key = i_date.strftime('%Y-%m')
        if key in month_map:
            month_map[key]['invoiced'] += (i_total or Decimal('0.00'))
            month_map[key]['outstanding'] += (i_pending or Decimal('0.00'))

    for p_date, p_amt, p_cat in payments_base.filter(
        status=Payment.Status.COMPLETED, payment_date__gte=window_start
    ).values_list('payment_date', 'amount', 'payment_category'):
        if p_cat == Payment.Category.REFUND:
            continue
        key = p_date.strftime('%Y-%m')
        if key in month_map:
            month_map[key]['paid'] += (p_amt or Decimal('0.00'))

    # Delivery Performance from real recorded timestamps only (never fabricated)
    delivered_trips = list(
        Trip.objects.filter(
            booking__customer=customer,
            booking__status=Booking.Status.DELIVERED,
            status=Trip.Status.COMPLETED,
        ).select_related('booking')
    )
    duration_hours = []
    on_time_count = 0
    delayed_count = 0
    for t in delivered_trips:
        if t.start_time and t.actual_arrival and t.actual_arrival >= t.start_time:
            duration_hours.append((t.actual_arrival - t.start_time).total_seconds() / 3600.0)
        if t.actual_arrival and t.booking.expected_delivery_date:
            if t.actual_arrival.date() <= t.booking.expected_delivery_date:
                on_time_count += 1
            else:
                delayed_count += 1
    avg_delivery_hours = round(sum(duration_hours) / len(duration_hours), 1) if duration_hours else None
    timed_deliveries = on_time_count + delayed_count
    on_time_pct = round((on_time_count * 100.0) / timed_deliveries, 1) if timed_deliveries > 0 else None

    delivery_perf = {
        'completed_deliveries': completed_bookings,
        'avg_delivery_hours': avg_delivery_hours,
        'on_time_count': on_time_count,
        'delayed_count': delayed_count,
        'on_time_pct': on_time_pct,
        'has_timestamps': bool(duration_hours or timed_deliveries),
    }

    analytics_payload = {
        'labels': [m['label'] for m in months],
        'monthly_total': [m['total'] for m in months],
        'monthly_completed': [m['completed'] for m in months],
        'monthly_pending': [m['pending'] for m in months],
        'monthly_cancelled': [m['cancelled'] for m in months],
        'monthly_invoiced': [float(m['invoiced']) for m in months],
        'monthly_paid': [float(m['paid']) for m in months],
        'monthly_outstanding': [float(m['outstanding']) for m in months],
        'status_labels': ['Pending', 'Confirmed', 'Vehicle Assigned', 'In Transit', 'Delivered', 'Cancelled'],
        'status_values': [
            pending_bookings_count,
            confirmed_count,
            assigned_count,
            in_transit_count,
            completed_bookings,
            cancelled_bookings,
        ],
    }

    # 3. Active Shipments Showcase (driver PII omitted cleanly)
    active_qs = bookings_base.filter(
        status__in=[Booking.Status.CONFIRMED, Booking.Status.VEHICLE_ASSIGNED, Booking.Status.IN_TRANSIT]
    )[:6]
    active_shipments = []
    for b in active_qs:
        b_trips = list(b.trips.all())
        latest_trip = b_trips[0] if b_trips else None
        b_invoices = list(b.invoices.all())
        invoiced_amt = sum((inv.total_amount for inv in b_invoices), Decimal('0.00')) if b_invoices else None
        veh_display = (
            f'{b.assigned_vehicle.registration_number} ({b.assigned_vehicle.name})'
            if b.assigned_vehicle
            else (f'{b.requested_vehicle.name} (Requested)' if b.requested_vehicle else 'Pending assignment')
        )
        active_shipments.append({
            'booking': b,
            'vehicle_display': veh_display,
            'latest_trip': latest_trip,
            'invoiced_amount': invoiced_amt,
            'timeline': build_booking_timeline(b, trips=b_trips),
        })

    # 4. Upcoming Deliveries Calendar & Schedule (date-filterable)
    cal_from_raw = query_params.get('cal_from', '').strip()
    cal_to_raw = query_params.get('cal_to', '').strip()
    cal_from = parse_date_safe(cal_from_raw) or today
    cal_to = parse_date_safe(cal_to_raw) or (today + timedelta(days=30))
    if cal_to < cal_from:
        cal_from, cal_to = cal_to, cal_from

    cal_month_num = parse_int(query_params.get('cal_month'), today.month) or today.month
    cal_year_num = parse_int(query_params.get('cal_year'), today.year) or today.year
    if not (1 <= cal_month_num <= 12):
        cal_month_num = today.month
    if not (2000 <= cal_year_num <= 2100):
        cal_year_num = today.year

    upcoming_bookings = bookings_base.exclude(
        status__in=[Booking.Status.DELIVERED, Booking.Status.CANCELLED]
    ).filter(
        Q(pickup_date__range=(cal_from, cal_to)) | Q(expected_delivery_date__range=(cal_from, cal_to))
    )
    schedule_events = []
    day_events_map = defaultdict(list)
    for b in upcoming_bookings:
        if b.pickup_date:
            ev = {
                'date': b.pickup_date,
                'kind': 'Pickup',
                'badge': 'bg-info-subtle text-info-emphasis',
                'booking': b,
            }
            if cal_from <= b.pickup_date <= cal_to:
                schedule_events.append(ev)
            if b.pickup_date.year == cal_year_num and b.pickup_date.month == cal_month_num:
                day_events_map[b.pickup_date].append(ev)
        if b.expected_delivery_date:
            ev = {
                'date': b.expected_delivery_date,
                'kind': 'Expected Delivery',
                'badge': 'bg-success-subtle text-success-emphasis',
                'booking': b,
            }
            if cal_from <= b.expected_delivery_date <= cal_to:
                schedule_events.append(ev)
            if b.expected_delivery_date.year == cal_year_num and b.expected_delivery_date.month == cal_month_num:
                day_events_map[b.expected_delivery_date].append(ev)
    schedule_events.sort(key=lambda x: (x['date'], x['booking'].pk))

    cal = calendar.Calendar(firstweekday=0)
    calendar_weeks = []
    for week in cal.monthdatescalendar(cal_year_num, cal_month_num):
        calendar_weeks.append([
            {
                'date': day_dt,
                'in_month': day_dt.month == cal_month_num,
                'is_today': day_dt == today,
                'events': day_events_map.get(day_dt, []),
            }
            for day_dt in week
        ])
    prev_cal_y, prev_cal_m = _shift_month(cal_year_num, cal_month_num, -1)
    next_cal_y, next_cal_m = _shift_month(cal_year_num, cal_month_num, 1)

    # 5. Filterable Booking History Preview
    q = query_params.get('q', '').strip()
    status_filter = query_params.get('status', '').strip()
    if status_filter and status_filter not in Booking.Status.values:
        status_filter = ''
    date_from = query_params.get('date_from', '').strip()
    date_to = query_params.get('date_to', '').strip()
    df_parsed = parse_date_safe(date_from)
    dt_parsed = parse_date_safe(date_to)

    preview_qs = bookings_base
    if q:
        preview_qs = preview_qs.filter(
            Q(booking_id__icontains=q)
            | Q(pickup_address__icontains=q)
            | Q(delivery_address__icontains=q)
            | Q(material_description__icontains=q)
        )
    if status_filter:
        preview_qs = preview_qs.filter(status=status_filter)
    if df_parsed:
        preview_qs = preview_qs.filter(booking_date__gte=df_parsed)
    if dt_parsed:
        preview_qs = preview_qs.filter(booking_date__lte=dt_parsed)

    preview_page_obj = Paginator(preview_qs, 8).get_page(query_params.get('page'))
    preview_rows = []
    for b in preview_page_obj:
        b_trips = list(b.trips.all())
        b_invs = list(b.invoices.all())
        veh_cat = (
            b.assigned_vehicle.get_vehicle_type_display()
            if b.assigned_vehicle
            else (b.requested_vehicle.get_vehicle_type_display() if b.requested_vehicle else 'Dispatch Match')
        )
        confirmed_cost = sum((inv.total_amount for inv in b_invs), Decimal('0.00')) if b_invs else None
        preview_rows.append({
            'booking': b,
            'vehicle_category': veh_cat,
            'latest_trip': b_trips[0] if b_trips else None,
            'confirmed_cost': confirmed_cost,
        })

    # 6. Financial Overview, Notifications & Activity
    payable_invoices = list(invoices_base.filter(pending_amount__gt=0)[:6])
    payable_bookings = list(
        customer.bookings.exclude(status=Booking.Status.CANCELLED)
        .filter(remaining_balance__gt=0)
        .exclude(invoices__status__in=[Invoice.Status.UNPAID, Invoice.Status.PARTIALLY_PAID, Invoice.Status.PAID])
        .order_by('-booking_date')[:6]
    )
    upcoming_due_invoices = list(
        invoices_base.filter(pending_amount__gt=0, due_date__isnull=False, due_date__gte=today).order_by('due_date')[:5]
    )
    rzp_transactions = list(
        customer.razorpay_transactions.select_related('invoice', 'booking', 'payment').order_by('-created_at')[:8]
    )

    notifications_qs = Notification.objects.filter(recipient=user).order_by('-created_at')
    unread_notifications_count = notifications_qs.filter(is_read=False).count()
    recent_notifications = list(notifications_qs[:6])

    # Deduplicated customer-safe activity feed
    recent_activity = []
    seen_activity_keys = set()
    for n in recent_notifications:
        key = (n.title.strip(), n.created_at.strftime('%Y-%m-%d'))
        if key not in seen_activity_keys:
            seen_activity_keys.add(key)
            recent_activity.append({
                'title': n.title,
                'detail': n.message,
                'timestamp': n.created_at,
                'category': n.get_category_display(),
                'link': n.link or '',
                'is_unread': not n.is_read,
            })

    for cr in customer.booking_change_requests.select_related('booking').order_by('-updated_at')[:4]:
        title = f"{cr.get_request_type_display()}: {cr.booking.booking_id} ({cr.get_status_display()})"
        key = (title, cr.updated_at.strftime('%Y-%m-%d'))
        if key not in seen_activity_keys:
            seen_activity_keys.add(key)
            recent_activity.append({
                'title': title,
                'detail': cr.staff_remarks or cr.reason,
                'timestamp': cr.updated_at,
                'category': 'Booking Change',
                'link': f'/customer-portal/bookings/{cr.booking_id}/',
                'is_unread': False,
            })
    recent_activity.sort(key=lambda x: x['timestamp'], reverse=True)

    # 7. Saved Favorite Routes, Frequent Categories, Documents & Quick Action Targets
    favorite_routes = list(customer.favorite_routes.all()[:8])
    veh_type_counter = Counter()
    veh_type_labels = dict(Vehicle.VehicleType.choices)
    for av_type, rv_type in customer.bookings.values_list('assigned_vehicle__vehicle_type', 'requested_vehicle__vehicle_type'):
        vt = av_type or rv_type
        if vt:
            veh_type_counter[vt] += 1
    frequent_categories = [
        {'code': code, 'label': veh_type_labels.get(code, code.title()), 'count': cnt}
        for code, cnt in veh_type_counter.most_common(3)
    ]

    latest_active_shipment = active_shipments[0]['booking'] if active_shipments else bookings_base.first()
    latest_booking = bookings_base.first()
    latest_uploadable_booking = bookings_base.exclude(status=Booking.Status.CANCELLED).first()
    customer_documents_count = BookingDocument.objects.filter(
        booking__customer=customer,
        is_customer_visible=True,
    ).count()
    recent_feedbacks = list(customer.feedbacks.select_related('booking').order_by('-created_at')[:4])

    return {
        'customer': customer,
        'today': today,
        # Overview KPIs
        'total_bookings': total_bookings,
        'this_month_bookings': this_month_bookings,
        'last_month_bookings': last_month_bookings,
        'booking_mom_delta': booking_mom_delta,
        'active_bookings': active_bookings,
        'completed_bookings': completed_bookings,
        'pending_bookings_count': pending_bookings_count,
        'cancelled_bookings': cancelled_bookings,
        'pending_payments_count': unpaid_invoices_count,
        'total_billed': total_billed,
        'total_paid': total_paid,
        'outstanding': outstanding,
        'estimated_bookings_total': estimated_bookings_total,
        'upcoming_deliveries_count': upcoming_deliveries_count,
        'pending_change_requests_count': pending_change_requests_count,
        'saved_drafts': saved_drafts,
        'saved_drafts_count': saved_drafts_count,
        # Analytics
        'analytics_payload': analytics_payload,
        'analytics_json': json.dumps(analytics_payload),
        'analytics_period_label': f"{months[0]['label']} – {months[-1]['label']}",
        'delivery_perf': delivery_perf,
        # Active shipments & schedule
        'active_shipments': active_shipments,
        'schedule_events': schedule_events[:12],
        'calendar_weeks': calendar_weeks,
        'cal_month_label': today.replace(year=cal_year_num, month=cal_month_num, day=1).strftime('%B %Y'),
        'cal_from': cal_from.isoformat(),
        'cal_to': cal_to.isoformat(),
        'prev_cal_year': prev_cal_y,
        'prev_cal_month': prev_cal_m,
        'next_cal_year': next_cal_y,
        'next_cal_month': next_cal_m,
        'cal_view_mode': 'calendar' if query_params.get('cal_view') == 'calendar' else 'list',
        # Booking history preview
        'preview_page_obj': preview_page_obj,
        'preview_rows': preview_rows,
        'recent_bookings': list(bookings_base[:8]),
        'status_choices': Booking.Status.choices,
        'q': q,
        'status_filter': status_filter,
        'date_from': date_from,
        'date_to': date_to,
        # Financial overview
        'recent_invoices': list(invoices_base[:6]),
        'recent_payments': list(payments_base[:6]),
        'payable_invoices': payable_invoices,
        'payable_bookings': payable_bookings,
        'upcoming_due_invoices': upcoming_due_invoices,
        'razorpay_transactions': rzp_transactions,
        'razorpay_configured': is_razorpay_configured(),
        # Notifications, activity, preferences, quick links
        'recent_notifications': recent_notifications,
        'unread_notifications_count': unread_notifications_count,
        'recent_activity': recent_activity[:10],
        'favorite_routes': favorite_routes,
        'frequent_categories': frequent_categories,
        'goods_categories': Booking.GoodsCategory.choices,
        'delivery_priorities': Booking.DeliveryPriority.choices,
        'recent_feedbacks': recent_feedbacks,
        'customer_documents_count': customer_documents_count,
        'latest_active_shipment': latest_active_shipment,
        'latest_booking': latest_booking,
        'latest_uploadable_booking': latest_uploadable_booking,
    }
