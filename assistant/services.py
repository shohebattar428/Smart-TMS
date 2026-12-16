from datetime import date, timedelta
from decimal import Decimal
import json
import logging
from django.conf import settings
from django.db.models import Count, Q, Sum
from django.utils import timezone

logger = logging.getLogger(__name__)

from accounts.models import User
from accounts.permissions import FINANCE_ROLES, OPERATIONS_ROLES, STAFF_ROLES, scope_queryset_to_org
from assistant.models import ChatMessage
from bookings.models import Booking
from customers.models import Customer
from drivers.models import Driver
from expenses.models import Expense
from finance.models import Invoice, Payment
from maintenance.models import MaintenanceRecord
from maintenance.predictor import ensure_org_rules, evaluate_vehicle_predictions
from trips.models import Trip
from vehicles.models import Vehicle


SUGGESTED_QUESTIONS_STAFF = [
    'What is our total revenue this month?',
    'What is our net profit this month?',
    'Which vehicle generated the highest profit?',
    'Which vehicle has the highest maintenance expenses?',
    'Which customers have pending payments?',
    'How many trips were completed this month?',
    'Which drivers completed the most trips?',
    'Which vehicles need maintenance?',
    'Show the monthly revenue summary.',
    "Compare this month and last month's performance.",
]

SUGGESTED_QUESTIONS_DRIVER = [
    'Show my assigned and completed trips',
    'What is my salary and advance balance?',
]

SUGGESTED_QUESTIONS_CUSTOMER = [
    'What is the status of my bookings?',
    'What is my pending invoice balance?',
]


def _detect_intent(question_text):
    q = (question_text or '').lower().strip()
    if any(k in q for k in ('compare', 'last month', 'previous month', 'vs last')):
        return 'compare_months'
    if any(k in q for k in ('monthly', 'month by month', 'month-by-month', 'summary')):
        if 'revenue' in q or 'income' in q or 'month' in q:
            return 'monthly_summary'
    if 'net profit' in q or 'profit' in q:
        if 'vehicle' in q or 'truck' in q or 'highest' in q or 'most profitable' in q:
            return 'top_vehicle_profit'
        return 'net_profit_month'
    if 'pending' in q or 'outstanding' in q or 'receivable' in q or 'due payment' in q or 'owe' in q or 'invoice' in q:
        return 'pending_customers'
    if 'maintenance' in q or 'service' in q or 'repair' in q or 'expiry' in q or 'due' in q:
        if 'highest' in q or 'cost' in q or 'expense' in q or 'most' in q:
            return 'top_maintenance_vehicle'
        return 'vehicles_needing_maintenance'
    if 'driver' in q:
        return 'top_drivers'
    if 'trip' in q or 'completed' in q or 'booking' in q or 'shipment' in q:
        return 'trips_month'
    if 'revenue' in q or 'income' in q or 'sales' in q or 'earning' in q:
        return 'revenue_month'
    if 'vehicle' in q or 'truck' in q or 'fleet' in q:
        return 'top_vehicle_profit'
    return 'unknown'


def _month_bounds(ref_date):
    start = ref_date.replace(day=1)
    if ref_date.month == 12:
        next_start = ref_date.replace(year=ref_date.year + 1, month=1, day=1)
    else:
        next_start = ref_date.replace(month=ref_date.month + 1, day=1)
    return start, next_start - timedelta(days=1)


def _gather_driver_response(request, intent):
    driver = Driver.objects.filter(user=request.user).first()
    if not driver:
        return {
            'answer': 'Your account is not linked to a Driver profile yet.',
            'table_headers': [],
            'table_rows': [],
            'links': [{'label': 'Driver Portal', 'url': '/driver-portal/'}],
            'data': {},
        }
    if intent in ('revenue_month', 'net_profit_month', 'top_vehicle_profit', 'pending_customers', 'monthly_summary', 'compare_months', 'top_maintenance_vehicle'):
        return {
            'answer': 'Access restricted: Driver accounts can only query their own assigned trips, distance, and salary/payment history.',
            'table_headers': [],
            'table_rows': [],
            'links': [{'label': 'My Trips', 'url': '/driver-portal/'}, {'label': 'My Payments', 'url': '/driver-portal/payments/'}],
            'data': {'restricted': True},
        }
    trips = Trip.objects.filter(driver=driver)
    active = trips.filter(status__in=Trip.ACTIVE_STATUSES).count()
    completed = trips.filter(status=Trip.Status.COMPLETED).count()
    km = trips.filter(status=Trip.Status.COMPLETED).aggregate(s=Sum('total_distance'))['s'] or 0
    paid = driver.payments.filter(status=Payment.Status.COMPLETED).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
    rows = [[t.trip_id, t.vehicle.registration_number, f"{t.starting_location} -> {t.destination}", t.get_status_display(), f"{t.total_distance} KM"] for t in trips[:5]]
    return {
        'answer': (
            f"Driver Summary for {driver.full_name}: Active Trips = {active}, Completed Trips = {completed}, "
            f"Total Distance = {km} KM, Advance Balance = Rs.{driver.advance_balance:.2f}, Total Payments Received = Rs.{paid:.2f}."
        ),
        'table_headers': ['Trip ID', 'Vehicle', 'Route', 'Status', 'Distance'],
        'table_rows': rows,
        'links': [{'label': 'My Driver Portal', 'url': '/driver-portal/'}, {'label': 'Salary & Payments', 'url': '/driver-portal/payments/'}],
        'data': {'active_trips': active, 'completed_trips': completed, 'total_km': km, 'advance_balance': str(driver.advance_balance)},
    }


def _gather_customer_response(request, intent):
    customer = Customer.objects.filter(user=request.user).first()
    if not customer:
        return {
            'answer': 'Your account is not linked to a Customer profile yet.',
            'table_headers': [],
            'table_rows': [],
            'links': [{'label': 'Customer Portal', 'url': '/customer-portal/'}],
            'data': {},
        }
    if intent in ('net_profit_month', 'top_vehicle_profit', 'top_maintenance_vehicle', 'top_drivers', 'vehicles_needing_maintenance', 'compare_months'):
        return {
            'answer': 'Access restricted: Customer accounts can only query their own bookings, shipment status, invoices, and payments.',
            'table_headers': [],
            'table_rows': [],
            'links': [{'label': 'My Bookings', 'url': '/customer-portal/bookings/'}, {'label': 'My Invoices', 'url': '/customer-portal/invoices/'}],
            'data': {'restricted': True},
        }
    bookings = customer.bookings.order_by('-booking_date')
    invoices = customer.invoices.exclude(status=Invoice.Status.CANCELLED)
    pending = invoices.aggregate(s=Sum('pending_amount'))['s'] or Decimal('0.00')
    billed = invoices.aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
    if intent == 'pending_customers':
        rows = [[i.invoice_number, str(i.invoice_date), f"Rs.{i.total_amount:.2f}", f"Rs.{i.pending_amount:.2f}", i.get_status_display()] for i in invoices.filter(pending_amount__gt=0)[:8]]
        return {
            'answer': f"For {customer.name}, total billed is Rs.{billed:.2f} and current outstanding balance is Rs.{pending:.2f}.",
            'table_headers': ['Invoice No', 'Date', 'Total', 'Pending', 'Status'],
            'table_rows': rows,
            'links': [{'label': 'My Invoices & Payments', 'url': '/customer-portal/invoices/'}],
            'data': {'total_billed': str(billed), 'pending': str(pending)},
        }
    rows = [[b.booking_id, str(b.booking_date), f"{b.pickup_address} -> {b.delivery_address}", b.get_status_display()] for b in bookings[:6]]
    return {
        'answer': f"Customer Summary for {customer.name}: {bookings.count()} total booking(s), Outstanding Balance = Rs.{pending:.2f}.",
        'table_headers': ['Booking ID', 'Date', 'Route', 'Status'],
        'table_rows': rows,
        'links': [{'label': 'My Bookings', 'url': '/customer-portal/bookings/'}, {'label': 'My Invoices', 'url': '/customer-portal/invoices/'}],
        'data': {'total_bookings': bookings.count(), 'outstanding': str(pending)},
    }


def _execute_staff_intent(request, intent):
    role = request.user.effective_role
    today = timezone.localdate()
    this_start, this_end = _month_bounds(today)
    prev_ref = this_start - timedelta(days=1)
    prev_start, prev_end = _month_bounds(prev_ref)

    # Transport Manager cannot view company-wide finance-only customer receivables or company net profit/cash summaries
    finance_only_intents = (
        'revenue_month',
        'net_profit_month',
        'top_vehicle_profit',
        'pending_customers',
        'monthly_summary',
        'compare_months',
    )
    if role == User.Role.TRANSPORT_MANAGER and intent in finance_only_intents:
        return {
            'answer': 'Financial revenue, customer receivables, and company net profit reports require Accountant, Admin, or Super Admin access. As Transport Manager, you can ask about trips, vehicles, drivers, or maintenance.',
            'table_headers': [],
            'table_rows': [],
            'links': [{'label': 'Trip Management', 'url': '/trips/'}, {'label': 'Maintenance Predictions', 'url': '/maintenance/predictions/'}],
            'data': {'restricted': True},
        }

    invoices_qs = scope_queryset_to_org(Invoice.objects.exclude(status=Invoice.Status.CANCELLED), request)
    expenses_qs = scope_queryset_to_org(Expense.objects.all(), request)
    trips_qs = scope_queryset_to_org(Trip.objects.all(), request)
    vehicles_qs = scope_queryset_to_org(Vehicle.objects.all(), request)
    drivers_qs = scope_queryset_to_org(Driver.objects.all(), request)

    if intent == 'revenue_month':
        rev = invoices_qs.filter(invoice_date__range=(this_start, this_end)).aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
        collected = scope_queryset_to_org(
            Payment.objects.filter(
                party_type=Payment.PartyType.CUSTOMER,
                status=Payment.Status.COMPLETED,
                payment_date__range=(this_start, this_end),
            ).exclude(payment_category=Payment.Category.REFUND),
            request,
        ).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
        cnt = invoices_qs.filter(invoice_date__range=(this_start, this_end)).count()
        return {
            'answer': f"This month ({today.strftime('%B %Y')}), total invoiced revenue is Rs.{rev:.2f} across {cnt} invoice(s), and cash collected is Rs.{collected:.2f}.",
            'table_headers': ['Metric', 'Amount'],
            'table_rows': [['Invoiced Revenue', f'Rs.{rev:.2f}'], ['Cash Collected', f'Rs.{collected:.2f}'], ['Invoices Count', str(cnt)]],
            'links': [{'label': 'Finance Dashboard', 'url': '/finance/dashboard/'}, {'label': 'Monthly Report', 'url': '/reports/monthly/'}],
            'data': {'invoiced_revenue': str(rev), 'cash_collected': str(collected), 'invoice_count': cnt},
        }

    if intent == 'net_profit_month':
        rev = invoices_qs.filter(invoice_date__range=(this_start, this_end)).aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
        exp = expenses_qs.filter(expense_date__range=(this_start, this_end)).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
        profit = rev - exp
        return {
            'answer': f"For {today.strftime('%B %Y')}: Total Revenue = Rs.{rev:.2f}, Total Expenses = Rs.{exp:.2f}, Net Profit = Rs.{profit:.2f}.",
            'table_headers': ['Metric', 'Value'],
            'table_rows': [['Revenue (This Month)', f'Rs.{rev:.2f}'], ['Expenses (This Month)', f'Rs.{exp:.2f}'], ['Net Profit', f'Rs.{profit:.2f}']],
            'links': [{'label': 'Profit & Loss Report', 'url': '/reports/profit_loss/'}, {'label': 'Finance Dashboard', 'url': '/finance/dashboard/'}],
            'data': {'revenue': str(rev), 'expenses': str(exp), 'net_profit': str(profit)},
        }

    if intent == 'top_vehicle_profit':
        rows = []
        for v in vehicles_qs:
            v_trips = v.trips.exclude(status=Trip.Status.CANCELLED)
            inc = sum((t.trip_income for t in v_trips), Decimal('0.00'))
            exp = expenses_qs.filter(vehicle=v).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
            rows.append((v, v_trips.count(), inc, exp, inc - exp))
        rows.sort(key=lambda x: x[4], reverse=True)
        if not rows:
            return {'answer': 'No vehicle records found.', 'table_headers': [], 'table_rows': [], 'links': [], 'data': {}}
        top = rows[0]
        return {
            'answer': f"Most profitable vehicle is {top[0].registration_number} ({top[0].name}) with Net Profit Rs.{top[4]:.2f} (Income Rs.{top[2]:.2f}, Expenses Rs.{top[3]:.2f} over {top[1]} trip(s)).",
            'table_headers': ['Vehicle', 'Trips', 'Income', 'Expenses', 'Net Profit'],
            'table_rows': [[r[0].registration_number, r[1], f'Rs.{r[2]:.2f}', f'Rs.{r[3]:.2f}', f'Rs.{r[4]:.2f}'] for r in rows[:6]],
            'links': [{'label': 'Vehicle-Wise Report', 'url': '/reports/vehicle_trips/'}, {'label': 'BI Analytics', 'url': '/reports/analytics/'}],
            'data': {'top_vehicle': top[0].registration_number, 'net_profit': str(top[4])},
        }

    if intent == 'top_maintenance_vehicle':
        maint_qs = scope_queryset_to_org(MaintenanceRecord.objects.all(), request)
        grouped = (
            maint_qs.values('vehicle__registration_number', 'vehicle__name')
            .annotate(total_cost=Sum('service_cost'), cnt=Count('id'))
            .order_by('-total_cost')
        )
        items = list(grouped[:6])
        if not items:
            return {'answer': 'No maintenance expense records found yet.', 'table_headers': [], 'table_rows': [], 'links': [{'label': 'Maintenance', 'url': '/maintenance/'}], 'data': {}}
        top = items[0]
        return {
            'answer': f"Highest maintenance expense vehicle is {top['vehicle__registration_number']} ({top['vehicle__name']}) with Rs.{top['total_cost']:.2f} across {top['cnt']} service record(s).",
            'table_headers': ['Vehicle', 'Service Records', 'Total Maintenance Cost'],
            'table_rows': [[i['vehicle__registration_number'], i['cnt'], f"Rs.{i['total_cost']:.2f}"] for i in items],
            'links': [{'label': 'Maintenance Report', 'url': '/reports/maintenance/'}, {'label': 'Maintenance Predictions', 'url': '/maintenance/predictions/'}],
            'data': {'top_vehicle': top['vehicle__registration_number'], 'cost': str(top['total_cost'])},
        }

    if intent == 'pending_customers':
        pending = (
            invoices_qs.filter(pending_amount__gt=0)
            .values('customer__name')
            .annotate(pending=Sum('pending_amount'), inv_count=Count('id'))
            .order_by('-pending')
        )
        items = list(pending[:8])
        total_pending = sum((i['pending'] for i in items), Decimal('0.00'))
        if not items:
            return {'answer': 'There are currently no customers with pending invoice balances.', 'table_headers': [], 'table_rows': [], 'links': [{'label': 'Invoices', 'url': '/finance/invoices/'}], 'data': {}}
        return {
            'answer': f"Found {len(items)} customer(s) with pending payments totaling Rs.{total_pending:.2f} (top customer: {items[0]['customer__name']} owing Rs.{items[0]['pending']:.2f}).",
            'table_headers': ['Customer', 'Pending Invoices', 'Outstanding Amount'],
            'table_rows': [[i['customer__name'], i['inv_count'], f"Rs.{i['pending']:.2f}"] for i in items],
            'links': [{'label': 'Pending Payment Report', 'url': '/reports/pending_payments/'}, {'label': 'Payment Reminders', 'url': '/finance/reminders/'}],
            'data': {'total_pending': str(total_pending), 'count': len(items)},
        }

    if intent == 'trips_month':
        m_trips = trips_qs.filter(created_at__date__range=(this_start, this_end))
        comp = m_trips.filter(status=Trip.Status.COMPLETED).count()
        active = m_trips.filter(status__in=Trip.ACTIVE_STATUSES).count()
        km = m_trips.filter(status=Trip.Status.COMPLETED).aggregate(s=Sum('total_distance'))['s'] or 0
        return {
            'answer': f"This month ({today.strftime('%B %Y')}), {comp} trip(s) were completed ({km} KM total) and {active} trip(s) are currently active.",
            'table_headers': ['Trip Status', 'Count'],
            'table_rows': [['Completed (This Month)', comp], ['Active / In Progress', active], ['Distance Covered', f'{km} KM']],
            'links': [{'label': 'Trips & Tracking', 'url': '/trips/'}, {'label': 'Trip Report', 'url': '/reports/trips/'}],
            'data': {'completed': comp, 'active': active, 'km': km},
        }

    if intent == 'top_drivers':
        rows = []
        for d in drivers_qs:
            dt = trips_qs.filter(driver=d, status=Trip.Status.COMPLETED)
            cnt = dt.count()
            km = dt.aggregate(s=Sum('total_distance'))['s'] or 0
            rows.append((d, cnt, km))
        rows.sort(key=lambda x: (x[1], x[2]), reverse=True)
        if not rows or rows[0][1] == 0:
            return {'answer': 'No completed driver trips recorded yet.', 'table_headers': [], 'table_rows': [], 'links': [{'label': 'Drivers', 'url': '/drivers/'}], 'data': {}}
        top = rows[0]
        return {
            'answer': f"Top performing driver is {top[0].full_name} with {top[1]} completed trip(s) covering {top[2]} KM.",
            'table_headers': ['Driver', 'Completed Trips', 'Total Distance'],
            'table_rows': [[r[0].full_name, r[1], f'{r[2]} KM'] for r in rows[:6]],
            'links': [{'label': 'Driver-Wise Report', 'url': '/reports/driver_trips/'}, {'label': 'BI Analytics', 'url': '/reports/analytics/'}],
            'data': {'top_driver': top[0].full_name, 'completed_trips': top[1]},
        }

    if intent == 'vehicles_needing_maintenance':
        alerts = []
        rules_cache = {}
        for v in vehicles_qs.exclude(status=Vehicle.Status.INACTIVE):
            if v.organization_id not in rules_cache:
                rules_cache[v.organization_id] = ensure_org_rules(v.organization)
            alerts.extend(evaluate_vehicle_predictions(v, rules=rules_cache[v.organization_id]))
        if not alerts:
            return {'answer': 'All active vehicles are within service and document renewal thresholds.', 'table_headers': [], 'table_rows': [], 'links': [{'label': 'Maintenance Predictions', 'url': '/maintenance/predictions/'}], 'data': {}}
        return {
            'answer': f"There are {len(alerts)} maintenance/renewal prediction alert(s) across your fleet ({sum(1 for a in alerts if a['level'] in ('overdue', 'due_today'))} urgent).",
            'table_headers': ['Vehicle', 'Rule', 'Alert Level', 'Due Date / KM'],
            'table_rows': [
                [a['vehicle'].registration_number, a['rule_name'], a['level_label'], f"{a['next_due_date'] or '-'} / {a['next_due_km'] or '-'} km"]
                for a in alerts[:8]
            ],
            'links': [{'label': 'Maintenance Predictions', 'url': '/maintenance/predictions/'}],
            'data': {'alert_count': len(alerts)},
        }

    if intent == 'monthly_summary':
        rows = []
        y, m = today.year, today.month
        buckets = []
        for _ in range(6):
            buckets.append((y, m))
            m -= 1
            if m == 0:
                m = 12
                y -= 1
        buckets.reverse()
        for yr, mo in buckets:
            inc = invoices_qs.filter(invoice_date__year=yr, invoice_date__month=mo).aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
            exp = expenses_qs.filter(expense_date__year=yr, expense_date__month=mo).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
            rows.append([date(yr, mo, 1).strftime('%b %Y'), f'Rs.{inc:.2f}', f'Rs.{exp:.2f}', f'Rs.{(inc - exp):.2f}'])
        return {
            'answer': 'Here is your 6-month revenue, expense, and net profit summary:',
            'table_headers': ['Month', 'Revenue', 'Expenses', 'Net Profit'],
            'table_rows': rows,
            'links': [{'label': 'Monthly Business Report', 'url': '/reports/monthly/'}, {'label': 'BI Analytics', 'url': '/reports/analytics/'}],
            'data': {'months': len(rows)},
        }

    if intent == 'compare_months':
        cur_rev = invoices_qs.filter(invoice_date__range=(this_start, this_end)).aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
        prv_rev = invoices_qs.filter(invoice_date__range=(prev_start, prev_end)).aggregate(s=Sum('total_amount'))['s'] or Decimal('0.00')
        cur_exp = expenses_qs.filter(expense_date__range=(this_start, this_end)).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
        prv_exp = expenses_qs.filter(expense_date__range=(prev_start, prev_end)).aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
        cur_trips = trips_qs.filter(status=Trip.Status.COMPLETED, created_at__date__range=(this_start, this_end)).count()
        prv_trips = trips_qs.filter(status=Trip.Status.COMPLETED, created_at__date__range=(prev_start, prev_end)).count()
        return {
            'answer': (
                f"Comparison ({today.strftime('%b %Y')} vs {prev_ref.strftime('%b %Y')}): "
                f"Revenue Rs.{cur_rev:.2f} vs Rs.{prv_rev:.2f}, Expenses Rs.{cur_exp:.2f} vs Rs.{prv_exp:.2f}, "
                f"Net Profit Rs.{(cur_rev - cur_exp):.2f} vs Rs.{(prv_rev - prv_exp):.2f}."
            ),
            'table_headers': ['Metric', today.strftime('%b %Y'), prev_ref.strftime('%b %Y')],
            'table_rows': [
                ['Revenue', f'Rs.{cur_rev:.2f}', f'Rs.{prv_rev:.2f}'],
                ['Expenses', f'Rs.{cur_exp:.2f}', f'Rs.{prv_exp:.2f}'],
                ['Net Profit', f'Rs.{(cur_rev - cur_exp):.2f}', f'Rs.{(prv_rev - prv_exp):.2f}'],
                ['Completed Trips', str(cur_trips), str(prv_trips)],
            ],
            'links': [{'label': 'BI Analytics', 'url': '/reports/analytics/'}, {'label': 'Monthly Report', 'url': '/reports/monthly/'}],
            'data': {'cur_rev': str(cur_rev), 'prev_rev': str(prv_rev)},
        }

    return {
        'answer': (
            "I could not match that question to a supported Smart-TMS query. "
            "Try asking about monthly revenue, net profit, vehicle profitability, maintenance expenses, "
            "pending customer payments, completed trips, top drivers, or vehicles needing maintenance."
        ),
        'table_headers': [],
        'table_rows': [],
        'links': [{'label': 'BI Analytics', 'url': '/reports/analytics/'}, {'label': 'Reports Center', 'url': '/reports/'}],
        'data': {'unmatched': True},
    }


def _refine_with_gemini(question, base_result):
    """Optionally polish/summarize verified backend metrics with Google Gemini without exposing PII/secrets."""
    api_key = getattr(settings, 'GEMINI_API_KEY', '')
    if not api_key or base_result.get('data', {}).get('restricted') or base_result.get('data', {}).get('unmatched'):
        return base_result['answer'], ChatMessage.Provider.RULE_BASED

    try:
        from google import genai
        client = genai.Client(api_key=api_key)
        safe_context = {
            'verified_summary': base_result['answer'],
            'headers': base_result['table_headers'],
            'rows': base_result['table_rows'][:10],
        }
        prompt = (
            "You are the Smart-TMS Transport Business Assistant. "
            "Answer the user's question concisely using ONLY the verified database facts provided below. "
            "Do not invent numbers or claim actions were executed.\n\n"
            f"Question: {question}\n"
            f"Verified Facts: {json.dumps(safe_context)}"
        )
        response = client.models.generate_content(
            model=getattr(settings, 'GEMINI_MODEL', 'gemini-2.5-flash'),
            contents=prompt,
        )
        text = (getattr(response, 'text', '') or '').strip()
        if text:
            return text, ChatMessage.Provider.GEMINI
    except Exception as exc:
        logger.warning('Gemini assistant fallback activated: %s', exc)
    return base_result['answer'], ChatMessage.Provider.RULE_BASED


def ask_business_assistant(request, question_text):
    """Process a natural-language question safely with RBAC, org isolation, and Gemini/Rule fallback."""
    question_clean = (question_text or '').strip()
    if not question_clean:
        return None

    org = getattr(request.user, 'organization', None)
    ChatMessage.objects.create(
        user=request.user,
        organization=org,
        sender=ChatMessage.SenderRole.USER,
        message=question_clean,
    )

    intent = _detect_intent(question_clean)
    if request.user.is_driver:
        base_result = _gather_driver_response(request, intent)
    elif request.user.is_customer:
        base_result = _gather_customer_response(request, intent)
    else:
        base_result = _execute_staff_intent(request, intent)

    final_answer, provider = _refine_with_gemini(question_clean, base_result)
    if provider == ChatMessage.Provider.RULE_BASED and not getattr(settings, 'GEMINI_API_KEY', ''):
        # Clear note only on unmatched/complex fallback if needed; keep concise for matched rule answers
        if base_result.get('data', {}).get('unmatched'):
            final_answer += ' (Note: Running in Rule-Based Fallback Mode because GEMINI_API_KEY is not configured.)'

    reply_msg = ChatMessage.objects.create(
        user=request.user,
        organization=org,
        sender=ChatMessage.SenderRole.ASSISTANT,
        message=final_answer,
        structured_data={
            'headers': base_result['table_headers'],
            'rows': base_result['table_rows'],
            'links': base_result['links'],
        },
        provider=provider,
    )
    return reply_msg
