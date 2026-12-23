"""
Organization-scoped staff views for Commercial Pricing & Priority Rules configuration,
Customer Change/Cancellation Request approvals, and Staff Booking Document uploads.
"""

from decimal import Decimal

from django.contrib import messages
from django.db import transaction
from django.shortcuts import redirect, render
from django.utils import timezone

from accounts.models import ActivityLog, User
from accounts.permissions import (
    OPERATIONS_ROLES,
    get_org_object_or_404,
    get_target_organization_for_create,
    role_required,
    scope_queryset_to_org,
)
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
    TransportPricingConfig,
    VehicleCategoryRate,
)
from bookings.pricing_service import (
    calculate_booking_pricing,
    resolve_active_pricing_config,
)
from notifications.models import Notification
from notifications.services import notify_user
from organizations.models import Organization
from trips.models import Trip
from vehicles.models import Vehicle


@role_required(*OPERATIONS_ROLES)
def pricing_config_view(request):
    """Configure org-scoped commercial tariff rates, priority rules, category rates, and vehicle overrides."""
    org = get_target_organization_for_create(request)
    organizations = Organization.objects.filter(is_active=True).order_by('name')
    if not request.user.is_super_admin:
        organizations = organizations.filter(pk=request.user.organization_id)
    elif request.GET.get('org') or request.POST.get('organization'):
        sel = safe_get_by_pk(organizations, request.GET.get('org') or request.POST.get('organization'))
        if sel:
            org = sel

    if not org:
        messages.error(request, 'Please create or select an organization first.')
        return redirect('organizations:list')

    config = resolve_active_pricing_config(org) or org.pricing_configs.order_by('-updated_at').first()

    if request.method == 'POST':
        form_section = request.POST.get('form_section', 'general').strip()

        if form_section == 'create_default':
            if not config:
                config = TransportPricingConfig.objects.create(
                    organization=org,
                    name='Standard Commercial Tariff',
                    tax_rate_percent=org.default_gst_rate,
                    updated_by=request.user,
                )
                for v_code, _ in Vehicle.VehicleType.choices:
                    base, per_km, min_c = {
                        Vehicle.VehicleType.TEMPO: (Decimal('900.00'), Decimal('18.00'), Decimal('1200.00')),
                        Vehicle.VehicleType.PICKUP: (Decimal('1100.00'), Decimal('20.00'), Decimal('1500.00')),
                        Vehicle.VehicleType.TRUCK: (Decimal('1800.00'), Decimal('28.00'), Decimal('2500.00')),
                        Vehicle.VehicleType.CONTAINER: (Decimal('2400.00'), Decimal('35.00'), Decimal('3500.00')),
                        Vehicle.VehicleType.HEAVY_TRUCK: (Decimal('3000.00'), Decimal('42.00'), Decimal('4500.00')),
                        Vehicle.VehicleType.TRAILER: (Decimal('3800.00'), Decimal('50.00'), Decimal('6000.00')),
                    }.get(v_code, (Decimal('1500.00'), Decimal('25.00'), Decimal('2000.00')))
                    VehicleCategoryRate.objects.get_or_create(
                        pricing_config=config,
                        vehicle_type=v_code,
                        defaults={
                            'base_rate': base,
                            'per_km_rate': per_km,
                            'min_booking_charge': min_c,
                            'loading_charge': config.loading_fee,
                            'unloading_charge': config.unloading_fee,
                        },
                    )
                messages.success(request, f'Default commercial tariff initialized for {org.name}.')
            return redirect(f"{request.path}?org={org.pk}")

        if form_section == 'general':
            name = request.POST.get('name', '').strip()[:120] or 'Standard Commercial Tariff'
            eff_from = parse_date_safe(request.POST.get('effective_from'))
            eff_to = parse_date_safe(request.POST.get('effective_to'))
            decimals_map = {}
            dec_fields = [
                'default_base_rate', 'default_per_km_rate', 'default_min_charge',
                'loading_fee', 'unloading_fee', 'fragile_handling_fee',
                'waiting_charge_per_hour', 'extra_stop_charge', 'toll_rate_per_km',
                'early_delivery_surcharge', 'express_delivery_surcharge', 'scheduled_delivery_surcharge',
                'early_speed_multiplier', 'express_speed_multiplier',
                'tax_rate_percent', 'bulk_weight_threshold_tons', 'bulk_discount_percent',
                'pending_cancellation_fee', 'confirmed_cancellation_fee',
            ]
            invalid = False
            for f in dec_fields:
                val = parse_decimal(request.POST.get(f))
                if val is None or val < 0:
                    invalid = True
                    break
                decimals_map[f] = val
            std_speed = parse_int(request.POST.get('standard_avg_speed_kmph'), 40)
            early_lead = parse_int(request.POST.get('early_min_lead_hours'), 6)
            express_lead = parse_int(request.POST.get('express_min_lead_hours'), 3)
            free_cancel_hrs = parse_int(request.POST.get('free_cancellation_hours'), 24)
            if (
                invalid
                or any(x is None or x < 0 for x in (std_speed, early_lead, express_lead, free_cancel_hrs))
                or decimals_map['tax_rate_percent'] > Decimal('100.00')
                or decimals_map['bulk_discount_percent'] > Decimal('100.00')
                or (eff_from and eff_to and eff_to < eff_from)
            ):
                messages.error(request, 'Please verify all numeric rates (non-negative), tax/discount <= 100%, and effective dates.')
                return redirect(f"{request.path}?org={org.pk}")

            if not config:
                config = TransportPricingConfig(organization=org)
            config.name = name
            config.is_active = request.POST.get('is_active') == 'on'
            config.effective_from = eff_from
            config.effective_to = eff_to
            for f, v in decimals_map.items():
                setattr(config, f, v)
            config.standard_avg_speed_kmph = max(std_speed, 15)
            config.early_min_lead_hours = early_lead
            config.express_min_lead_hours = express_lead
            config.free_cancellation_hours = free_cancel_hrs
            config.require_available_driver_for_priority = request.POST.get('require_available_driver_for_priority') == 'on'
            config.cancellation_policy_text = request.POST.get('cancellation_policy_text', '').strip()
            config.customer_booking_terms = request.POST.get('customer_booking_terms', '').strip()
            config.updated_by = request.user
            config.save()
            log_activity(request, ActivityLog.Action.UPDATE, 'bookings', f'Updated pricing config for {org.code}', obj=config)
            messages.success(request, f'Commercial pricing rules saved for {org.name}.')
            return redirect(f"{request.path}?org={org.pk}")

        if form_section == 'category_rates' and config:
            errors = False
            with transaction.atomic():
                for v_code, _ in Vehicle.VehicleType.choices:
                    base_r = parse_decimal(request.POST.get(f'cat_{v_code}_base_rate'), '0.00')
                    km_r = parse_decimal(request.POST.get(f'cat_{v_code}_per_km_rate'), '0.00')
                    min_c = parse_decimal(request.POST.get(f'cat_{v_code}_min_charge'), '0.00')
                    load_c = parse_decimal(request.POST.get(f'cat_{v_code}_loading'), '0.00')
                    unload_c = parse_decimal(request.POST.get(f'cat_{v_code}_unloading'), '0.00')
                    if any(x is None or x < 0 for x in (base_r, km_r, min_c, load_c, unload_c)):
                        errors = True
                        break
                    VehicleCategoryRate.objects.update_or_create(
                        pricing_config=config,
                        vehicle_type=v_code,
                        defaults={
                            'base_rate': base_r,
                            'per_km_rate': km_r,
                            'min_booking_charge': min_c,
                            'loading_charge': load_c,
                            'unloading_charge': unload_c,
                            'is_active': request.POST.get(f'cat_{v_code}_active') == 'on',
                        },
                    )
            if errors:
                messages.error(request, 'All category rates must be valid non-negative numbers.')
            else:
                messages.success(request, 'Vehicle category tariff rates updated.')
            return redirect(f"{request.path}?org={org.pk}")

        if form_section == 'vehicle_override':
            vehicle = safe_get_by_pk(Vehicle.objects.filter(organization=org), request.POST.get('vehicle_id'))
            if not vehicle:
                messages.error(request, 'Vehicle not found in this organization.')
                return redirect(f"{request.path}?org={org.pk}")

            def _opt_dec(key):
                raw = request.POST.get(key, '').strip()
                if not raw:
                    return None
                val = parse_decimal(raw)
                return val

            b_ov = _opt_dec('base_rate_override')
            k_ov = _opt_dec('per_km_rate_override')
            m_ov = _opt_dec('min_charge_override')
            vol_cbm = _opt_dec('cargo_volume_cbm')
            if any(v is not None and v < 0 for v in (b_ov, k_ov, m_ov, vol_cbm)):
                messages.error(request, 'Vehicle override rates and cargo volume must be non-negative.')
                return redirect(f"{request.path}?org={org.pk}")

            vehicle.body_type = request.POST.get('body_type', '').strip()[:60]
            vehicle.cargo_volume_cbm = vol_cbm
            vehicle.suitable_goods_categories = request.POST.get('suitable_goods_categories', '').strip()[:255]
            vehicle.base_rate_override = b_ov
            vehicle.per_km_rate_override = k_ov
            vehicle.min_charge_override = m_ov
            vehicle.supports_early_delivery = request.POST.get('supports_early_delivery') == 'on'
            vehicle.supports_express_delivery = request.POST.get('supports_express_delivery') == 'on'
            vehicle.save()
            messages.success(request, f'Commercial pricing & capabilities updated for {vehicle.registration_number}.')
            return redirect(f"{request.path}?org={org.pk}")

    category_rates_map = {}
    if config:
        for cr in config.category_rates.all():
            category_rates_map[cr.vehicle_type] = cr
    category_rows = [
        (code, label, category_rates_map.get(code))
        for code, label in Vehicle.VehicleType.choices
    ]
    vehicles = Vehicle.objects.filter(organization=org).order_by('registration_number')
    pending_requests = scope_queryset_to_org(
        BookingChangeRequest.objects.filter(organization=org, status=BookingChangeRequest.Status.PENDING)
        .select_related('booking', 'customer'),
        request,
    )[:20]

    return render(request, 'bookings/pricing_config.html', {
        'org': org,
        'organizations': organizations,
        'config': config,
        'category_rows': category_rows,
        'vehicles': vehicles,
        'pending_requests': pending_requests,
        'goods_categories': Booking.GoodsCategory.choices,
    })


@role_required(*OPERATIONS_ROLES)
def booking_change_request_action(request, pk):
    """Approve or reject a customer's modification or cancellation request."""
    if request.method != 'POST':
        return redirect('bookings:list')
    cr = get_org_object_or_404(
        BookingChangeRequest.objects.select_related('booking', 'customer', 'organization'),
        request,
        pk=pk,
    )
    booking = cr.booking
    decision = request.POST.get('decision', '').strip()
    remarks = request.POST.get('staff_remarks', '').strip()

    if cr.status != BookingChangeRequest.Status.PENDING:
        messages.warning(request, 'This request has already been processed.')
        return redirect('bookings:detail', pk=booking.pk)

    if decision == 'reject':
        cr.status = BookingChangeRequest.Status.REJECTED
        cr.staff_remarks = remarks or 'Rejected by dispatch team.'
        cr.reviewed_by = request.user
        cr.reviewed_at = timezone.now()
        cr.save()
        if booking.customer.user:
            notify_user(
                booking.customer.user,
                f'{cr.get_request_type_display()} Declined: {booking.booking_id}',
                f'Your {cr.get_request_type_display().lower()} on booking {booking.booking_id} was declined. {cr.staff_remarks}',
                category=Notification.Category.BOOKING,
                link=f'/customer-portal/bookings/{booking.pk}/',
                organization=booking.organization,
            )
        messages.info(request, f'Request #{cr.pk} rejected and customer notified.')
        return redirect('bookings:detail', pk=booking.pk)

    if decision == 'approve':
        with transaction.atomic():
            if cr.request_type == BookingChangeRequest.RequestType.CANCELLATION:
                if booking.trips.exclude(status=Trip.Status.CANCELLED).exists():
                    messages.error(request, 'Cancel active trips before approving booking cancellation.')
                    return redirect('bookings:detail', pk=booking.pk)
                booking.status = Booking.Status.CANCELLED
                booking.cancellation_reason = cr.reason
                booking.cancellation_fee = cr.estimated_fee_impact
                booking.save()
            else:
                changes = cr.requested_changes or {}
                if changes.get('pickup_address'):
                    booking.pickup_address = changes['pickup_address']
                if changes.get('delivery_address'):
                    booking.delivery_address = changes['delivery_address']
                if changes.get('pickup_date'):
                    parsed_p = parse_date_safe(changes['pickup_date'])
                    if parsed_p:
                        booking.pickup_date = parsed_p
                if changes.get('expected_delivery_date'):
                    parsed_d = parse_date_safe(changes['expected_delivery_date'])
                    if parsed_d:
                        booking.expected_delivery_date = parsed_d
                if changes.get('material_description'):
                    booking.material_description = changes['material_description']
                if changes.get('delivery_priority') in Booking.DeliveryPriority.values:
                    booking.delivery_priority = changes['delivery_priority']
                if 'loading_required' in changes:
                    booking.loading_required = bool(changes['loading_required'])
                if 'unloading_required' in changes:
                    booking.unloading_required = bool(changes['unloading_required'])
                if 'is_fragile' in changes:
                    booking.is_fragile = bool(changes['is_fragile'])
                if 'special_instructions' in changes:
                    booking.special_instructions = changes['special_instructions']

                pricing = calculate_booking_pricing(
                    organization=booking.organization,
                    vehicle=booking.assigned_vehicle or booking.requested_vehicle,
                    distance_km=booking.estimated_distance_km,
                    weight=booking.weight,
                    weight_unit=booking.weight_unit,
                    is_fragile=booking.is_fragile,
                    loading_required=booking.loading_required,
                    unloading_required=booking.unloading_required,
                    extra_stops_count=booking.extra_stops_count,
                    delivery_priority=booking.delivery_priority,
                    pickup_date=booking.pickup_date or booking.booking_date,
                )
                decs = pricing['decimals']
                if pricing['snapshot'].get('pricing_configured'):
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

            cr.status = BookingChangeRequest.Status.APPROVED
            cr.staff_remarks = remarks or 'Approved by dispatch team.'
            cr.reviewed_by = request.user
            cr.reviewed_at = timezone.now()
            cr.save()

        log_activity(request, ActivityLog.Action.UPDATE, 'bookings', f'Approved {cr.request_type} on {booking.booking_id}', obj=booking)
        if booking.customer.user:
            notify_user(
                booking.customer.user,
                f'{cr.get_request_type_display()} Approved: {booking.booking_id}',
                f'Your {cr.get_request_type_display().lower()} for booking {booking.booking_id} was approved. {cr.staff_remarks}',
                category=Notification.Category.BOOKING,
                link=f'/customer-portal/bookings/{booking.pk}/',
                organization=booking.organization,
            )
        messages.success(request, f'Request #{cr.pk} approved and booking updated.')
    return redirect('bookings:detail', pk=booking.pk)


@role_required(*OPERATIONS_ROLES)
def booking_document_upload(request, pk):
    """Allow authorized dispatch staff to attach supporting transport documents to a booking."""
    if request.method != 'POST':
        return redirect('bookings:detail', pk=pk)
    booking = get_org_object_or_404(Booking, request, pk=pk)
    title = request.POST.get('title', '').strip()[:150]
    doc_type = request.POST.get('doc_type', BookingDocument.DocType.OTHER).strip()
    if doc_type not in BookingDocument.DocType.values:
        doc_type = BookingDocument.DocType.OTHER
    uploaded_file = request.FILES.get('file')
    notes = request.POST.get('notes', '').strip()[:255]
    is_visible = request.POST.get('is_customer_visible') == 'on'

    ok, err = validate_uploaded_file(uploaded_file, ALLOWED_DOCUMENT_EXTENSIONS)
    if not title or not uploaded_file:
        messages.error(request, 'Title and file are required.')
    elif not ok:
        messages.error(request, err)
    else:
        BookingDocument.objects.create(
            organization=booking.organization,
            booking=booking,
            uploaded_by=request.user,
            title=title,
            doc_type=doc_type,
            file=uploaded_file,
            notes=notes,
            is_customer_visible=is_visible,
        )
        messages.success(request, f'Document "{title}" uploaded to booking {booking.booking_id}.')
    return redirect('bookings:detail', pk=booking.pk)
