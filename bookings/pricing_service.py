"""
Authoritative server-side Decimal pricing, vehicle eligibility, schedule conflict,
delivery priority feasibility, and booking timeline/cancellation policy services.
"""

from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Q
from django.utils import timezone

from bookings.models import Booking
from drivers.models import Driver
from maintenance.models import MaintenanceRecord
from trips.models import Trip
from vehicles.models import Vehicle

TWO_DP = Decimal('0.01')


def _q2(value):
    return Decimal(value or '0.00').quantize(TWO_DP, rounding=ROUND_HALF_UP)


def compute_weight_in_tons(weight, weight_unit):
    w = Decimal(weight or '0.00')
    if w < 0:
        w = Decimal('0.00')
    if weight_unit == Booking.WeightUnit.KG:
        return (w / Decimal('1000')).quantize(Decimal('0.001'), rounding=ROUND_HALF_UP)
    return w.quantize(Decimal('0.001'), rounding=ROUND_HALF_UP)


def resolve_active_pricing_config(organization, target_date=None):
    """
    Resolve the active TransportPricingConfig for an organization on `target_date`.
    Returns None when the organization has not configured any active pricing rule.
    """
    if not organization:
        return None
    target = target_date or timezone.localdate()
    qs = organization.pricing_configs.filter(is_active=True).prefetch_related('category_rates')
    dated = qs.filter(
        Q(effective_from__isnull=True) | Q(effective_from__lte=target),
        Q(effective_to__isnull=True) | Q(effective_to__gte=target),
    ).order_by('-effective_from', '-updated_at')
    return dated.first()


def resolve_vehicle_rates(vehicle, config):
    """
    Determine authoritative (base_rate, per_km_rate, min_charge, loading_fee, unloading_fee, has_configured_rate)
    for a vehicle within an organization's pricing config. Never invents rates if unconfigured.
    """
    if config is None:
        if vehicle and any(
            v is not None for v in (vehicle.base_rate_override, vehicle.per_km_rate_override, vehicle.min_charge_override)
        ):
            return {
                'base_rate': _q2(vehicle.base_rate_override or Decimal('0.00')),
                'per_km_rate': _q2(vehicle.per_km_rate_override or Decimal('0.00')),
                'min_charge': _q2(vehicle.min_charge_override or Decimal('0.00')),
                'loading_fee': Decimal('0.00'),
                'unloading_fee': Decimal('0.00'),
                'has_configured_rate': True,
                'source': 'vehicle_override',
            }
        return {
            'base_rate': Decimal('0.00'),
            'per_km_rate': Decimal('0.00'),
            'min_charge': Decimal('0.00'),
            'loading_fee': Decimal('0.00'),
            'unloading_fee': Decimal('0.00'),
            'has_configured_rate': False,
            'source': 'unconfigured',
        }

    cat_rate = None
    if vehicle:
        cat_rate = config.category_rates.filter(vehicle_type=vehicle.vehicle_type, is_active=True).first()

    base_rate = (
        vehicle.base_rate_override
        if vehicle and vehicle.base_rate_override is not None
        else (cat_rate.base_rate if cat_rate else config.default_base_rate)
    )
    per_km_rate = (
        vehicle.per_km_rate_override
        if vehicle and vehicle.per_km_rate_override is not None
        else (cat_rate.per_km_rate if cat_rate else config.default_per_km_rate)
    )
    min_charge = (
        vehicle.min_charge_override
        if vehicle and vehicle.min_charge_override is not None
        else (cat_rate.min_booking_charge if cat_rate else config.default_min_charge)
    )
    loading_fee = cat_rate.loading_charge if cat_rate else config.loading_fee
    unloading_fee = cat_rate.unloading_charge if cat_rate else config.unloading_fee

    source = 'vehicle_override' if (
        vehicle and any(v is not None for v in (vehicle.base_rate_override, vehicle.per_km_rate_override, vehicle.min_charge_override))
    ) else ('category_rate' if cat_rate else 'org_default')

    return {
        'base_rate': _q2(base_rate),
        'per_km_rate': _q2(per_km_rate),
        'min_charge': _q2(min_charge),
        'loading_fee': _q2(loading_fee),
        'unloading_fee': _q2(unloading_fee),
        'has_configured_rate': True,
        'source': source,
    }


def _dates_overlap(start_a, end_a, start_b, end_b):
    end_a = end_a or start_a
    end_b = end_b or start_b
    if not start_a or not start_b:
        return False
    return start_a <= end_b and start_b <= end_a


def evaluate_vehicle_eligibility(
    vehicle,
    *,
    required_weight_tons=Decimal('0'),
    required_volume_cbm=None,
    goods_category='general',
    pickup_date=None,
    expected_delivery_date=None,
    delivery_priority='standard',
    exclude_booking_pk=None,
):
    """
    Validate capacity, volume, goods compatibility, vehicle status, active trips,
    maintenance conflicts, booking schedule overlaps, and priority capability.
    """
    reasons = []
    if not vehicle:
        return {'eligible': False, 'reasons': ['Invalid vehicle selection.'], 'priority_supported': False}

    if vehicle.status != Vehicle.Status.AVAILABLE:
        reasons.append(f'Vehicle is currently {vehicle.get_status_display()}.')

    if required_weight_tons and vehicle.capacity_tons and vehicle.capacity_tons > Decimal('0.00'):
        if required_weight_tons > vehicle.capacity_tons:
            reasons.append(
                f'Declared weight ({required_weight_tons} T) exceeds capacity ({vehicle.capacity_tons} T).'
            )

    if required_volume_cbm and vehicle.cargo_volume_cbm and vehicle.cargo_volume_cbm > Decimal('0.00'):
        if Decimal(required_volume_cbm) > vehicle.cargo_volume_cbm:
            reasons.append(
                f'Cargo volume ({required_volume_cbm} CBM) exceeds cargo hold ({vehicle.cargo_volume_cbm} CBM).'
            )

    if vehicle.suitable_goods_categories:
        allowed_cats = {c.strip().lower() for c in vehicle.suitable_goods_categories.split(',') if c.strip()}
        if allowed_cats and goods_category and goods_category.lower() not in allowed_cats:
            reasons.append('Vehicle body is not configured for this goods category.')

    # Active trip check
    active_trips = Trip.objects.filter(vehicle=vehicle, status__in=Trip.ACTIVE_STATUSES)
    if exclude_booking_pk:
        active_trips = active_trips.exclude(booking_id=exclude_booking_pk)
    if active_trips.exists():
        reasons.append('Vehicle is currently committed to an active dispatch.')

    # Maintenance conflict check
    target_start = pickup_date or timezone.localdate()
    target_end = expected_delivery_date or target_start
    maint_qs = MaintenanceRecord.objects.filter(
        vehicle=vehicle,
        status__in=[MaintenanceRecord.Status.SCHEDULED, MaintenanceRecord.Status.IN_PROGRESS],
    )
    for m in maint_qs:
        if m.status == MaintenanceRecord.Status.IN_PROGRESS or _dates_overlap(m.service_date, m.service_date, target_start, target_end):
            reasons.append('Vehicle has scheduled/ongoing maintenance during this window.')
            break

    # Overlapping booking check (assigned or requested by customer)
    booking_qs = Booking.objects.filter(
        organization=vehicle.organization,
    ).filter(
        Q(assigned_vehicle=vehicle) | Q(requested_vehicle=vehicle)
    ).exclude(
        status__in=[Booking.Status.CANCELLED, Booking.Status.DELIVERED]
    )
    if exclude_booking_pk:
        booking_qs = booking_qs.exclude(pk=exclude_booking_pk)
    for other in booking_qs:
        other_start = other.pickup_date or other.booking_date
        other_end = other.expected_delivery_date or other_start
        if _dates_overlap(target_start, target_end, other_start, other_end):
            reasons.append('Vehicle already reserved for an overlapping booking schedule.')
            break

    priority_supported = True
    if delivery_priority == Booking.DeliveryPriority.EARLY and not vehicle.supports_early_delivery:
        priority_supported = False
        reasons.append('Selected vehicle does not support Early Delivery priority.')
    elif delivery_priority == Booking.DeliveryPriority.EXPRESS and not vehicle.supports_express_delivery:
        priority_supported = False
        reasons.append('Selected vehicle does not support Express / Urgent priority.')

    return {
        'eligible': len(reasons) == 0,
        'reasons': reasons,
        'priority_supported': priority_supported,
    }


def _estimate_transit_hours(distance_km, speed_kmph, handling_buffer_hours=2):
    dist = Decimal(distance_km or '0')
    spd = max(Decimal(speed_kmph or 40), Decimal('15'))
    if dist <= 0:
        return None
    transit = (dist / spd).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)
    return float(transit) + handling_buffer_hours


def evaluate_delivery_priority_options(
    organization,
    *,
    distance_km=None,
    pickup_date=None,
    expected_delivery_date=None,
    vehicle=None,
    config=None,
):
    """
    Evaluate all 4 delivery preferences with operational feasibility checks:
    available compliant drivers, branch/org vehicle capabilities, lead time, and surcharges.
    """
    today = timezone.localdate()
    now = timezone.localtime()
    p_date = pickup_date or today
    if config is None:
        config = resolve_active_pricing_config(organization, p_date)

    compliant_drivers_count = Driver.objects.filter(
        organization=organization,
        status=Driver.Status.AVAILABLE,
    ).filter(
        Q(licence_expiry__isnull=True) | Q(licence_expiry__gte=p_date)
    ).count() if organization else 0

    base_speed = Decimal(config.standard_avg_speed_kmph if config else 40)
    early_mult = config.early_speed_multiplier if config else Decimal('1.25')
    express_mult = config.express_speed_multiplier if config else Decimal('1.45')
    require_driver = config.require_available_driver_for_priority if config else True

    early_surcharge = _q2(config.early_delivery_surcharge) if config else Decimal('0.00')
    express_surcharge = _q2(config.express_delivery_surcharge) if config else Decimal('0.00')
    scheduled_surcharge = _q2(config.scheduled_delivery_surcharge) if config else Decimal('0.00')

    pickup_base_dt = timezone.make_aware(datetime.combine(p_date, datetime.min.time().replace(hour=9, minute=0)))
    if p_date == today and now > pickup_base_dt:
        pickup_base_dt = now + timedelta(hours=2)

    options = []
    specs = [
        (
            Booking.DeliveryPriority.STANDARD,
            'Standard Delivery',
            Decimal('0.00'),
            base_speed,
            'Economical dispatch within normal operational schedules.',
            True,
            '',
        ),
        (
            Booking.DeliveryPriority.EARLY,
            'Early Delivery',
            early_surcharge,
            base_speed * early_mult,
            'Prioritized dispatch & faster transit slot.',
            (not vehicle or vehicle.supports_early_delivery) and (not require_driver or compliant_drivers_count > 0),
            (
                'Selected vehicle does not support Early Delivery.'
                if vehicle and not vehicle.supports_early_delivery
                else (
                    'No compliant driver is currently free for priority Early dispatch — choose Standard or Scheduled.'
                    if require_driver and compliant_drivers_count == 0
                    else ''
                )
            ),
        ),
        (
            Booking.DeliveryPriority.EXPRESS,
            'Express / Urgent Delivery',
            express_surcharge,
            base_speed * express_mult,
            'Dedicated urgent dispatch with top route priority.',
            (not vehicle or vehicle.supports_express_delivery) and (not require_driver or compliant_drivers_count > 0),
            (
                'Selected vehicle does not support Express Delivery.'
                if vehicle and not vehicle.supports_express_delivery
                else (
                    'No compliant driver is currently free for Express dispatch — choose Standard or Scheduled.'
                    if require_driver and compliant_drivers_count == 0
                    else ''
                )
            ),
        ),
        (
            Booking.DeliveryPriority.SCHEDULED,
            'Scheduled Delivery',
            scheduled_surcharge,
            base_speed,
            'Reserved delivery window aligned to your requested expected date.',
            True,
            '',
        ),
    ]

    for code, label, surcharge, eff_speed, desc, available, reason in specs:
        est_hours = _estimate_transit_hours(distance_km, eff_speed)
        if est_hours is not None:
            est_dt = pickup_base_dt + timedelta(hours=est_hours)
            est_dt_iso = est_dt.isoformat()
            est_dt_display = est_dt.strftime('%d %b %Y, %I:%M %p')
        else:
            est_dt_iso = ''
            est_dt_display = 'Enter route distance to estimate arrival'

        if available and expected_delivery_date and est_hours is not None:
            est_arrival_date = (pickup_base_dt + timedelta(hours=est_hours)).date()
            if expected_delivery_date < p_date:
                available = False
                reason = 'Expected delivery date cannot precede pickup date.'
            elif code in (Booking.DeliveryPriority.EARLY, Booking.DeliveryPriority.EXPRESS) and expected_delivery_date < est_arrival_date:
                reason = (
                    f'Estimated arrival is {est_dt_display}; dispatch will review tight deadline.'
                )

        options.append({
            'code': code,
            'label': label,
            'surcharge': str(_q2(surcharge)),
            'available': available,
            'unavailable_reason': reason,
            'description': desc,
            'estimated_hours': round(est_hours, 1) if est_hours is not None else None,
            'estimated_delivery_iso': est_dt_iso,
            'estimated_delivery_display': est_dt_display,
        })

    return options


def calculate_booking_pricing(
    *,
    organization,
    vehicle=None,
    distance_km=None,
    weight=Decimal('0.00'),
    weight_unit=Booking.WeightUnit.TONS,
    is_fragile=False,
    loading_required=True,
    unloading_required=True,
    extra_stops_count=0,
    waiting_hours=Decimal('0.00'),
    delivery_priority=Booking.DeliveryPriority.STANDARD,
    pickup_date=None,
    config=None,
):
    """
    Server-authoritative Decimal cost calculator.
    Never trusts client prices; returns deterministic itemized Decimal breakdown.
    """
    if config is None:
        config = resolve_active_pricing_config(organization, pickup_date)

    rate_info = resolve_vehicle_rates(vehicle, config)
    dist = max(Decimal(distance_km or '0.00'), Decimal('0.00'))
    weight_tons = compute_weight_in_tons(weight, weight_unit)
    stops = max(int(extra_stops_count or 0), 0)
    wait_hrs = max(Decimal(waiting_hours or '0.00'), Decimal('0.00'))

    if not rate_info['has_configured_rate']:
        breakdown = {
            'pricing_configured': False,
            'pricing_is_estimated': True,
            'rate_source': 'unconfigured',
            'currency': 'INR',
            'distance_km': str(_q2(dist)),
            'base_rate': '0.00',
            'per_km_rate': '0.00',
            'min_booking_charge': '0.00',
            'min_charge_applied': False,
            'transport_charges': '0.00',
            'loading_charges': '0.00',
            'unloading_charges': '0.00',
            'priority_surcharge': '0.00',
            'handling_charges': '0.00',
            'waiting_charges': '0.00',
            'extra_stop_charges': '0.00',
            'estimated_toll_charges': '0.00',
            'discount_amount': '0.00',
            'subtotal': '0.00',
            'tax_rate_percent': str(_q2(organization.default_gst_rate if organization else Decimal('0.00'))),
            'tax_amount': '0.00',
            'estimated_total': '0.00',
            'note': 'Commercial rate card not yet configured for this company. Dispatch will confirm final pricing.',
        }
        return {
            'decimals': {
                'transport_charges': Decimal('0.00'),
                'loading_charges': Decimal('0.00'),
                'unloading_charges': Decimal('0.00'),
                'priority_surcharge': Decimal('0.00'),
                'handling_charges': Decimal('0.00'),
                'waiting_charges': Decimal('0.00'),
                'extra_stop_charges': Decimal('0.00'),
                'estimated_toll_charges': Decimal('0.00'),
                'discount_amount': Decimal('0.00'),
                'tax_amount': Decimal('0.00'),
                'estimated_total': Decimal('0.00'),
            },
            'snapshot': breakdown,
        }

    base_rate = rate_info['base_rate']
    per_km_rate = rate_info['per_km_rate']
    min_charge = rate_info['min_charge']

    raw_transport = _q2(base_rate + (per_km_rate * dist))
    min_charge_applied = raw_transport < min_charge
    transport_charges = _q2(max(raw_transport, min_charge))

    loading_charges = rate_info['loading_fee'] if loading_required else Decimal('0.00')
    unloading_charges = rate_info['unloading_fee'] if unloading_required else Decimal('0.00')

    priority_surcharge = Decimal('0.00')
    if config:
        if delivery_priority == Booking.DeliveryPriority.EARLY:
            priority_surcharge = _q2(config.early_delivery_surcharge)
        elif delivery_priority == Booking.DeliveryPriority.EXPRESS:
            priority_surcharge = _q2(config.express_delivery_surcharge)
        elif delivery_priority == Booking.DeliveryPriority.SCHEDULED:
            priority_surcharge = _q2(config.scheduled_delivery_surcharge)

    handling_charges = _q2(config.fragile_handling_fee) if (config and is_fragile) else Decimal('0.00')
    waiting_charges = _q2(wait_hrs * config.waiting_charge_per_hour) if (config and wait_hrs > 0) else Decimal('0.00')
    extra_stop_charges = _q2(Decimal(stops) * config.extra_stop_charge) if (config and stops > 0) else Decimal('0.00')
    estimated_toll_charges = _q2(dist * config.toll_rate_per_km) if (config and dist > 0) else Decimal('0.00')

    pre_discount = _q2(
        transport_charges
        + loading_charges
        + unloading_charges
        + priority_surcharge
        + handling_charges
        + waiting_charges
        + extra_stop_charges
        + estimated_toll_charges
    )

    discount_amount = Decimal('0.00')
    if config and config.bulk_discount_percent > Decimal('0.00') and weight_tons >= config.bulk_weight_threshold_tons:
        discount_amount = _q2(pre_discount * config.bulk_discount_percent / Decimal('100'))

    subtotal = _q2(max(pre_discount - discount_amount, Decimal('0.00')))
    tax_rate = (
        config.tax_rate_percent
        if config is not None
        else (organization.default_gst_rate if organization else Decimal('5.00'))
    )
    tax_amount = _q2(subtotal * _q2(tax_rate) / Decimal('100'))
    estimated_total = _q2(subtotal + tax_amount)

    snapshot = {
        'pricing_configured': True,
        'pricing_is_estimated': True,
        'rate_source': rate_info['source'],
        'config_name': config.name if config else 'Vehicle Rate',
        'currency': 'INR',
        'distance_km': str(_q2(dist)),
        'base_rate': str(base_rate),
        'per_km_rate': str(per_km_rate),
        'min_booking_charge': str(min_charge),
        'min_charge_applied': min_charge_applied,
        'transport_charges': str(transport_charges),
        'loading_charges': str(loading_charges),
        'unloading_charges': str(unloading_charges),
        'priority_surcharge': str(priority_surcharge),
        'handling_charges': str(handling_charges),
        'waiting_charges': str(waiting_charges),
        'extra_stop_charges': str(extra_stop_charges),
        'estimated_toll_charges': str(estimated_toll_charges),
        'discount_amount': str(discount_amount),
        'subtotal': str(subtotal),
        'tax_rate_percent': str(_q2(tax_rate)),
        'tax_amount': str(tax_amount),
        'estimated_total': str(estimated_total),
        'note': 'Estimated cost based on declared route, distance, and tariff. Final invoice reflects actual dispatch metrics.',
    }
    return {
        'decimals': {
            'transport_charges': transport_charges,
            'loading_charges': loading_charges,
            'unloading_charges': unloading_charges,
            'priority_surcharge': priority_surcharge,
            'handling_charges': handling_charges,
            'waiting_charges': waiting_charges,
            'extra_stop_charges': extra_stop_charges,
            'estimated_toll_charges': estimated_toll_charges,
            'discount_amount': discount_amount,
            'tax_amount': tax_amount,
            'estimated_total': estimated_total,
        },
        'snapshot': snapshot,
    }


def _mask_registration(reg_no):
    s = (reg_no or '').strip()
    if len(s) <= 4:
        return s
    return f"{s[:2]}••{s[-4:]}"


def get_eligible_vehicles_for_customer(
    organization,
    *,
    distance_km=None,
    weight=Decimal('0.00'),
    weight_unit=Booking.WeightUnit.TONS,
    cargo_volume_cbm=None,
    goods_category='general',
    is_fragile=False,
    loading_required=True,
    unloading_required=True,
    extra_stops_count=0,
    delivery_priority=Booking.DeliveryPriority.STANDARD,
    pickup_date=None,
    expected_delivery_date=None,
    exclude_booking_pk=None,
):
    """
    Return (eligible_cards, excluded_count) without exposing confidential owner/company data.
    """
    if not organization:
        return [], 0

    weight_tons = compute_weight_in_tons(weight, weight_unit)
    config = resolve_active_pricing_config(organization, pickup_date)
    vehicles = Vehicle.objects.filter(
        organization=organization,
        status=Vehicle.Status.AVAILABLE,
    ).order_by('capacity_tons', 'name')

    cards = []
    excluded_count = 0
    speed_base = Decimal(config.standard_avg_speed_kmph if config else 40)
    if delivery_priority == Booking.DeliveryPriority.EARLY and config:
        speed_eff = speed_base * config.early_speed_multiplier
    elif delivery_priority == Booking.DeliveryPriority.EXPRESS and config:
        speed_eff = speed_base * config.express_speed_multiplier
    else:
        speed_eff = speed_base

    for v in vehicles:
        elig = evaluate_vehicle_eligibility(
            v,
            required_weight_tons=weight_tons,
            required_volume_cbm=cargo_volume_cbm,
            goods_category=goods_category,
            pickup_date=pickup_date,
            expected_delivery_date=expected_delivery_date,
            delivery_priority=delivery_priority,
            exclude_booking_pk=exclude_booking_pk,
        )
        if not elig['eligible']:
            excluded_count += 1
            continue

        pricing = calculate_booking_pricing(
            organization=organization,
            vehicle=v,
            distance_km=distance_km,
            weight=weight,
            weight_unit=weight_unit,
            is_fragile=is_fragile,
            loading_required=loading_required,
            unloading_required=unloading_required,
            extra_stops_count=extra_stops_count,
            delivery_priority=delivery_priority,
            pickup_date=pickup_date,
            config=config,
        )
        snap = pricing['snapshot']
        est_hours = _estimate_transit_hours(distance_km, speed_eff)
        cards.append({
            'id': v.pk,
            'name': v.name,
            'vehicle_type': v.vehicle_type,
            'vehicle_type_label': v.get_vehicle_type_display(),
            'body_type': v.body_type or v.get_vehicle_type_display(),
            'masked_registration': _mask_registration(v.registration_number),
            'capacity_tons': str(v.capacity_tons),
            'capacity_kg': str((v.capacity_tons * Decimal('1000')).quantize(Decimal('1'))),
            'cargo_volume_cbm': str(v.cargo_volume_cbm) if v.cargo_volume_cbm is not None else '',
            'suitable_goods': v.suitable_goods_categories or 'All standard commercial cargo',
            'image_url': v.image.url if v.image else '',
            'supports_early': v.supports_early_delivery,
            'supports_express': v.supports_express_delivery,
            'base_rate': snap['base_rate'],
            'per_km_rate': snap['per_km_rate'],
            'min_booking_charge': snap['min_booking_charge'],
            'estimated_total': snap['estimated_total'],
            'pricing_configured': snap['pricing_configured'],
            'estimated_hours': round(est_hours, 1) if est_hours is not None else None,
            'pricing_snapshot': snap,
        })

    return cards, excluded_count


def compute_cancellation_policy_state(booking, config=None):
    """Evaluate allowed customer cancellation actions and applicable fees."""
    if config is None:
        config = resolve_active_pricing_config(booking.organization, booking.pickup_date or booking.booking_date)

    pending_fee = _q2(config.pending_cancellation_fee) if config else Decimal('0.00')
    confirmed_fee = _q2(config.confirmed_cancellation_fee) if config else Decimal('0.00')
    policy_text = (
        config.cancellation_policy_text
        if config and config.cancellation_policy_text
        else (
            'Pending bookings can be cancelled before dispatch confirmation. '
            'Confirmed or vehicle-assigned bookings require staff review.'
        )
    )

    has_active_trip = booking.trips.exclude(status=Trip.Status.CANCELLED).exists()
    has_pending_cancel_req = booking.change_requests.filter(
        request_type='cancellation',
        status='pending',
    ).exists()

    if booking.status in (Booking.Status.DELIVERED, Booking.Status.CANCELLED):
        return {
            'mode': 'blocked',
            'reason': f'{booking.get_status_display()} bookings cannot be cancelled.',
            'applicable_fee': Decimal('0.00'),
            'policy_text': policy_text,
        }
    if booking.status == Booking.Status.IN_TRANSIT or has_active_trip:
        return {
            'mode': 'blocked',
            'reason': 'Shipments already dispatched or in transit cannot be cancelled self-service. Contact support.',
            'applicable_fee': confirmed_fee,
            'policy_text': policy_text,
        }
    if has_pending_cancel_req:
        return {
            'mode': 'pending_request',
            'reason': 'A cancellation request is already awaiting dispatch review.',
            'applicable_fee': confirmed_fee,
            'policy_text': policy_text,
        }
    if booking.status == Booking.Status.PENDING:
        return {
            'mode': 'direct',
            'reason': 'This booking is still pending review and can be cancelled immediately.',
            'applicable_fee': pending_fee,
            'policy_text': policy_text,
        }
    return {
        'mode': 'request',
        'reason': 'Booking is confirmed/assigned. Submitting here creates a cancellation request for dispatch approval.',
        'applicable_fee': confirmed_fee,
        'policy_text': policy_text,
    }


def build_booking_timeline(booking, trips=None):
    """
    Build truthful booking lifecycle steps backed strictly by recorded statuses/timestamps.
    Never invents completion dates.
    """
    if trips is None:
        trips = list(booking.trips.select_related('vehicle', 'driver').order_by('-created_at'))
    latest_trip = trips[0] if trips else None

    if booking.status == Booking.Status.CANCELLED:
        return [
            {'key': 'submitted', 'label': 'Booking Submitted', 'icon': 'bi-journal-check', 'state': 'done', 'meta': booking.created_at.strftime('%d %b %Y, %H:%M')},
            {'key': 'cancelled', 'label': 'Booking Cancelled', 'icon': 'bi-x-octagon-fill', 'state': 'cancelled', 'meta': booking.cancellation_reason or 'Cancelled'},
        ]

    status_rank = {
        Booking.Status.PENDING: 1,
        Booking.Status.CONFIRMED: 2,
        Booking.Status.VEHICLE_ASSIGNED: 3,
        Booking.Status.IN_TRANSIT: 5,
        Booking.Status.DELIVERED: 8,
    }
    rank = status_rank.get(booking.status, 1)
    trip_status = latest_trip.status if latest_trip else ''

    is_confirmed = rank >= 2
    has_vehicle = bool(booking.assigned_vehicle_id) or rank >= 3
    has_driver = bool(booking.assigned_driver_id) or (latest_trip and bool(latest_trip.driver_id))
    trip_scheduled = bool(latest_trip and trip_status != Trip.Status.CANCELLED)
    picked_up = trip_status in (Trip.Status.LOADING, Trip.Status.IN_TRANSIT, Trip.Status.UNLOADING, Trip.Status.COMPLETED) or rank >= 5
    in_transit = trip_status in (Trip.Status.IN_TRANSIT, Trip.Status.UNLOADING, Trip.Status.COMPLETED) or rank >= 5
    unloading = trip_status in (Trip.Status.UNLOADING, Trip.Status.COMPLETED) or rank >= 8
    delivered = booking.status == Booking.Status.DELIVERED or trip_status == Trip.Status.COMPLETED

    steps = [
        {
            'key': 'submitted',
            'label': 'Submitted',
            'icon': 'bi-journal-check',
            'state': 'done',
            'meta': booking.created_at.strftime('%d %b, %H:%M'),
        },
        {
            'key': 'confirmed',
            'label': 'Confirmed',
            'icon': 'bi-check2-circle',
            'state': 'done' if is_confirmed else 'active',
            'meta': 'Dispatch approved' if is_confirmed else 'Awaiting review',
        },
        {
            'key': 'vehicle',
            'label': 'Vehicle & Driver',
            'icon': 'bi-truck',
            'state': 'done' if (has_vehicle and has_driver) else ('active' if is_confirmed else 'pending'),
            'meta': booking.assigned_vehicle.registration_number if booking.assigned_vehicle else ('Assigned' if has_vehicle else 'Pending assignment'),
        },
        {
            'key': 'loading',
            'label': 'Pickup & Loading',
            'icon': 'bi-box-seam',
            'state': 'done' if in_transit else ('active' if (trip_scheduled or picked_up) else 'pending'),
            'meta': latest_trip.start_time.strftime('%d %b, %H:%M') if (latest_trip and latest_trip.start_time) else (booking.pickup_date.strftime('%d %b') if booking.pickup_date else 'Scheduled'),
        },
        {
            'key': 'in_transit',
            'label': 'In Transit',
            'icon': 'bi-signpost-split',
            'state': 'done' if delivered else ('active' if in_transit else 'pending'),
            'meta': latest_trip.trip_id if latest_trip and in_transit else 'Pending dispatch',
        },
        {
            'key': 'out_for_delivery',
            'label': 'Unloading / Final Mile',
            'icon': 'bi-geo-alt',
            'state': 'done' if delivered else ('active' if unloading else 'pending'),
            'meta': 'Unloading at destination' if trip_status == Trip.Status.UNLOADING else ('Arrived' if delivered else 'Pending'),
        },
        {
            'key': 'delivered',
            'label': 'Delivered',
            'icon': 'bi-patch-check-fill',
            'state': 'done' if delivered else 'pending',
            'meta': latest_trip.actual_arrival.strftime('%d %b %Y, %H:%M') if (latest_trip and latest_trip.actual_arrival) else ('Completed' if delivered else 'Pending'),
        },
    ]
    return steps
