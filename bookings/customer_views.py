"""
Customer Portal views for the upgraded Smart-TMS booking configuration wizard,
authoritative quote API, drafts, repeat booking, modification/cancellation
workflows, private document uploads, live tracking, and multi-aspect reviews.
"""

import json
import math
from decimal import Decimal

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from accounts.models import ActivityLog, User
from accounts.permissions import requires_email_verification, role_required
from accounts.utils import (
    ALLOWED_DOCUMENT_EXTENSIONS,
    log_activity,
    parse_date_safe,
    parse_decimal,
    parse_int,
    safe_get_by_pk,
    validate_uploaded_file,
)
from bookings.models import (
    Booking,
    BookingChangeRequest,
    BookingDocument,
    BookingDraft,
    CustomerFavoriteRoute,
    CustomerFeedback,
)
from bookings.pricing_service import (
    build_booking_timeline,
    calculate_booking_pricing,
    compute_cancellation_policy_state,
    compute_weight_in_tons,
    evaluate_delivery_priority_options,
    evaluate_vehicle_eligibility,
    get_eligible_vehicles_for_customer,
    resolve_active_pricing_config,
)
from customers.models import Customer
from notifications.models import Notification
from notifications.services import notify_org_staff, notify_user
from trips.services import compute_gps_freshness
from vehicles.models import Vehicle


def _get_customer_for_user(user):
    return Customer.objects.filter(user=user).select_related('organization', 'branch').first()


def _haversine_km(lat1, lng1, lat2, lng2):
    if None in (lat1, lng1, lat2, lng2):
        return None
    r = 6371.0
    p1, p2 = math.radians(float(lat1)), math.radians(float(lat2))
    dp = math.radians(float(lat2) - float(lat1))
    dl = math.radians(float(lng2) - float(lng1))
    a = min(1.0, max(0.0, math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2))
    return Decimal(str(round(2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 2)))


def _parse_bool(val, default=False):
    if val is None:
        return default
    return str(val).strip().lower() in ('1', 'true', 'yes', 'on')


def _extract_wizard_payload(data, customer):
    """Parse and sanitize customer booking configuration fields from POST or GET/JSON."""
    pickup_date = parse_date_safe(data.get('pickup_date')) or timezone.localdate()
    expected_delivery_date = parse_date_safe(data.get('expected_delivery_date'))
    pickup_lat = parse_decimal(data.get('pickup_lat')) if str(data.get('pickup_lat', '')).strip() else None
    pickup_lng = parse_decimal(data.get('pickup_lng')) if str(data.get('pickup_lng', '')).strip() else None
    delivery_lat = parse_decimal(data.get('delivery_lat')) if str(data.get('delivery_lat', '')).strip() else None
    delivery_lng = parse_decimal(data.get('delivery_lng')) if str(data.get('delivery_lng', '')).strip() else None

    dist_raw = str(data.get('estimated_distance_km', '')).strip()
    distance_km = parse_decimal(dist_raw) if dist_raw else None
    if distance_km is None and None not in (pickup_lat, pickup_lng, delivery_lat, delivery_lng):
        distance_km = _haversine_km(pickup_lat, pickup_lng, delivery_lat, delivery_lng)

    weight = parse_decimal(data.get('weight'), '0.00')
    weight_unit = str(data.get('weight_unit', Booking.WeightUnit.TONS)).strip()
    if weight_unit not in Booking.WeightUnit.values:
        weight_unit = Booking.WeightUnit.TONS

    quantity = parse_decimal(data.get('quantity'), '1.00')
    vol_raw = str(data.get('cargo_volume_cbm', '')).strip()
    cargo_volume_cbm = parse_decimal(vol_raw) if vol_raw else None

    goods_category = str(data.get('goods_category', Booking.GoodsCategory.GENERAL)).strip()
    if goods_category not in Booking.GoodsCategory.values:
        goods_category = Booking.GoodsCategory.GENERAL

    delivery_priority = str(data.get('delivery_priority', Booking.DeliveryPriority.STANDARD)).strip()
    if delivery_priority not in Booking.DeliveryPriority.values:
        delivery_priority = Booking.DeliveryPriority.STANDARD

    extra_stops_count = parse_int(data.get('extra_stops_count'), 0)
    if extra_stops_count is None or extra_stops_count < 0:
        extra_stops_count = 0
    extra_stops_count = min(extra_stops_count, 20)

    is_fragile = _parse_bool(data.get('is_fragile'), False)
    loading_required = _parse_bool(data.get('loading_required'), False)
    unloading_required = _parse_bool(data.get('unloading_required'), False)

    vehicle_id = parse_int(data.get('requested_vehicle'))
    vehicle = None
    if vehicle_id and customer and customer.organization:
        vehicle = Vehicle.objects.filter(pk=vehicle_id, organization=customer.organization).first()

    return {
        'pickup_address': str(data.get('pickup_address', '')).strip(),
        'delivery_address': str(data.get('delivery_address', '')).strip(),
        'pickup_date': pickup_date,
        'pickup_time_slot': str(data.get('pickup_time_slot', '')).strip()[:40],
        'expected_delivery_date': expected_delivery_date,
        'pickup_lat': pickup_lat,
        'pickup_lng': pickup_lng,
        'delivery_lat': delivery_lat,
        'delivery_lng': delivery_lng,
        'estimated_distance_km': distance_km,
        'material_description': str(data.get('material_description', '')).strip()[:255],
        'goods_category': goods_category,
        'weight': weight,
        'weight_unit': weight_unit,
        'quantity': quantity,
        'cargo_volume_cbm': cargo_volume_cbm,
        'is_fragile': is_fragile,
        'special_handling': str(data.get('special_handling', '')).strip()[:200],
        'loading_required': loading_required,
        'unloading_required': unloading_required,
        'extra_stops_count': extra_stops_count,
        'extra_stop_details': str(data.get('extra_stop_details', '')).strip()[:255],
        'pickup_contact_name': str(data.get('pickup_contact_name', '')).strip()[:120] or (customer.contact_person or customer.name if customer else ''),
        'pickup_contact_phone': str(data.get('pickup_contact_phone', '')).strip()[:20] or (customer.mobile if customer else ''),
        'delivery_contact_name': str(data.get('delivery_contact_name', '')).strip()[:120],
        'delivery_contact_phone': str(data.get('delivery_contact_phone', '')).strip()[:20],
        'delivery_priority': delivery_priority,
        'requested_vehicle': vehicle,
        'special_instructions': str(data.get('special_instructions', '')).strip(),
    }


def _serializable_form_data(payload):
    return {
        'pickup_address': payload['pickup_address'],
        'delivery_address': payload['delivery_address'],
        'pickup_date': payload['pickup_date'].isoformat() if payload['pickup_date'] else '',
        'pickup_time_slot': payload['pickup_time_slot'],
        'expected_delivery_date': payload['expected_delivery_date'].isoformat() if payload['expected_delivery_date'] else '',
        'pickup_lat': str(payload['pickup_lat']) if payload['pickup_lat'] is not None else '',
        'pickup_lng': str(payload['pickup_lng']) if payload['pickup_lng'] is not None else '',
        'delivery_lat': str(payload['delivery_lat']) if payload['delivery_lat'] is not None else '',
        'delivery_lng': str(payload['delivery_lng']) if payload['delivery_lng'] is not None else '',
        'estimated_distance_km': str(payload['estimated_distance_km']) if payload['estimated_distance_km'] is not None else '',
        'material_description': payload['material_description'],
        'goods_category': payload['goods_category'],
        'weight': str(payload['weight']) if payload['weight'] is not None else '0.00',
        'weight_unit': payload['weight_unit'],
        'quantity': str(payload['quantity']) if payload['quantity'] is not None else '1.00',
        'cargo_volume_cbm': str(payload['cargo_volume_cbm']) if payload['cargo_volume_cbm'] is not None else '',
        'is_fragile': payload['is_fragile'],
        'special_handling': payload['special_handling'],
        'loading_required': payload['loading_required'],
        'unloading_required': payload['unloading_required'],
        'extra_stops_count': payload['extra_stops_count'],
        'extra_stop_details': payload['extra_stop_details'],
        'pickup_contact_name': payload['pickup_contact_name'],
        'pickup_contact_phone': payload['pickup_contact_phone'],
        'delivery_contact_name': payload['delivery_contact_name'],
        'delivery_contact_phone': payload['delivery_contact_phone'],
        'delivery_priority': payload['delivery_priority'],
        'requested_vehicle': payload['requested_vehicle'].pk if payload['requested_vehicle'] else '',
        'special_instructions': payload['special_instructions'],
    }


@role_required(User.Role.CUSTOMER)
def customer_bookings_list(request):
    customer = _get_customer_for_user(request.user)
    if not customer:
        return render(request, 'dashboard/customer_bookings_list.html', {'customer': None})
    qs = customer.bookings.select_related('assigned_vehicle', 'requested_vehicle').order_by('-booking_date', '-created_at')
    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip()
    priority = request.GET.get('priority', '').strip()
    if q:
        qs = qs.filter(
            Q(booking_id__icontains=q)
            | Q(pickup_address__icontains=q)
            | Q(delivery_address__icontains=q)
            | Q(material_description__icontains=q)
        )
    if status:
        qs = qs.filter(status=status)
    if priority:
        qs = qs.filter(delivery_priority=priority)
    page_obj = Paginator(qs, 15).get_page(request.GET.get('page'))
    drafts = customer.booking_drafts.select_related('requested_vehicle').order_by('-updated_at')[:10]
    return render(request, 'dashboard/customer_bookings_list.html', {
        'customer': customer,
        'page_obj': page_obj,
        'drafts': drafts,
        'status_choices': Booking.Status.choices,
        'priority_choices': Booking.DeliveryPriority.choices,
        'q': q,
        'status': status,
        'priority': priority,
    })


@role_required(User.Role.CUSTOMER)
def customer_booking_quote_api(request):
    """
    Server-authoritative JSON quote endpoint for live pricing calculator,
    eligible vehicle comparison, and delivery priority feasibility.
    """
    customer = _get_customer_for_user(request.user)
    if not customer or not customer.is_active:
        return JsonResponse({'error': 'Active customer profile required.'}, status=403)

    data = request.GET
    payload = _extract_wizard_payload(data, customer)
    weight = payload['weight'] if payload['weight'] is not None and payload['weight'] >= 0 else Decimal('0.00')

    config = resolve_active_pricing_config(customer.organization, payload['pickup_date'])

    # Vehicle eligibility & comparison cards (never exposes sensitive/private fields)
    vehicle_cards, excluded_count = get_eligible_vehicles_for_customer(
        customer.organization,
        distance_km=payload['estimated_distance_km'],
        weight=weight,
        weight_unit=payload['weight_unit'],
        cargo_volume_cbm=payload['cargo_volume_cbm'],
        goods_category=payload['goods_category'],
        is_fragile=payload['is_fragile'],
        loading_required=payload['loading_required'],
        unloading_required=payload['unloading_required'],
        extra_stops_count=payload['extra_stops_count'],
        delivery_priority=payload['delivery_priority'],
        pickup_date=payload['pickup_date'],
        expected_delivery_date=payload['expected_delivery_date'],
    )

    selected_vehicle = payload['requested_vehicle']
    selected_vehicle_elig = None
    if selected_vehicle:
        selected_vehicle_elig = evaluate_vehicle_eligibility(
            selected_vehicle,
            required_weight_tons=compute_weight_in_tons(weight, payload['weight_unit']),
            required_volume_cbm=payload['cargo_volume_cbm'],
            goods_category=payload['goods_category'],
            pickup_date=payload['pickup_date'],
            expected_delivery_date=payload['expected_delivery_date'],
            delivery_priority=payload['delivery_priority'],
        )

    pricing = calculate_booking_pricing(
        organization=customer.organization,
        vehicle=selected_vehicle,
        distance_km=payload['estimated_distance_km'],
        weight=weight,
        weight_unit=payload['weight_unit'],
        is_fragile=payload['is_fragile'],
        loading_required=payload['loading_required'],
        unloading_required=payload['unloading_required'],
        extra_stops_count=payload['extra_stops_count'],
        delivery_priority=payload['delivery_priority'],
        pickup_date=payload['pickup_date'],
        config=config,
    )

    priorities = evaluate_delivery_priority_options(
        customer.organization,
        distance_km=payload['estimated_distance_km'],
        pickup_date=payload['pickup_date'],
        expected_delivery_date=payload['expected_delivery_date'],
        vehicle=selected_vehicle,
        config=config,
    )

    return JsonResponse({
        'pricing': pricing['snapshot'],
        'vehicles': vehicle_cards,
        'excluded_vehicles_count': excluded_count,
        'selected_vehicle_eligible': selected_vehicle_elig['eligible'] if selected_vehicle_elig else True,
        'selected_vehicle_reasons': selected_vehicle_elig['reasons'] if selected_vehicle_elig else [],
        'priorities': priorities,
        'computed_distance_km': str(payload['estimated_distance_km']) if payload['estimated_distance_km'] is not None else '',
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

    config = resolve_active_pricing_config(customer.organization)
    draft = None
    draft_pk = parse_int(request.GET.get('draft') or request.POST.get('draft_id'))
    if draft_pk:
        draft = BookingDraft.objects.filter(pk=draft_pk, customer=customer).first()

    source_booking = None
    repeat_pk = parse_int(request.GET.get('repeat') or request.POST.get('source_booking_id'))
    if repeat_pk:
        source_booking = Booking.objects.filter(pk=repeat_pk, customer=customer).first()

    favorite_route = None
    route_pk = parse_int(request.GET.get('route'))
    if route_pk:
        favorite_route = CustomerFavoriteRoute.objects.filter(pk=route_pk, customer=customer).first()

    initial_data = {}
    if draft:
        initial_data = dict(draft.form_data or {})
        initial_data['draft_reference'] = draft.draft_reference
    elif favorite_route:
        initial_data = {
            'pickup_address': favorite_route.pickup_address,
            'delivery_address': favorite_route.delivery_address,
            'pickup_date': timezone.localdate().isoformat(),
            'estimated_distance_km': str(favorite_route.estimated_distance_km) if favorite_route.estimated_distance_km is not None else '',
            'goods_category': favorite_route.preferred_goods_category,
            'delivery_priority': favorite_route.preferred_priority,
            'loading_required': favorite_route.default_loading_required,
            'unloading_required': favorite_route.default_unloading_required,
            'weight_unit': Booking.WeightUnit.TONS,
            'quantity': '1',
            'pickup_contact_name': customer.contact_person or customer.name,
            'pickup_contact_phone': customer.mobile,
        }
    elif source_booking:
        initial_data = {
            'pickup_address': source_booking.pickup_address,
            'delivery_address': source_booking.delivery_address,
            'pickup_date': timezone.localdate().isoformat(),
            'pickup_time_slot': source_booking.pickup_time_slot,
            'expected_delivery_date': '',
            'pickup_lat': str(source_booking.pickup_lat) if source_booking.pickup_lat is not None else '',
            'pickup_lng': str(source_booking.pickup_lng) if source_booking.pickup_lng is not None else '',
            'delivery_lat': str(source_booking.delivery_lat) if source_booking.delivery_lat is not None else '',
            'delivery_lng': str(source_booking.delivery_lng) if source_booking.delivery_lng is not None else '',
            'estimated_distance_km': str(source_booking.estimated_distance_km) if source_booking.estimated_distance_km is not None else '',
            'material_description': source_booking.material_description,
            'goods_category': source_booking.goods_category,
            'weight': str(source_booking.weight),
            'weight_unit': source_booking.weight_unit,
            'quantity': str(source_booking.quantity),
            'cargo_volume_cbm': str(source_booking.cargo_volume_cbm) if source_booking.cargo_volume_cbm is not None else '',
            'is_fragile': source_booking.is_fragile,
            'special_handling': source_booking.special_handling,
            'loading_required': source_booking.loading_required,
            'unloading_required': source_booking.unloading_required,
            'extra_stops_count': source_booking.extra_stops_count,
            'extra_stop_details': source_booking.extra_stop_details,
            'pickup_contact_name': source_booking.pickup_contact_name or (customer.contact_person or customer.name),
            'pickup_contact_phone': source_booking.pickup_contact_phone or customer.mobile,
            'delivery_contact_name': source_booking.delivery_contact_name,
            'delivery_contact_phone': source_booking.delivery_contact_phone,
            'delivery_priority': source_booking.delivery_priority,
            'requested_vehicle': source_booking.requested_vehicle_id or (source_booking.assigned_vehicle_id or ''),
            'special_instructions': source_booking.special_instructions,
        }
    else:
        initial_data = {
            'pickup_date': timezone.localdate().isoformat(),
            'weight_unit': Booking.WeightUnit.TONS,
            'quantity': '1',
            'goods_category': Booking.GoodsCategory.GENERAL,
            'delivery_priority': Booking.DeliveryPriority.STANDARD,
            'loading_required': True,
            'unloading_required': True,
            'pickup_contact_name': customer.contact_person or customer.name,
            'pickup_contact_phone': customer.mobile,
        }

    if request.method == 'POST':
        action = request.POST.get('action', 'submit').strip()
        wizard_mode = request.POST.get('wizard_mode', '').strip() == '1'
        payload = _extract_wizard_payload(request.POST, customer)
        current_step = min(max(parse_int(request.POST.get('current_step'), 1) or 1, 1), 4)

        # Save Draft Flow
        if action == 'save_draft':
            weight_val = payload['weight'] if payload['weight'] is not None and payload['weight'] >= 0 else Decimal('0.00')
            pricing = calculate_booking_pricing(
                organization=customer.organization,
                vehicle=payload['requested_vehicle'],
                distance_km=payload['estimated_distance_km'],
                weight=weight_val,
                weight_unit=payload['weight_unit'],
                is_fragile=payload['is_fragile'],
                loading_required=payload['loading_required'],
                unloading_required=payload['unloading_required'],
                extra_stops_count=payload['extra_stops_count'],
                delivery_priority=payload['delivery_priority'],
                pickup_date=payload['pickup_date'],
            )
            form_snapshot = _serializable_form_data(payload)
            if draft:
                draft.current_step = current_step
                draft.form_data = form_snapshot
                draft.requested_vehicle = payload['requested_vehicle']
                draft.delivery_priority = payload['delivery_priority']
                draft.estimated_total = pricing['decimals']['estimated_total']
                draft.pricing_snapshot = pricing['snapshot']
                draft.save()
            else:
                draft = BookingDraft.objects.create(
                    organization=customer.organization,
                    customer=customer,
                    current_step=current_step,
                    form_data=form_snapshot,
                    requested_vehicle=payload['requested_vehicle'],
                    delivery_priority=payload['delivery_priority'],
                    estimated_total=pricing['decimals']['estimated_total'],
                    pricing_snapshot=pricing['snapshot'],
                    created_by=request.user,
                )
            messages.success(request, f'Booking draft {draft.draft_reference} saved. You can resume or submit it anytime.')
            return redirect(f"{request.path}?draft={draft.pk}")

        # Submit Booking Flow
        errors = []
        if not payload['pickup_address'] or not payload['delivery_address'] or not payload['material_description']:
            errors.append('Pickup location, delivery location, and material description are required.')
        if payload['weight'] is None or payload['weight'] < 0 or payload['quantity'] is None or payload['quantity'] <= 0:
            errors.append('Weight must be non-negative and quantity must be positive.')
        if payload['expected_delivery_date'] and payload['pickup_date'] and payload['expected_delivery_date'] < payload['pickup_date']:
            errors.append('Expected delivery date cannot be earlier than the pickup date.')
        if payload['estimated_distance_km'] is not None and payload['estimated_distance_km'] < 0:
            errors.append('Estimated distance cannot be negative.')

        # If user specified a vehicle ID that doesn't belong to their org or is invalid
        raw_veh_id = str(request.POST.get('requested_vehicle', '')).strip()
        if raw_veh_id and not payload['requested_vehicle']:
            errors.append('Selected vehicle is invalid or unavailable for your company.')

        if wizard_mode and not _parse_bool(request.POST.get('terms_accepted'), False):
            errors.append('Please accept the Booking Terms & Conditions before submitting.')

        if not errors:
            try:
                with transaction.atomic():
                    locked_vehicle = None
                    if payload['requested_vehicle']:
                        locked_vehicle = Vehicle.objects.select_for_update().get(
                            pk=payload['requested_vehicle'].pk,
                            organization=customer.organization,
                        )
                        elig = evaluate_vehicle_eligibility(
                            locked_vehicle,
                            required_weight_tons=compute_weight_in_tons(payload['weight'], payload['weight_unit']),
                            required_volume_cbm=payload['cargo_volume_cbm'],
                            goods_category=payload['goods_category'],
                            pickup_date=payload['pickup_date'],
                            expected_delivery_date=payload['expected_delivery_date'],
                            delivery_priority=payload['delivery_priority'],
                        )
                        if not elig['eligible']:
                            raise ValueError(' '.join(elig['reasons']))

                    active_cfg = resolve_active_pricing_config(customer.organization, payload['pickup_date'])
                    priority_opts = evaluate_delivery_priority_options(
                        customer.organization,
                        distance_km=payload['estimated_distance_km'],
                        pickup_date=payload['pickup_date'],
                        expected_delivery_date=payload['expected_delivery_date'],
                        vehicle=locked_vehicle,
                        config=active_cfg,
                    )
                    chosen_priority = next((p for p in priority_opts if p['code'] == payload['delivery_priority']), None)
                    if chosen_priority and not chosen_priority['available']:
                        raise ValueError(chosen_priority['unavailable_reason'] or 'Selected delivery priority is currently unavailable.')

                    pricing = calculate_booking_pricing(
                        organization=customer.organization,
                        vehicle=locked_vehicle,
                        distance_km=payload['estimated_distance_km'],
                        weight=payload['weight'],
                        weight_unit=payload['weight_unit'],
                        is_fragile=payload['is_fragile'],
                        loading_required=payload['loading_required'],
                        unloading_required=payload['unloading_required'],
                        extra_stops_count=payload['extra_stops_count'],
                        delivery_priority=payload['delivery_priority'],
                        pickup_date=payload['pickup_date'],
                        config=active_cfg,
                    )
                    decs = pricing['decimals']
                    est_dt = None
                    if chosen_priority and chosen_priority.get('estimated_delivery_iso'):
                        from django.utils.dateparse import parse_datetime
                        est_dt = parse_datetime(chosen_priority['estimated_delivery_iso'])

                    # Customer-submitted bookings ALWAYS start in PENDING status pending staff review/dispatch.
                    booking = Booking.objects.create(
                        organization=customer.organization,
                        branch=customer.branch,
                        customer=customer,
                        booking_date=timezone.localdate(),
                        pickup_date=payload['pickup_date'],
                        pickup_time_slot=payload['pickup_time_slot'],
                        pickup_address=payload['pickup_address'],
                        pickup_lat=payload['pickup_lat'],
                        pickup_lng=payload['pickup_lng'],
                        delivery_address=payload['delivery_address'],
                        delivery_lat=payload['delivery_lat'],
                        delivery_lng=payload['delivery_lng'],
                        estimated_distance_km=payload['estimated_distance_km'],
                        material_description=payload['material_description'],
                        goods_category=payload['goods_category'],
                        weight=payload['weight'],
                        weight_unit=payload['weight_unit'],
                        quantity=payload['quantity'],
                        cargo_volume_cbm=payload['cargo_volume_cbm'],
                        is_fragile=payload['is_fragile'],
                        special_handling=payload['special_handling'],
                        loading_required=payload['loading_required'],
                        unloading_required=payload['unloading_required'],
                        extra_stops_count=payload['extra_stops_count'],
                        extra_stop_details=payload['extra_stop_details'],
                        pickup_contact_name=payload['pickup_contact_name'],
                        pickup_contact_phone=payload['pickup_contact_phone'],
                        delivery_contact_name=payload['delivery_contact_name'],
                        delivery_contact_phone=payload['delivery_contact_phone'],
                        delivery_priority=payload['delivery_priority'],
                        requested_vehicle=locked_vehicle,
                        expected_delivery_date=payload['expected_delivery_date'],
                        estimated_delivery_at=est_dt,
                        special_instructions=payload['special_instructions'],
                        transport_charges=decs['transport_charges'],
                        loading_charges=decs['loading_charges'],
                        unloading_charges=decs['unloading_charges'],
                        priority_surcharge=decs['priority_surcharge'],
                        handling_charges=decs['handling_charges'],
                        waiting_charges=decs['waiting_charges'],
                        extra_stop_charges=decs['extra_stop_charges'],
                        estimated_toll_charges=decs['estimated_toll_charges'],
                        discount_amount=decs['discount_amount'],
                        tax_amount=decs['tax_amount'],
                        pricing_is_estimated=True,
                        pricing_snapshot=pricing['snapshot'],
                        terms_accepted=_parse_bool(request.POST.get('terms_accepted'), not wizard_mode),
                        source_booking=source_booking,
                        status=Booking.Status.PENDING,
                        created_by=request.user,
                    )
                    if draft:
                        draft.delete()

                    log_activity(
                        request,
                        ActivityLog.Action.CREATE,
                        'bookings',
                        f'Customer submitted booking {booking.booking_id}',
                        obj=booking,
                    )
                    notify_org_staff(
                        customer.organization,
                        f'New Customer Booking: {booking.booking_id}',
                        (
                            f'{customer.name} submitted a {booking.get_delivery_priority_display()} request '
                            f'({booking.pickup_address} -> {booking.delivery_address}). '
                            f'Estimated Total: Rs.{booking.total_charges}.'
                        ),
                        category=Notification.Category.BOOKING,
                        link=f'/bookings/{booking.pk}/',
                        roles=(User.Role.ADMIN, User.Role.TRANSPORT_MANAGER),
                    )
                    notify_user(
                        request.user,
                        f'Booking Submitted: {booking.booking_id}',
                        (
                            f'Your booking {booking.booking_id} has been submitted and is pending dispatch confirmation. '
                            f'Estimated Total: Rs.{booking.total_charges}.'
                        ),
                        category=Notification.Category.BOOKING,
                        link=f'/customer-portal/bookings/{booking.pk}/',
                        organization=customer.organization,
                    )
                messages.success(
                    request,
                    f'Booking {booking.booking_id} submitted! Pending dispatch confirmation.',
                )
                return redirect('dashboard:customer_booking_detail', pk=booking.pk)
            except ValueError as exc:
                errors.append(str(exc))

        for err in errors:
            messages.error(request, err)
        initial_data = _serializable_form_data(payload)

    existing_drafts = customer.booking_drafts.select_related('requested_vehicle').order_by('-updated_at')[:5]
    return render(request, 'dashboard/customer_booking_form.html', {
        'customer': customer,
        'config': config,
        'draft': draft,
        'source_booking': source_booking,
        'existing_drafts': existing_drafts,
        'initial_data': initial_data,
        'initial_data_json': json.dumps(initial_data),
        'weight_units': Booking.WeightUnit.choices,
        'goods_categories': Booking.GoodsCategory.choices,
        'delivery_priorities': Booking.DeliveryPriority.choices,
        'today': timezone.localdate().isoformat(),
    })


@role_required(User.Role.CUSTOMER)
def customer_draft_discard(request, pk):
    if request.method != 'POST':
        return redirect('dashboard:customer_bookings_list')
    customer = _get_customer_for_user(request.user)
    if not customer:
        raise PermissionDenied('No customer profile linked.')
    draft = get_object_or_404(BookingDraft, pk=pk, customer=customer)
    ref = draft.draft_reference
    draft.delete()
    messages.info(request, f'Draft {ref} discarded.')
    return redirect('dashboard:customer_bookings_list')


@role_required(User.Role.CUSTOMER)
def customer_booking_repeat(request, pk):
    customer = _get_customer_for_user(request.user)
    if not customer:
        raise PermissionDenied('No customer profile linked.')
    booking = get_object_or_404(Booking, pk=pk, customer=customer)
    return redirect(f"{redirect('dashboard:customer_booking_create').url}?repeat={booking.pk}")


@role_required(User.Role.CUSTOMER)
def customer_booking_detail(request, pk):
    customer = _get_customer_for_user(request.user)
    if not customer:
        raise PermissionDenied('No customer profile linked.')
    booking = get_object_or_404(
        Booking.objects.select_related(
            'assigned_vehicle',
            'assigned_driver',
            'requested_vehicle',
            'organization',
            'branch',
        ),
        pk=pk,
        customer=customer,
    )
    trips = list(
        booking.trips.select_related('vehicle', 'driver').prefetch_related('location_logs').order_by('-created_at')
    )
    invoices_qs = booking.invoices.exclude(status='cancelled').order_by('-invoice_date')
    invoices = list(invoices_qs)
    unpaid_invoice = invoices_qs.exclude(status='paid').filter(pending_amount__gt=0).first()
    booking_payments = booking.payments.filter(party_type='customer').order_by('-payment_date')
    documents = booking.documents.filter(is_customer_visible=True).order_by('-created_at')
    change_requests = booking.change_requests.order_by('-created_at')
    existing_review = booking.feedbacks.filter(customer=customer, is_delivery_review=True).first()

    gps_points = []
    latest_log = None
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
    timeline = build_booking_timeline(booking, trips=trips)
    cancel_state = compute_cancellation_policy_state(booking)
    can_direct_edit = booking.status == Booking.Status.PENDING
    can_request_change = booking.status in (Booking.Status.CONFIRMED, Booking.Status.VEHICLE_ASSIGNED, Booking.Status.IN_TRANSIT)

    # Check if latest trip is delayed (past expected_arrival while active)
    is_delayed = False
    for t in trips:
        if t.status in t.ACTIVE_STATUSES and t.expected_arrival and timezone.now() > t.expected_arrival:
            is_delayed = True
            break

    from finance.razorpay_service import is_razorpay_configured

    return render(request, 'dashboard/customer_booking_detail.html', {
        'customer': customer,
        'booking': booking,
        'trips': trips,
        'invoices': invoices,
        'unpaid_invoice': unpaid_invoice,
        'booking_payments': booking_payments,
        'documents': documents,
        'change_requests': change_requests,
        'existing_review': existing_review,
        'timeline': timeline,
        'cancel_state': cancel_state,
        'can_direct_edit': can_direct_edit,
        'can_request_change': can_request_change,
        'is_delayed': is_delayed,
        'freshness': freshness,
        'doc_type_choices': BookingDocument.DocType.choices,
        'priority_choices': Booking.DeliveryPriority.choices,
        'gps_points_json': json.dumps(gps_points),
        'razorpay_configured': is_razorpay_configured(),
    })


@role_required(User.Role.CUSTOMER)
def customer_booking_modify(request, pk):
    """
    Allow direct modification while booking is PENDING, or submit a Change Request
    for staff approval once booking is CONFIRMED / VEHICLE_ASSIGNED / IN_TRANSIT.
    """
    if request.method != 'POST':
        return redirect('dashboard:customer_booking_detail', pk=pk)
    customer = _get_customer_for_user(request.user)
    if not customer:
        raise PermissionDenied('No customer profile linked.')
    booking = get_object_or_404(Booking, pk=pk, customer=customer)

    if booking.status in (Booking.Status.DELIVERED, Booking.Status.CANCELLED):
        messages.error(request, f'{booking.get_status_display()} bookings cannot be modified.')
        return redirect('dashboard:customer_booking_detail', pk=booking.pk)

    pickup_address = request.POST.get('pickup_address', '').strip() or booking.pickup_address
    delivery_address = request.POST.get('delivery_address', '').strip() or booking.delivery_address
    pickup_date = parse_date_safe(request.POST.get('pickup_date'), booking.pickup_date or booking.booking_date)
    expected_delivery_date = parse_date_safe(request.POST.get('expected_delivery_date'), booking.expected_delivery_date)
    material_description = request.POST.get('material_description', '').strip() or booking.material_description
    special_instructions = request.POST.get('special_instructions', '').strip()
    delivery_priority = request.POST.get('delivery_priority', booking.delivery_priority).strip()
    if delivery_priority not in Booking.DeliveryPriority.values:
        delivery_priority = booking.delivery_priority
    loading_required = _parse_bool(request.POST.get('loading_required'), booking.loading_required)
    unloading_required = _parse_bool(request.POST.get('unloading_required'), booking.unloading_required)
    is_fragile = _parse_bool(request.POST.get('is_fragile'), booking.is_fragile)
    reason = request.POST.get('reason', '').strip()

    if expected_delivery_date and pickup_date and expected_delivery_date < pickup_date:
        messages.error(request, 'Expected delivery date cannot precede pickup date.')
        return redirect('dashboard:customer_booking_detail', pk=booking.pk)

    if booking.status == Booking.Status.PENDING:
        # Safe direct edit with server-side authoritative recalculation
        with transaction.atomic():
            if booking.requested_vehicle:
                elig = evaluate_vehicle_eligibility(
                    booking.requested_vehicle,
                    required_weight_tons=compute_weight_in_tons(booking.weight, booking.weight_unit),
                    required_volume_cbm=booking.cargo_volume_cbm,
                    goods_category=booking.goods_category,
                    pickup_date=pickup_date,
                    expected_delivery_date=expected_delivery_date,
                    delivery_priority=delivery_priority,
                    exclude_booking_pk=booking.pk,
                )
                if not elig['eligible']:
                    messages.error(request, ' '.join(elig['reasons']))
                    return redirect('dashboard:customer_booking_detail', pk=booking.pk)

            pricing = calculate_booking_pricing(
                organization=booking.organization,
                vehicle=booking.requested_vehicle,
                distance_km=booking.estimated_distance_km,
                weight=booking.weight,
                weight_unit=booking.weight_unit,
                is_fragile=is_fragile,
                loading_required=loading_required,
                unloading_required=unloading_required,
                extra_stops_count=booking.extra_stops_count,
                delivery_priority=delivery_priority,
                pickup_date=pickup_date,
            )
            decs = pricing['decimals']
            booking.pickup_address = pickup_address
            booking.delivery_address = delivery_address
            booking.pickup_date = pickup_date
            booking.expected_delivery_date = expected_delivery_date
            booking.material_description = material_description
            booking.delivery_priority = delivery_priority
            booking.loading_required = loading_required
            booking.unloading_required = unloading_required
            booking.is_fragile = is_fragile
            booking.special_instructions = special_instructions
            booking.transport_charges = decs['transport_charges']
            booking.loading_charges = decs['loading_charges']
            booking.unloading_charges = decs['unloading_charges']
            booking.priority_surcharge = decs['priority_surcharge']
            booking.handling_charges = decs['handling_charges']
            booking.extra_stop_charges = decs['extra_stop_charges']
            booking.estimated_toll_charges = decs['estimated_toll_charges']
            booking.discount_amount = decs['discount_amount']
            booking.tax_amount = decs['tax_amount']
            booking.pricing_snapshot = pricing['snapshot']
            booking.save()
        notify_org_staff(
            booking.organization,
            f'Pending Booking Updated: {booking.booking_id}',
            f'{customer.name} updated booking {booking.booking_id} before confirmation.',
            category=Notification.Category.BOOKING,
            link=f'/bookings/{booking.pk}/',
            roles=(User.Role.ADMIN, User.Role.TRANSPORT_MANAGER),
        )
        messages.success(request, f'Booking {booking.booking_id} updated and pricing recalculated.')
        return redirect('dashboard:customer_booking_detail', pk=booking.pk)

    # Confirmed / Assigned / In-Transit -> create Change Request (never mutate operational records silently!)
    if not reason:
        messages.error(request, 'Please provide a brief reason for your modification request.')
        return redirect('dashboard:customer_booking_detail', pk=booking.pk)

    requested_changes = {
        'pickup_address': pickup_address,
        'delivery_address': delivery_address,
        'pickup_date': pickup_date.isoformat() if pickup_date else '',
        'expected_delivery_date': expected_delivery_date.isoformat() if expected_delivery_date else '',
        'material_description': material_description,
        'delivery_priority': delivery_priority,
        'loading_required': loading_required,
        'unloading_required': unloading_required,
        'is_fragile': is_fragile,
        'special_instructions': special_instructions,
    }
    cr = BookingChangeRequest.objects.create(
        organization=booking.organization,
        booking=booking,
        customer=customer,
        request_type=BookingChangeRequest.RequestType.MODIFICATION,
        reason=reason,
        requested_changes=requested_changes,
    )
    notify_org_staff(
        booking.organization,
        f'Booking Change Request: {booking.booking_id}',
        f'{customer.name} requested modifications to confirmed booking {booking.booking_id}: {reason}',
        category=Notification.Category.BOOKING,
        link=f'/bookings/{booking.pk}/',
        roles=(User.Role.ADMIN, User.Role.TRANSPORT_MANAGER),
    )
    messages.success(request, f'Modification request #{cr.pk} submitted for dispatch review.')
    return redirect('dashboard:customer_booking_detail', pk=booking.pk)


@role_required(User.Role.CUSTOMER)
def customer_booking_cancel(request, pk):
    """Cancel PENDING booking directly (with configured fee) or submit cancellation request."""
    if request.method != 'POST':
        return redirect('dashboard:customer_booking_detail', pk=pk)
    customer = _get_customer_for_user(request.user)
    if not customer:
        raise PermissionDenied('No customer profile linked.')
    booking = get_object_or_404(Booking, pk=pk, customer=customer)

    reason = request.POST.get('cancellation_reason', '').strip()
    if not reason:
        messages.error(request, 'Please specify a cancellation reason.')
        return redirect('dashboard:customer_booking_detail', pk=booking.pk)

    policy = compute_cancellation_policy_state(booking)
    if policy['mode'] == 'blocked':
        messages.error(request, policy['reason'])
        return redirect('dashboard:customer_booking_detail', pk=booking.pk)
    if policy['mode'] == 'pending_request':
        messages.warning(request, policy['reason'])
        return redirect('dashboard:customer_booking_detail', pk=booking.pk)

    if policy['mode'] == 'direct':
        with transaction.atomic():
            booking.status = Booking.Status.CANCELLED
            booking.cancellation_reason = reason
            booking.cancellation_fee = policy['applicable_fee']
            booking.save()
        log_activity(request, ActivityLog.Action.STATUS_CHANGE, 'bookings', f'Customer cancelled {booking.booking_id}', obj=booking)
        notify_org_staff(
            booking.organization,
            f'Booking Cancelled by Customer: {booking.booking_id}',
            f'{customer.name} cancelled pending booking {booking.booking_id}. Reason: {reason}',
            category=Notification.Category.BOOKING,
            link=f'/bookings/{booking.pk}/',
            roles=(User.Role.ADMIN, User.Role.TRANSPORT_MANAGER),
        )
        notify_user(
            request.user,
            f'Booking Cancelled: {booking.booking_id}',
            f'Your booking {booking.booking_id} was cancelled. Applicable fee: Rs.{policy["applicable_fee"]}.',
            category=Notification.Category.BOOKING,
            link=f'/customer-portal/bookings/{booking.pk}/',
            organization=booking.organization,
        )
        messages.warning(request, f'Booking {booking.booking_id} has been cancelled.')
        return redirect('dashboard:customer_booking_detail', pk=booking.pk)

    cr = BookingChangeRequest.objects.create(
        organization=booking.organization,
        booking=booking,
        customer=customer,
        request_type=BookingChangeRequest.RequestType.CANCELLATION,
        reason=reason,
        estimated_fee_impact=policy['applicable_fee'],
    )
    notify_org_staff(
        booking.organization,
        f'Cancellation Request: {booking.booking_id}',
        f'{customer.name} requested cancellation of {booking.booking_id} (Est. fee Rs.{policy["applicable_fee"]}). Reason: {reason}',
        category=Notification.Category.BOOKING,
        link=f'/bookings/{booking.pk}/',
        roles=(User.Role.ADMIN, User.Role.TRANSPORT_MANAGER),
    )
    messages.info(request, f'Cancellation request #{cr.pk} submitted for dispatch approval.')
    return redirect('dashboard:customer_booking_detail', pk=booking.pk)


@role_required(User.Role.CUSTOMER)
def customer_booking_upload_document(request, pk):
    if request.method != 'POST':
        return redirect('dashboard:customer_booking_detail', pk=pk)
    customer = _get_customer_for_user(request.user)
    if not customer:
        raise PermissionDenied('No customer profile linked.')
    booking = get_object_or_404(Booking, pk=pk, customer=customer)

    if booking.status == Booking.Status.CANCELLED:
        messages.error(request, 'Documents cannot be uploaded to cancelled bookings.')
        return redirect('dashboard:customer_booking_detail', pk=booking.pk)

    title = request.POST.get('title', '').strip()[:150]
    doc_type = request.POST.get('doc_type', BookingDocument.DocType.OTHER).strip()
    if doc_type not in BookingDocument.DocType.values:
        doc_type = BookingDocument.DocType.OTHER
    uploaded_file = request.FILES.get('file')
    notes = request.POST.get('notes', '').strip()[:255]

    ok, err = validate_uploaded_file(uploaded_file, ALLOWED_DOCUMENT_EXTENSIONS)
    if not title or not uploaded_file:
        messages.error(request, 'Document title and file are required.')
    elif not ok:
        messages.error(request, err)
    else:
        doc = BookingDocument.objects.create(
            organization=booking.organization,
            booking=booking,
            uploaded_by=request.user,
            title=title,
            doc_type=doc_type,
            file=uploaded_file,
            notes=notes,
            is_customer_visible=True,
        )
        notify_org_staff(
            booking.organization,
            f'Customer Document Uploaded: {booking.booking_id}',
            f'{customer.name} uploaded "{doc.title}" ({doc.get_doc_type_display()}) on booking {booking.booking_id}.',
            category=Notification.Category.BOOKING,
            link=f'/bookings/{booking.pk}/',
            roles=(User.Role.ADMIN, User.Role.TRANSPORT_MANAGER),
        )
        messages.success(request, f'Document "{doc.title}" uploaded securely.')
    return redirect('dashboard:customer_booking_detail', pk=booking.pk)


@role_required(User.Role.CUSTOMER)
def customer_booking_delivery_review(request, pk):
    """
    Create or explicitly update the single per-booking multi-aspect Delivery Review.
    Strictly restricted to the customer's own DELIVERED bookings.
    """
    if request.method != 'POST':
        return redirect('dashboard:customer_booking_detail', pk=pk)
    customer = _get_customer_for_user(request.user)
    if not customer:
        raise PermissionDenied('No customer profile linked.')
    booking = get_object_or_404(Booking, pk=pk, customer=customer)

    if booking.status != Booking.Status.DELIVERED:
        messages.error(request, 'Delivery service ratings can only be submitted after delivery is completed.')
        return redirect('dashboard:customer_booking_detail', pk=booking.pk)

    def _valid_star(key):
        val = parse_int(request.POST.get(key))
        return val if (val is not None and 1 <= val <= 5) else None

    overall = _valid_star('rating')
    veh_rating = _valid_star('vehicle_condition_rating')
    drv_rating = _valid_star('driver_behavior_rating')
    time_rating = _valid_star('delivery_timing_rating')
    message = request.POST.get('message', '').strip()

    if not overall or not veh_rating or not drv_rating or not time_rating or not message:
        messages.error(request, 'Please rate all 4 aspects (1–5 stars) and share brief review comments.')
        return redirect('dashboard:customer_booking_detail', pk=booking.pk)

    existing = CustomerFeedback.objects.filter(
        customer=customer,
        booking=booking,
        is_delivery_review=True,
    ).first()
    if existing:
        if request.POST.get('allow_update') != '1':
            messages.warning(request, 'A delivery review already exists for this booking. Use Update Review to edit it.')
            return redirect('dashboard:customer_booking_detail', pk=booking.pk)
        existing.rating = overall
        existing.vehicle_condition_rating = veh_rating
        existing.driver_behavior_rating = drv_rating
        existing.delivery_timing_rating = time_rating
        existing.message = message
        existing.subject = f'Delivery Review — {booking.booking_id}'
        existing.save()
        messages.success(request, 'Your delivery review has been updated.')
        return redirect('dashboard:customer_booking_detail', pk=booking.pk)

    CustomerFeedback.objects.create(
        organization=booking.organization,
        customer=customer,
        booking=booking,
        feedback_type=CustomerFeedback.FeedbackType.FEEDBACK,
        subject=f'Delivery Review — {booking.booking_id}',
        message=message,
        rating=overall,
        vehicle_condition_rating=veh_rating,
        driver_behavior_rating=drv_rating,
        delivery_timing_rating=time_rating,
        is_delivery_review=True,
    )
    notify_org_staff(
        booking.organization,
        f'New Delivery Review ({overall}/5): {booking.booking_id}',
        f'{customer.name} rated delivery {booking.booking_id}: {overall}/5 stars.',
        category=Notification.Category.COMPLAINT,
        link='/customers/feedbacks/',
        roles=(User.Role.ADMIN, User.Role.TRANSPORT_MANAGER),
    )
    messages.success(request, 'Thank you! Your delivery rating and feedback have been recorded.')
    return redirect('dashboard:customer_booking_detail', pk=booking.pk)
