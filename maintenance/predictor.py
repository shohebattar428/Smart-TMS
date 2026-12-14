from datetime import date, timedelta
from decimal import Decimal
from django.db.models import Count, Sum
from django.utils import timezone

from accounts.models import User
from maintenance.models import MaintenanceRecord, MaintenanceRuleConfig
from notifications.models import Notification
from notifications.services import notify_org_staff
from vehicles.models import Vehicle


DEFAULT_MAINTENANCE_RULES = [
    # (rule_code, interval_km, interval_days, due_soon_km, due_soon_days, upcoming_days, matching_types)
    (MaintenanceRuleConfig.RuleCode.ENGINE_OIL, 10000, 180, 1000, 15, 30, ['engine_oil', 'oil_change']),
    (MaintenanceRuleConfig.RuleCode.GENERAL_SERVICE, 15000, 180, 1000, 15, 30, ['servicing']),
    (MaintenanceRuleConfig.RuleCode.BRAKE_INSPECTION, 20000, 180, 1000, 15, 30, ['brake_inspection']),
    (MaintenanceRuleConfig.RuleCode.TYRE_SERVICE, 40000, 365, 2000, 20, 45, ['tyre_replacement']),
    (MaintenanceRuleConfig.RuleCode.BATTERY_INSPECTION, 30000, 365, 1500, 15, 30, ['battery_inspection']),
    (MaintenanceRuleConfig.RuleCode.INSURANCE_RENEWAL, 0, 365, 0, 15, 30, []),
    (MaintenanceRuleConfig.RuleCode.PUC_RENEWAL, 0, 180, 0, 15, 30, []),
    (MaintenanceRuleConfig.RuleCode.FITNESS_RENEWAL, 0, 365, 0, 15, 30, []),
    (MaintenanceRuleConfig.RuleCode.PERMIT_RENEWAL, 0, 365, 0, 15, 30, []),
]

RULE_TYPE_MAP = {row[0]: row[6] for row in DEFAULT_MAINTENANCE_RULES}

DOCUMENT_EXPIRY_FIELD_MAP = {
    MaintenanceRuleConfig.RuleCode.INSURANCE_RENEWAL: 'insurance_expiry',
    MaintenanceRuleConfig.RuleCode.PUC_RENEWAL: 'puc_expiry',
    MaintenanceRuleConfig.RuleCode.FITNESS_RENEWAL: 'fitness_expiry',
    MaintenanceRuleConfig.RuleCode.PERMIT_RENEWAL: 'permit_expiry',
}

ALERT_PRIORITY = {'overdue': 0, 'due_today': 1, 'due_soon': 2, 'upcoming': 3}
ALERT_LABELS = {
    'overdue': ('Overdue', 'bg-danger'),
    'due_today': ('Due Today', 'bg-danger-subtle text-danger'),
    'due_soon': ('Due Soon', 'bg-warning text-dark'),
    'upcoming': ('Upcoming', 'bg-info-subtle text-info-emphasis'),
}


def ensure_org_rules(organization):
    """Ensure all 9 rule configurations exist for an organization."""
    existing = {
        r.rule_code: r
        for r in MaintenanceRuleConfig.objects.filter(organization=organization)
    }
    rules = []
    for code, ikm, idays, dskm, dsdays, updays, _ in DEFAULT_MAINTENANCE_RULES:
        if code in existing:
            rules.append(existing[code])
        else:
            rules.append(MaintenanceRuleConfig.objects.create(
                organization=organization,
                rule_code=code,
                interval_km=ikm,
                interval_days=idays,
                due_soon_km=dskm,
                due_soon_days=dsdays,
                upcoming_days=updays,
            ))
    return rules


def _classify_date_and_km(today, next_due_date, next_due_km, current_odo, due_soon_days, due_soon_km, upcoming_days):
    """Determine highest-urgency alert category from date and odometer rules."""
    levels = []
    days_left = (next_due_date - today).days if next_due_date else None
    km_left = (next_due_km - current_odo) if (next_due_km is not None and next_due_km > 0) else None

    if days_left is not None:
        if days_left < 0:
            levels.append('overdue')
        elif days_left == 0:
            levels.append('due_today')
        elif days_left <= due_soon_days:
            levels.append('due_soon')
        elif days_left <= upcoming_days:
            levels.append('upcoming')

    if km_left is not None:
        if km_left < 0:
            levels.append('overdue')
        elif km_left == 0:
            levels.append('due_today')
        elif km_left <= due_soon_km:
            levels.append('due_soon')
        elif km_left <= due_soon_km * 2:
            levels.append('upcoming')

    if not levels:
        return None, days_left, km_left
    levels.sort(key=lambda lv: ALERT_PRIORITY[lv])
    return levels[0], days_left, km_left


def evaluate_vehicle_predictions(vehicle, rules=None):
    """
    Evaluate all active rule-based maintenance and document renewal predictions for a vehicle.
    Returns list of alert dicts sorted by urgency.
    """
    if vehicle.status == Vehicle.Status.INACTIVE:
        return []

    today = date.today()
    if rules is None:
        rules = ensure_org_rules(vehicle.organization)

    alerts = []
    current_odo = vehicle.current_odometer or 0

    for rule in rules:
        if not rule.is_active:
            continue

        # Document expiry rules
        if rule.rule_code in DOCUMENT_EXPIRY_FIELD_MAP:
            exp_field = DOCUMENT_EXPIRY_FIELD_MAP[rule.rule_code]
            exp_date = getattr(vehicle, exp_field)
            if not exp_date:
                continue
            level, days_left, _ = _classify_date_and_km(
                today, exp_date, None, current_odo,
                rule.due_soon_days, 0, rule.upcoming_days,
            )
            if level:
                label, badge = ALERT_LABELS[level]
                alerts.append({
                    'vehicle': vehicle,
                    'rule_code': rule.rule_code,
                    'rule_name': rule.get_rule_code_display(),
                    'category': 'Document Renewal',
                    'level': level,
                    'level_label': label,
                    'badge_class': badge,
                    'last_service_date': None,
                    'last_service_odo': None,
                    'current_odo': current_odo,
                    'km_since_service': None,
                    'next_due_date': exp_date,
                    'next_due_km': None,
                    'days_left': days_left,
                    'km_left': None,
                })
            continue

        # Mechanical / service interval rules
        matching_types = RULE_TYPE_MAP.get(rule.rule_code, [])
        last_rec = (
            vehicle.maintenance_records
            .filter(maintenance_type__in=matching_types, status=MaintenanceRecord.Status.COMPLETED)
            .order_by('-service_date', '-created_at')
            .first()
        )
        # Fallback to latest general servicing record if no type-specific history exists
        if last_rec is None and rule.rule_code == MaintenanceRuleConfig.RuleCode.GENERAL_SERVICE:
            last_rec = (
                vehicle.maintenance_records
                .filter(status=MaintenanceRecord.Status.COMPLETED)
                .order_by('-service_date', '-created_at')
                .first()
            )

        if last_rec:
            last_date = last_rec.service_date
            last_odo = last_rec.odometer_reading if last_rec.odometer_reading is not None else current_odo
            next_due_date = last_rec.next_service_date or (
                last_date + timedelta(days=rule.interval_days) if rule.interval_days > 0 else None
            )
            next_due_km = last_rec.next_service_km or (
                (last_odo + rule.interval_km) if rule.interval_km > 0 else None
            )
            km_since = max(current_odo - last_odo, 0)
        else:
            # No prior record: only evaluate mileage threshold if vehicle already exceeded interval_km
            last_date = None
            last_odo = 0
            next_due_date = None
            next_due_km = rule.interval_km if (rule.interval_km > 0 and current_odo > 0) else None
            km_since = current_odo

        level, days_left, km_left = _classify_date_and_km(
            today, next_due_date, next_due_km, current_odo,
            rule.due_soon_days, rule.due_soon_km, rule.upcoming_days,
        )
        if level:
            label, badge = ALERT_LABELS[level]
            alerts.append({
                'vehicle': vehicle,
                'rule_code': rule.rule_code,
                'rule_name': rule.get_rule_code_display(),
                'category': 'Service Prediction',
                'level': level,
                'level_label': label,
                'badge_class': badge,
                'last_service_date': last_date,
                'last_service_odo': last_odo,
                'current_odo': current_odo,
                'km_since_service': km_since,
                'next_due_date': next_due_date,
                'next_due_km': next_due_km,
                'days_left': days_left,
                'km_left': km_left,
            })

    alerts.sort(key=lambda a: (ALERT_PRIORITY[a['level']], a['days_left'] if a['days_left'] is not None else 9999))
    return alerts


def evaluate_and_notify_vehicle(vehicle):
    """Evaluate predictions for a single vehicle and send deduplicated notifications for urgent items."""
    alerts = evaluate_vehicle_predictions(vehicle)
    today_tag = date.today().strftime('%Y%m%d')
    created_count = 0
    for alert in alerts:
        if alert['level'] not in ('overdue', 'due_today', 'due_soon'):
            continue
        uk = f"maint_pred:{vehicle.pk}:{alert['rule_code']}:{alert['level']}:{today_tag}"
        parts = [f"Vehicle {vehicle.registration_number} ({vehicle.name}) - {alert['rule_name']} is {alert['level_label']}."]
        if alert['next_due_date']:
            parts.append(f"Due Date: {alert['next_due_date']}.")
        if alert['next_due_km']:
            parts.append(f"Due KM: {alert['next_due_km']} (Current: {alert['current_odo']} km).")
        created = notify_org_staff(
            organization=vehicle.organization,
            title=f"Maintenance {alert['level_label']}: {vehicle.registration_number} ({alert['rule_name']})",
            message=' '.join(parts),
            category=Notification.Category.MAINTENANCE if alert['category'] == 'Service Prediction' else Notification.Category.EXPIRY,
            link='/maintenance/predictions/',
            roles=(User.Role.ADMIN, User.Role.TRANSPORT_MANAGER),
            unique_key_prefix=uk,
            send_email=(alert['level'] in ('overdue', 'due_today')),
        )
        created_count += len(created)
    return created_count


def run_maintenance_prediction_alerts(organization=None):
    """Evaluate all active vehicles and send deduplicated maintenance/expiry notifications."""
    qs = Vehicle.objects.exclude(status=Vehicle.Status.INACTIVE).select_related('organization')
    if organization is not None:
        qs = qs.filter(organization=organization)
    total_notifications = 0
    for v in qs:
        total_notifications += evaluate_and_notify_vehicle(v)
    return total_notifications


def get_repeated_issue_vehicles(vehicles_qs, days=90, min_count=3):
    """Identify vehicles with repeated maintenance records in the recent window."""
    cutoff = date.today() - timedelta(days=days)
    return (
        vehicles_qs
        .filter(maintenance_records__service_date__gte=cutoff)
        .annotate(
            recent_issues=Count('maintenance_records'),
            recent_cost=Sum('maintenance_records__service_cost'),
        )
        .filter(recent_issues__gte=min_count)
        .order_by('-recent_issues', '-recent_cost')
    )
