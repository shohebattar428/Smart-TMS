from collections import defaultdict
from decimal import Decimal
import json
from django.core.paginator import Paginator
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.shortcuts import render

from accounts.models import ActivityLog
from accounts.permissions import REPORT_ROLES, role_required, scope_queryset_to_org
from accounts.utils import log_activity, parse_date_safe
from bookings.models import Booking
from customers.models import Customer
from customers.views import build_customer_ledger
from drivers.models import Driver, DriverSalaryRecord
from expenses.models import Expense
from finance.models import Invoice, Payment
from finance.services import build_cash_flow_ledger
from fuel.models import FuelEntry
from maintenance.models import MaintenanceRecord
from organizations.models import Branch, Organization
from reports.analytics import compute_bi_analytics
from reports.exports import export_report_excel, export_report_pdf
from trips.models import Trip
from vehicles.models import Vehicle


REPORT_CATALOG = [
    ('daily', 'Daily Business Report', 'Daily bookings, trips, revenue, and expenses'),
    ('monthly', 'Monthly Business Report', 'Month-by-month revenue, expenses, and profit'),
    ('bookings', 'Booking Report', 'All transport bookings with status and balances'),
    ('trips', 'Trip Report', 'Trips with vehicle, driver, KM, and status'),
    ('vehicle_trips', 'Vehicle-Wise Report', 'Vehicle trips, KM, fuel, expenses, and profit'),
    ('driver_trips', 'Driver-Wise Report', 'Driver trip counts, distance, and earnings'),
    ('customer_bookings', 'Customer Report', 'Customer bookings, billing, and outstanding'),
    ('diesel', 'Diesel Consumption Report', 'Fuel litres, rate, cost, and vehicle mileage'),
    ('expenses', 'Expense Report', 'Detailed operational and vehicle expenses'),
    ('income', 'Income Report', 'Invoices and customer payment collections'),
    ('profit_loss', 'Profit & Loss Report', 'Trip-wise and business income vs expenses'),
    ('pending_payments', 'Pending Payment Report', 'Unpaid and partially paid customer invoices'),
    ('customer_ledger', 'Customer Ledger Report', 'Debit/credit ledger per customer'),
    ('driver_salary', 'Driver Salary Report', 'Monthly attendance, trips, deductions, and net payable'),
    ('maintenance', 'Vehicle Maintenance Report', 'Service history, garage, costs, and next due dates'),
    ('gst', 'GST Transaction Summary', 'CGST, SGST, IGST, and taxable totals'),
    ('owner_payments', 'Vehicle Owner Payment Report', 'Rented vehicle owner payouts and hire charges'),
    ('cash_flow', 'Cash Flow Report', 'Chronological cash inflows, outflows, and net balance'),
    ('expense_categories', 'Expense Category Report', 'Category-wise expense totals and percentages'),
]


def _apply_date_range(qs, field, date_from, date_to):
    df_parsed = parse_date_safe(date_from)
    dt_parsed = parse_date_safe(date_to)
    if df_parsed:
        qs = qs.filter(**{f'{field}__gte': df_parsed})
    if dt_parsed:
        qs = qs.filter(**{f'{field}__lte': dt_parsed})
    return qs


def _build_report_data(request, report_key, q, date_from, date_to):
    """Build headers, rows, and summary metrics for the requested report key."""
    summary = []

    if report_key == 'daily':
        headers = ['Date', 'Bookings', 'Completed Trips', 'Invoiced (Rs.)', 'Expenses (Rs.)', 'Net (Rs.)']
        bookings_qs = _apply_date_range(scope_queryset_to_org(Booking.objects.all(), request), 'booking_date', date_from, date_to)
        trips_qs = _apply_date_range(scope_queryset_to_org(Trip.objects.filter(status=Trip.Status.COMPLETED), request), 'actual_arrival__date', date_from, date_to)
        inv_qs = _apply_date_range(scope_queryset_to_org(Invoice.objects.exclude(status=Invoice.Status.CANCELLED), request), 'invoice_date', date_from, date_to)
        exp_qs = _apply_date_range(scope_queryset_to_org(Expense.objects.all(), request), 'expense_date', date_from, date_to)

        dates = set(bookings_qs.values_list('booking_date', flat=True))
        dates.update(inv_qs.values_list('invoice_date', flat=True))
        dates.update(exp_qs.values_list('expense_date', flat=True))
        for dt in trips_qs.values_list('actual_arrival', flat=True):
            if dt:
                dates.add(dt.date())

        rows = []
        tot_inc = Decimal('0.00')
        tot_exp = Decimal('0.00')
        for d in sorted(dates, reverse=True):
            if q and q not in d.isoformat():
                continue
            b_cnt = bookings_qs.filter(booking_date=d).count()
            t_cnt = trips_qs.filter(actual_arrival__date=d).count()
            inc = inv_qs.filter(invoice_date=d).aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
            exp = exp_qs.filter(expense_date=d).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
            tot_inc += inc
            tot_exp += exp
            rows.append([d.isoformat(), b_cnt, t_cnt, f'{inc:.2f}', f'{exp:.2f}', f'{(inc - exp):.2f}'])
        summary = [('Total Invoiced', f'Rs.{tot_inc:.2f}'), ('Total Expenses', f'Rs.{tot_exp:.2f}'), ('Net Profit', f'Rs.{(tot_inc - tot_exp):.2f}')]
        return headers, rows, summary

    if report_key == 'monthly':
        headers = ['Month', 'Bookings', 'Trips', 'Invoiced (Rs.)', 'Collected (Rs.)', 'Expenses (Rs.)', 'Profit (Rs.)']
        bookings_qs = _apply_date_range(scope_queryset_to_org(Booking.objects.all(), request), 'booking_date', date_from, date_to)
        inv_qs = _apply_date_range(scope_queryset_to_org(Invoice.objects.exclude(status=Invoice.Status.CANCELLED), request), 'invoice_date', date_from, date_to)
        pay_qs = _apply_date_range(scope_queryset_to_org(Payment.objects.filter(party_type=Payment.PartyType.CUSTOMER, status=Payment.Status.COMPLETED), request), 'payment_date', date_from, date_to)
        exp_qs = _apply_date_range(scope_queryset_to_org(Expense.objects.all(), request), 'expense_date', date_from, date_to)

        months = defaultdict(lambda: {'bookings': 0, 'trips': 0, 'inc': Decimal('0.00'), 'col': Decimal('0.00'), 'exp': Decimal('0.00')})
        for b in bookings_qs:
            months[b.booking_date.strftime('%Y-%m')]['bookings'] += 1
        for t in _apply_date_range(scope_queryset_to_org(Trip.objects.exclude(status=Trip.Status.CANCELLED), request), 'created_at__date', date_from, date_to):
            months[t.created_at.strftime('%Y-%m')]['trips'] += 1
        for inv in inv_qs:
            months[inv.invoice_date.strftime('%Y-%m')]['inc'] += inv.total_amount
        for p in pay_qs:
            if p.payment_category != Payment.Category.REFUND:
                months[p.payment_date.strftime('%Y-%m')]['col'] += p.amount
        for e in exp_qs:
            months[e.expense_date.strftime('%Y-%m')]['exp'] += e.amount

        rows = []
        for ym in sorted(months.keys(), reverse=True):
            if q and q not in ym:
                continue
            m = months[ym]
            rows.append([ym, m['bookings'], m['trips'], f"{m['inc']:.2f}", f"{m['col']:.2f}", f"{m['exp']:.2f}", f"{(m['inc'] - m['exp']):.2f}"])
        return headers, rows, summary

    if report_key == 'bookings':
        headers = ['Booking ID', 'Date', 'Customer', 'Route', 'Material', 'Total (Rs.)', 'Advance (Rs.)', 'Balance (Rs.)', 'Status']
        qs = _apply_date_range(scope_queryset_to_org(Booking.objects.select_related('customer'), request), 'booking_date', date_from, date_to)
        if q:
            qs = qs.filter(Q(booking_id__icontains=q) | Q(customer__name__icontains=q) | Q(material_description__icontains=q))
        rows = [
            [b.booking_id, b.booking_date, b.customer.name, f'{b.pickup_address} -> {b.delivery_address}', b.material_description, f'{b.total_charges:.2f}', f'{b.advance_amount:.2f}', f'{b.remaining_balance:.2f}', b.get_status_display()]
            for b in qs
        ]
        tot = qs.aggregate(s=Sum('total_charges'))['s'] or Decimal('0.00')
        summary = [('Total Bookings', qs.count()), ('Total Charges', f'Rs.{tot:.2f}')]
        return headers, rows, summary

    if report_key == 'trips':
        headers = ['Trip ID', 'Booking', 'Vehicle', 'Driver', 'Route', 'Start KM', 'End KM', 'Distance (KM)', 'Status']
        qs = _apply_date_range(scope_queryset_to_org(Trip.objects.select_related('booking', 'vehicle', 'driver'), request), 'created_at__date', date_from, date_to)
        if q:
            qs = qs.filter(Q(trip_id__icontains=q) | Q(vehicle__registration_number__icontains=q) | Q(driver__full_name__icontains=q))
        rows = [
            [t.trip_id, t.booking.booking_id, t.vehicle.registration_number, t.driver.full_name, f'{t.starting_location} -> {t.destination}', t.starting_km, t.ending_km or '-', t.total_distance, t.get_status_display()]
            for t in qs
        ]
        tot_km = qs.aggregate(s=Sum('total_distance'))['s'] or 0
        summary = [('Total Trips', qs.count()), ('Total Distance', f'{tot_km} KM')]
        return headers, rows, summary

    if report_key == 'vehicle_trips':
        headers = ['Vehicle No', 'Name', 'Type', 'Ownership', 'Trips', 'Total KM', 'Fuel (L)', 'Income (Rs.)', 'Expenses (Rs.)', 'Net Profit (Rs.)']
        vehicles = scope_queryset_to_org(Vehicle.objects.all(), request)
        if q:
            vehicles = vehicles.filter(Q(registration_number__icontains=q) | Q(name__icontains=q))
        rows = []
        for v in vehicles:
            trips_qs = _apply_date_range(v.trips.exclude(status=Trip.Status.CANCELLED), 'created_at__date', date_from, date_to)
            exp_qs = _apply_date_range(v.expenses.all(), 'expense_date', date_from, date_to)
            fuel_qs = _apply_date_range(v.fuel_entries.all(), 'fuel_date', date_from, date_to)
            km = trips_qs.aggregate(s=Sum('total_distance'))['s'] or 0
            litres = fuel_qs.aggregate(s=Sum('quantity_litres'))['s'] or Decimal('0.00')
            inc = sum((t.trip_income for t in trips_qs), Decimal('0.00'))
            exp = exp_qs.aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
            rows.append([v.registration_number, v.name, v.get_vehicle_type_display(), v.get_ownership_type_display(), trips_qs.count(), km, f'{litres:.2f}', f'{inc:.2f}', f'{exp:.2f}', f'{(inc - exp):.2f}'])
        return headers, rows, summary

    if report_key == 'driver_trips':
        headers = ['Driver Name', 'Licence No', 'Salary Type', 'Trips', 'Total KM', 'Payments Paid (Rs.)', 'Status']
        drivers = scope_queryset_to_org(Driver.objects.all(), request)
        if q:
            drivers = drivers.filter(Q(full_name__icontains=q) | Q(licence_number__icontains=q))
        rows = []
        for d in drivers:
            t_qs = _apply_date_range(d.trips.exclude(status=Trip.Status.CANCELLED), 'created_at__date', date_from, date_to)
            p_qs = _apply_date_range(d.payments.filter(status=Payment.Status.COMPLETED), 'payment_date', date_from, date_to)
            km = t_qs.aggregate(s=Sum('total_distance'))['s'] or 0
            paid = p_qs.aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
            rows.append([d.full_name, d.licence_number, d.get_salary_type_display(), t_qs.count(), km, f'{paid:.2f}', d.get_status_display()])
        return headers, rows, summary

    if report_key == 'customer_bookings':
        headers = ['Customer', 'Type', 'Mobile', 'Bookings', 'Total Billed (Rs.)', 'Paid (Rs.)', 'Outstanding (Rs.)']
        customers = scope_queryset_to_org(Customer.objects.all(), request)
        if q:
            customers = customers.filter(Q(name__icontains=q) | Q(mobile__icontains=q))
        rows = []
        for c in customers:
            b_cnt = _apply_date_range(c.bookings.all(), 'booking_date', date_from, date_to).count()
            invs = _apply_date_range(c.invoices.exclude(status=Invoice.Status.CANCELLED), 'invoice_date', date_from, date_to)
            billed = invs.aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
            paid = invs.aggregate(s=Sum('paid_amount'))['s'] or Decimal('0.00')
            pend = invs.aggregate(s=Sum('pending_amount'))['s'] or Decimal('0.00')
            rows.append([c.name, c.get_customer_type_display(), c.mobile, b_cnt, f'{billed:.2f}', f'{paid:.2f}', f'{pend:.2f}'])
        return headers, rows, summary

    if report_key == 'diesel':
        headers = ['Date', 'Vehicle', 'Trip', 'Driver', 'Fuel Type', 'Litres', 'Rate/L (Rs.)', 'Total Cost (Rs.)', 'Station']
        qs = _apply_date_range(scope_queryset_to_org(FuelEntry.objects.select_related('vehicle', 'trip', 'driver'), request), 'fuel_date', date_from, date_to)
        if q:
            qs = qs.filter(Q(vehicle__registration_number__icontains=q) | Q(fuel_station__icontains=q))
        rows = [
            [f.fuel_date, f.vehicle.registration_number, f.trip.trip_id if f.trip else '-', f.driver.full_name if f.driver else '-', f.get_fuel_type_display(), f'{f.quantity_litres:.2f}', f'{f.rate_per_litre:.2f}', f'{f.total_cost:.2f}', f.fuel_station or '-']
            for f in qs
        ]
        tot_l = qs.aggregate(s=Sum('quantity_litres'))['s'] or Decimal('0.00')
        tot_c = qs.aggregate(s=Sum('total_cost'))['s'] or Decimal('0.00')
        summary = [('Total Litres', f'{tot_l:.2f} L'), ('Total Fuel Cost', f'Rs.{tot_c:.2f}')]
        return headers, rows, summary

    if report_key == 'expenses':
        headers = ['Date', 'Category', 'Vehicle', 'Trip', 'Method', 'Amount (Rs.)', 'Description']
        qs = _apply_date_range(scope_queryset_to_org(Expense.objects.select_related('vehicle', 'trip'), request), 'expense_date', date_from, date_to)
        if q:
            qs = qs.filter(Q(description__icontains=q) | Q(vehicle__registration_number__icontains=q) | Q(category__icontains=q))
        rows = [
            [e.expense_date, e.get_category_display(), e.vehicle.registration_number if e.vehicle else '-', e.trip.trip_id if e.trip else '-', e.get_payment_method_display(), f'{e.amount:.2f}', e.description[:80]]
            for e in qs
        ]
        tot = qs.aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
        summary = [('Total Expenses', f'Rs.{tot:.2f}')]
        return headers, rows, summary

    if report_key == 'income':
        headers = ['Receipt No', 'Date', 'Customer', 'Invoice', 'Category', 'Method', 'Amount (Rs.)']
        qs = _apply_date_range(
            scope_queryset_to_org(Payment.objects.filter(party_type=Payment.PartyType.CUSTOMER, status=Payment.Status.COMPLETED).select_related('customer', 'invoice'), request),
            'payment_date', date_from, date_to,
        )
        if q:
            qs = qs.filter(Q(receipt_number__icontains=q) | Q(customer__name__icontains=q) | Q(invoice__invoice_number__icontains=q))
        rows = [
            [p.receipt_number, p.payment_date, p.customer.name if p.customer else '-', p.invoice.invoice_number if p.invoice else '-', p.get_payment_category_display(), p.get_payment_method_display(), f'{p.amount:.2f}']
            for p in qs
        ]
        tot = qs.exclude(payment_category=Payment.Category.REFUND).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
        summary = [('Total Collections', f'Rs.{tot:.2f}')]
        return headers, rows, summary

    if report_key == 'profit_loss':
        headers = ['Trip ID', 'Vehicle', 'Driver', 'Route', 'Income (Rs.)', 'Expenses (Rs.)', 'Net Profit (Rs.)']
        qs = _apply_date_range(scope_queryset_to_org(Trip.objects.exclude(status=Trip.Status.CANCELLED).select_related('vehicle', 'driver', 'booking'), request), 'created_at__date', date_from, date_to)
        if q:
            qs = qs.filter(Q(trip_id__icontains=q) | Q(vehicle__registration_number__icontains=q) | Q(driver__full_name__icontains=q))
        rows = []
        tot_i = Decimal('0.00')
        tot_e = Decimal('0.00')
        for t in qs:
            inc = t.trip_income
            exp = t.total_expenses
            tot_i += inc
            tot_e += exp
            rows.append([t.trip_id, t.vehicle.registration_number, t.driver.full_name, f'{t.starting_location} -> {t.destination}', f'{inc:.2f}', f'{exp:.2f}', f'{(inc - exp):.2f}'])
        summary = [('Total Trip Income', f'Rs.{tot_i:.2f}'), ('Total Trip Expenses', f'Rs.{tot_e:.2f}'), ('Net Profit', f'Rs.{(tot_i - tot_e):.2f}')]
        return headers, rows, summary

    if report_key == 'pending_payments':
        headers = ['Invoice No', 'Date', 'Due Date', 'Customer', 'Total (Rs.)', 'Paid (Rs.)', 'Pending (Rs.)', 'Status']
        qs = _apply_date_range(scope_queryset_to_org(Invoice.objects.filter(pending_amount__gt=0).exclude(status=Invoice.Status.CANCELLED).select_related('customer'), request), 'invoice_date', date_from, date_to)
        if q:
            qs = qs.filter(Q(invoice_number__icontains=q) | Q(customer__name__icontains=q))
        rows = [
            [i.invoice_number, i.invoice_date, i.due_date or '-', i.customer.name, f'{i.total_amount:.2f}', f'{i.paid_amount:.2f}', f'{i.pending_amount:.2f}', i.get_status_display()]
            for i in qs
        ]
        tot_p = qs.aggregate(s=Sum('pending_amount'))['s'] or Decimal('0.00')
        summary = [('Pending Invoices', qs.count()), ('Total Pending', f'Rs.{tot_p:.2f}')]
        return headers, rows, summary

    if report_key == 'customer_ledger':
        headers = ['Customer', 'Date', 'Type', 'Reference', 'Debit (Rs.)', 'Credit (Rs.)', 'Balance (Rs.)']
        customers = scope_queryset_to_org(Customer.objects.all(), request)
        if q:
            customers = customers.filter(Q(name__icontains=q) | Q(mobile__icontains=q))
        df_parsed = parse_date_safe(date_from)
        dt_parsed = parse_date_safe(date_to)
        rows = []
        for cust in customers[:50]:
            entries, _ = build_customer_ledger(cust)
            for e in entries:
                if df_parsed and e['date'] < df_parsed:
                    continue
                if dt_parsed and e['date'] > dt_parsed:
                    continue
                rows.append([cust.name, e['date'], e['type'], e['reference'], f"{e['debit']:.2f}", f"{e['credit']:.2f}", f"{e['balance']:.2f}"])
        return headers, rows, summary

    if report_key == 'driver_salary':
        headers = ['Driver', 'Month/Year', 'Present Days', 'Trips', 'Gross (Rs.)', 'Deductions (Rs.)', 'Net Payable (Rs.)', 'Paid (Rs.)', 'Status']
        qs = scope_queryset_to_org(DriverSalaryRecord.objects.select_related('driver'), request)
        if q:
            qs = qs.filter(driver__full_name__icontains=q)
        rows = [
            [s.driver.full_name, f'{s.month:02d}/{s.year}', s.present_days, s.trips_completed, f'{s.gross_salary:.2f}', f'{(s.advance_deducted + s.other_deductions):.2f}', f'{s.net_payable:.2f}', f'{s.paid_amount:.2f}', s.get_status_display()]
            for s in qs
        ]
        tot_net = qs.aggregate(s=Sum('net_payable'))['s'] or Decimal('0.00')
        summary = [('Total Net Payable', f'Rs.{tot_net:.2f}')]
        return headers, rows, summary

    if report_key == 'maintenance':
        headers = ['Service Date', 'Vehicle', 'Type', 'Garage', 'Cost (Rs.)', 'Next Service', 'Status']
        qs = _apply_date_range(scope_queryset_to_org(MaintenanceRecord.objects.select_related('vehicle'), request), 'service_date', date_from, date_to)
        if q:
            qs = qs.filter(Q(vehicle__registration_number__icontains=q) | Q(garage_name__icontains=q))
        rows = [
            [m.service_date, m.vehicle.registration_number, m.get_maintenance_type_display(), m.garage_name, f'{m.service_cost:.2f}', m.next_service_date or '-', m.get_status_display()]
            for m in qs
        ]
        tot = qs.aggregate(s=Sum('service_cost'))['s'] or Decimal('0.00')
        summary = [('Total Service Cost', f'Rs.{tot:.2f}')]
        return headers, rows, summary

    if report_key == 'gst':
        headers = ['Invoice No', 'Date', 'Customer', 'GSTIN', 'Taxable (Rs.)', 'Rate %', 'CGST', 'SGST', 'IGST', 'Total Tax', 'Grand Total']
        qs = _apply_date_range(scope_queryset_to_org(Invoice.objects.filter(is_gst=True).exclude(status=Invoice.Status.CANCELLED).select_related('customer'), request), 'invoice_date', date_from, date_to)
        if q:
            qs = qs.filter(Q(invoice_number__icontains=q) | Q(customer__name__icontains=q) | Q(customer__gst_number__icontains=q))
        rows = [
            [i.invoice_number, i.invoice_date, i.customer.name, i.customer.gst_number or '-', f'{i.subtotal:.2f}', f'{i.gst_rate:.2f}', f'{i.cgst_amount:.2f}', f'{i.sgst_amount:.2f}', f'{i.igst_amount:.2f}', f'{i.tax_amount:.2f}', f'{i.total_amount:.2f}']
            for i in qs
        ]
        tot_tax = qs.aggregate(s=Sum('tax_amount'))['s'] or Decimal('0.00')
        summary = [('GST Invoices', qs.count()), ('Total GST', f'Rs.{tot_tax:.2f}')]
        return headers, rows, summary

    if report_key == 'cash_flow':
        headers = ['Date', 'Direction', 'Category', 'Reference', 'Party', 'Received (Rs.)', 'Paid (Rs.)', 'Balance (Rs.)']
        cf = build_cash_flow_ledger(request, date_from=date_from, date_to=date_to)
        rows = []
        for e in cf['entries']:
            if q and q.lower() not in f"{e['category']} {e['reference']} {e['party']}".lower():
                continue
            rows.append([
                e['date'].isoformat(), e['direction'], e['category'], e['reference'],
                e['party'], f"{e['received']:.2f}", f"{e['paid']:.2f}", f"{e['balance']:.2f}",
            ])
        summary = [
            ('Total Received', f"Rs.{cf['total_received']:.2f}"),
            ('Total Paid', f"Rs.{cf['total_paid']:.2f}"),
            ('Net Cash Flow', f"Rs.{cf['net_cash_flow']:.2f}"),
        ]
        return headers, rows, summary

    if report_key == 'expense_categories':
        headers = ['Expense Category', 'Transactions', 'Total Amount (Rs.)', 'Share (%)']
        qs = _apply_date_range(scope_queryset_to_org(Expense.objects.all(), request), 'expense_date', date_from, date_to)
        cat_map = dict(Expense.Category.choices)
        grouped = qs.values('category').annotate(cnt=Count('id'), total=Sum('amount')).order_by('-total')
        grand = qs.aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
        rows = []
        for g in grouped:
            lbl = cat_map.get(g['category'], g['category'])
            if q and q.lower() not in lbl.lower():
                continue
            amt = g['total'] or Decimal('0.00')
            share = (amt / grand * Decimal('100.00')).quantize(Decimal('0.1')) if grand > 0 else Decimal('0.0')
            rows.append([lbl, g['cnt'], f'{amt:.2f}', f'{share}%'])
        summary = [('Total Expenses', f'Rs.{grand:.2f}')]
        return headers, rows, summary

    # owner_payments
    headers = ['Receipt No', 'Date', 'Vehicle', 'Owner Name', 'Method', 'Amount (Rs.)', 'Notes']
    qs = _apply_date_range(
        scope_queryset_to_org(
            Payment.objects.filter(
                party_type=Payment.PartyType.VEHICLE_OWNER,
                status=Payment.Status.COMPLETED,
            ).select_related('vehicle'),
            request,
        ),
        'payment_date', date_from, date_to,
    )
    if q:
        qs = qs.filter(Q(receipt_number__icontains=q) | Q(vehicle__registration_number__icontains=q) | Q(vehicle__owner_name__icontains=q))
    rows = [
        [p.receipt_number, p.payment_date, p.vehicle.registration_number if p.vehicle else '-', (p.vehicle.owner_name if p.vehicle else '-') or '-', p.get_payment_method_display(), f'{p.amount:.2f}', p.notes[:60]]
        for p in qs
    ]
    tot = qs.aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
    summary = [('Total Owner Payouts', f'Rs.{tot:.2f}')]
    return headers, rows, summary


@role_required(*REPORT_ROLES)
def report_index(request):
    return render(request, 'reports/report_index.html', {
        'catalog': REPORT_CATALOG,
    })


@role_required(*REPORT_ROLES)
def analytics_dashboard(request):
    """Advanced Business Intelligence & Analytics Dashboard with 10 charts and filters."""
    preset = request.GET.get('preset', 'all').strip() or 'all'
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    org_id = request.GET.get('organization', '').strip() if request.user.is_super_admin else ''
    branch_id = request.GET.get('branch', '').strip()
    vehicle_id = request.GET.get('vehicle', '').strip()
    driver_id = request.GET.get('driver', '').strip()
    customer_id = request.GET.get('customer', '').strip()

    data = compute_bi_analytics(
        request,
        preset=preset,
        date_from_str=date_from,
        date_to_str=date_to,
        org_id=org_id,
        branch_id=branch_id,
        vehicle_id=vehicle_id,
        driver_id=driver_id,
        customer_id=customer_id,
    )

    organizations = Organization.objects.filter(is_active=True).order_by('name') if request.user.is_super_admin else []
    branches = scope_queryset_to_org(Branch.objects.filter(is_active=True), request)
    vehicles = scope_queryset_to_org(Vehicle.objects.all(), request)
    drivers = scope_queryset_to_org(Driver.objects.all(), request)
    customers = scope_queryset_to_org(Customer.objects.all(), request)

    return render(request, 'reports/analytics_dashboard.html', {
        'kpis': data['kpis'],
        'charts_json': json.dumps(data['charts']),
        'insights': data['insights'],
        'veh_profit_rows': data['veh_profit_rows'][:10],
        'drv_perf_rows': data['drv_perf_rows'][:10],
        'cust_rev_rows': data['cust_rev_rows'][:10],
        'organizations': organizations,
        'branches': branches,
        'vehicles': vehicles,
        'drivers': drivers,
        'customers': customers,
        'preset': preset,
        'date_from': date_from,
        'date_to': date_to,
        'org_id': org_id,
        'branch_id': branch_id,
        'vehicle_id': vehicle_id,
        'driver_id': driver_id,
        'customer_id': customer_id,
        'preset_choices': [
            ('all', 'All Time'),
            ('today', 'Today'),
            ('week', 'This Week'),
            ('month', 'This Month'),
            ('prev_month', 'Previous Month'),
            ('year', 'This Year'),
            ('custom', 'Custom Range'),
        ],
    })


@role_required(*REPORT_ROLES)
def report_detail(request, report_key):
    meta = next(((k, title, desc) for k, title, desc in REPORT_CATALOG if k == report_key), None)
    if meta is None:
        meta = REPORT_CATALOG[0]
        report_key = meta[0]
    _, title, desc = meta

    q = request.GET.get('q', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    sort_col = request.GET.get('sort', '').strip()
    sort_dir = request.GET.get('dir', 'asc').strip()
    export_fmt = request.GET.get('export', '').strip().lower()

    headers, rows, summary = _build_report_data(request, report_key, q, date_from, date_to)

    # Dynamic column sorting
    if sort_col.isdigit():
        idx = int(sort_col)
        if 0 <= idx < len(headers):
            def _sort_key(r):
                val = str(r[idx])
                try:
                    return (0, float(val.replace('Rs.', '').replace(',', '')))
                except ValueError:
                    return (1, val.lower())
            rows.sort(key=_sort_key, reverse=(sort_dir == 'desc'))

    if export_fmt == 'xlsx':
        xlsx_bytes = export_report_excel(title, headers, rows)
        log_activity(request, ActivityLog.Action.EXPORT, 'reports', f'Exported {title} to Excel')
        resp = HttpResponse(
            xlsx_bytes,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        resp['Content-Disposition'] = f'attachment; filename="{report_key}_report.xlsx"'
        return resp

    if export_fmt == 'pdf':
        subtitle = f"Date Range: {date_from or 'All'} to {date_to or 'All'}"
        pdf_bytes = export_report_pdf(title, subtitle, headers, rows)
        log_activity(request, ActivityLog.Action.EXPORT, 'reports', f'Exported {title} to PDF')
        resp = HttpResponse(pdf_bytes, content_type='application/pdf')
        resp['Content-Disposition'] = f'attachment; filename="{report_key}_report.pdf"'
        return resp

    if request.GET.get('print') == '1':
        return render(request, 'reports/report_print.html', {
            'report_key': report_key,
            'title': title,
            'description': desc,
            'headers': headers,
            'rows': rows,
            'summary': summary,
            'date_from': date_from,
            'date_to': date_to,
        })

    paginator = Paginator(rows, 25)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'reports/report_detail.html', {
        'catalog': REPORT_CATALOG,
        'report_key': report_key,
        'title': title,
        'description': desc,
        'headers': headers,
        'page_obj': page_obj,
        'summary': summary,
        'q': q,
        'date_from': date_from,
        'date_to': date_to,
        'sort_col': sort_col,
        'sort_dir': sort_dir,
    })
