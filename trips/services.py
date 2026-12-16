import hashlib
import secrets
from datetime import timedelta
from django.db import transaction
from django.utils import timezone

from accounts.models import ActivityLog
from accounts.utils import decode_base64_image, log_activity, validate_uploaded_file, ALLOWED_IMAGE_EXTENSIONS
from bookings.models import Booking
from drivers.models import Driver
from maintenance.models import MaintenanceRecord
from notifications.models import Notification
from notifications.services import notify_org_staff, notify_user
from trips.models import Trip, TripLocationLog, VehicleGPSTracker
from vehicles.models import Vehicle


def check_vehicle_and_driver_conflict(vehicle, driver, exclude_trip_pk=None):
    """Ensure neither vehicle nor driver is unavailable or on another overlapping active trip."""
    if not vehicle.is_available_for_trip and (
        exclude_trip_pk is None or not Trip.objects.filter(pk=exclude_trip_pk, vehicle=vehicle, status__in=Trip.ACTIVE_STATUSES).exists()
    ):
        return f'Vehicle {vehicle.registration_number} is currently {vehicle.get_status_display()} and unavailable.'

    if not driver.is_available_for_trip and (
        exclude_trip_pk is None or not Trip.objects.filter(pk=exclude_trip_pk, driver=driver, status__in=Trip.ACTIVE_STATUSES).exists()
    ):
        return f'Driver {driver.full_name} is currently {driver.get_status_display()} and unavailable.'

    if driver.is_licence_expired:
        return f'Driver {driver.full_name} has an expired driving licence ({driver.licence_expiry}) and cannot be dispatched.'

    veh_qs = Trip.objects.filter(vehicle=vehicle, status__in=Trip.ACTIVE_STATUSES)
    drv_qs = Trip.objects.filter(driver=driver, status__in=Trip.ACTIVE_STATUSES)
    if exclude_trip_pk:
        veh_qs = veh_qs.exclude(pk=exclude_trip_pk)
        drv_qs = drv_qs.exclude(pk=exclude_trip_pk)

    if veh_qs.exists():
        conflict = veh_qs.first()
        return f'Vehicle {vehicle.registration_number} is already assigned to active trip {conflict.trip_id}.'
    if drv_qs.exists():
        conflict = drv_qs.first()
        return f'Driver {driver.full_name} is already assigned to active trip {conflict.trip_id}.'
    return ''


def create_trip_atomic(*, booking, vehicle, driver, starting_location, destination,
                       starting_km, expected_arrival=None, loading_details='',
                       notes='', start_immediately=False, user=None, request=None):
    """Create a trip atomically with vehicle/driver lock & conflict checks."""
    with transaction.atomic():
        vehicle = Vehicle.objects.select_for_update().get(pk=vehicle.pk)
        driver = Driver.objects.select_for_update().get(pk=driver.pk)
        booking = Booking.objects.select_for_update().get(pk=booking.pk)

        if booking.status == Booking.Status.CANCELLED:
            raise ValueError('Cannot create a trip for a cancelled booking.')
        if vehicle.organization_id != booking.organization_id or driver.organization_id != booking.organization_id:
            raise ValueError('Vehicle, driver, and booking must belong to the same organization.')

        conflict_err = check_vehicle_and_driver_conflict(vehicle, driver)
        if conflict_err:
            raise ValueError(conflict_err)

        initial_status = Trip.Status.IN_TRANSIT if start_immediately else Trip.Status.SCHEDULED
        start_dt = timezone.now() if start_immediately else None

        trip = Trip.objects.create(
            organization=booking.organization,
            branch=booking.branch,
            booking=booking,
            vehicle=vehicle,
            driver=driver,
            starting_location=starting_location,
            destination=destination,
            start_time=start_dt,
            expected_arrival=expected_arrival,
            starting_km=starting_km,
            loading_details=loading_details,
            notes=notes,
            status=initial_status,
            created_by=user,
        )

        booking.assigned_vehicle = vehicle
        booking.assigned_driver = driver
        if start_immediately:
            vehicle.status = Vehicle.Status.ON_TRIP
            driver.status = Driver.Status.ON_TRIP
            booking.status = Booking.Status.IN_TRANSIT
        else:
            if booking.status in (Booking.Status.PENDING, Booking.Status.CONFIRMED):
                booking.status = Booking.Status.VEHICLE_ASSIGNED
        vehicle.save(update_fields=['status', 'updated_at'])
        driver.save(update_fields=['status', 'updated_at'])
        booking.save()

        log_activity(request, ActivityLog.Action.CREATE, 'trips', f'Created trip {trip.trip_id}', obj=trip, user=user)

        if driver.user:
            notify_user(
                driver.user,
                f'Trip Assigned: {trip.trip_id}',
                f'You are assigned to trip {trip.trip_id} ({starting_location} -> {destination}) with vehicle {vehicle.registration_number}.',
                category=Notification.Category.TRIP,
                link=f'/driver-portal/trips/{trip.pk}/',
                organization=trip.organization,
                send_email=True,
            )
        if start_immediately and booking.customer.user:
            notify_user(
                booking.customer.user,
                f'Trip Started: {trip.trip_id}',
                f'Your shipment for booking {booking.booking_id} is now In Transit.',
                category=Notification.Category.TRIP,
                link=f'/customer-portal/bookings/{booking.pk}/',
                organization=trip.organization,
                send_email=True,
            )
        return trip


def start_trip_atomic(trip, starting_km=None, user=None, request=None):
    with transaction.atomic():
        trip = Trip.objects.select_for_update().select_related('vehicle', 'driver', 'booking').get(pk=trip.pk)
        if trip.status != Trip.Status.SCHEDULED:
            raise ValueError('Only scheduled trips can be started.')

        vehicle = Vehicle.objects.select_for_update().get(pk=trip.vehicle_id)
        driver = Driver.objects.select_for_update().get(pk=trip.driver_id)

        if vehicle.status in (Vehicle.Status.MAINTENANCE, Vehicle.Status.INACTIVE, Vehicle.Status.ON_TRIP):
            raise ValueError(f'Vehicle {vehicle.registration_number} is {vehicle.get_status_display()} and cannot start.')
        if driver.status in (Driver.Status.ON_LEAVE, Driver.Status.INACTIVE, Driver.Status.ON_TRIP):
            raise ValueError(f'Driver {driver.full_name} is {driver.get_status_display()} and cannot start.')
        if driver.is_licence_expired:
            raise ValueError(f'Driver {driver.full_name} has an expired driving licence ({driver.licence_expiry}) and cannot start a trip.')
        if Trip.objects.filter(vehicle=vehicle, status__in=Trip.ACTIVE_STATUSES).exclude(pk=trip.pk).exclude(status=Trip.Status.SCHEDULED).exists():
            raise ValueError(f'Vehicle {vehicle.registration_number} is already active on another trip.')
        if Trip.objects.filter(driver=driver, status__in=Trip.ACTIVE_STATUSES).exclude(pk=trip.pk).exclude(status=Trip.Status.SCHEDULED).exists():
            raise ValueError(f'Driver {driver.full_name} is already active on another trip.')

        if starting_km is not None:
            trip.starting_km = starting_km
        trip.status = Trip.Status.IN_TRANSIT
        trip.start_time = trip.start_time or timezone.now()
        trip.save()

        vehicle.status = Vehicle.Status.ON_TRIP
        vehicle.save(update_fields=['status', 'updated_at'])
        driver.status = Driver.Status.ON_TRIP
        driver.save(update_fields=['status', 'updated_at'])

        booking = trip.booking
        booking.status = Booking.Status.IN_TRANSIT
        booking.save(update_fields=['status', 'updated_at'])

        log_activity(request, ActivityLog.Action.STATUS_CHANGE, 'trips', f'Started trip {trip.trip_id}', obj=trip, user=user)
        notify_org_staff(
            trip.organization,
            f'Trip Started: {trip.trip_id}',
            f'Trip {trip.trip_id} ({trip.starting_location} -> {trip.destination}) started by {driver.full_name}.',
            category=Notification.Category.TRIP,
            link=f'/trips/{trip.pk}/',
        )
        if booking.customer.user:
            notify_user(
                booking.customer.user,
                f'Shipment In Transit: {booking.booking_id}',
                f'Trip {trip.trip_id} has started from {trip.starting_location}.',
                category=Notification.Category.TRIP,
                link=f'/customer-portal/bookings/{booking.pk}/',
                organization=trip.organization,
                send_email=True,
                email_context={
                    'details': [
                        ('Trip ID', trip.trip_id),
                        ('Booking ID', booking.booking_id),
                        ('Origin', trip.starting_location),
                        ('Destination', trip.destination),
                    ],
                },
            )
        return trip


def complete_trip_atomic(trip, *, ending_km, unloading_details='', delivery_proof=None,
                         signature_data_url='', confirmed_by_name='', user=None, request=None):
    if ending_km is None or ending_km < trip.starting_km:
        raise ValueError(f'Ending KM ({ending_km}) must be greater than or equal to Starting KM ({trip.starting_km}).')

    if delivery_proof:
        ok, err = validate_uploaded_file(delivery_proof, allowed_extensions=ALLOWED_IMAGE_EXTENSIONS)
        if not ok:
            raise ValueError(err)

    sig_file = decode_base64_image(signature_data_url, prefix=f'sig_{trip.trip_id}') if signature_data_url else None

    with transaction.atomic():
        trip = Trip.objects.select_for_update().select_related('vehicle', 'driver', 'booking').get(pk=trip.pk)
        if trip.status in (Trip.Status.COMPLETED, Trip.Status.CANCELLED):
            raise ValueError('This trip is already closed.')

        trip.ending_km = ending_km
        trip.actual_arrival = timezone.now()
        trip.status = Trip.Status.COMPLETED
        if unloading_details:
            trip.unloading_details = unloading_details
        if delivery_proof:
            trip.delivery_proof = delivery_proof
        if sig_file:
            trip.customer_signature = sig_file
        if confirmed_by_name or sig_file:
            trip.customer_confirmed = True
            trip.confirmed_by_name = confirmed_by_name or trip.booking.customer.name
            trip.confirmed_at = timezone.now()
        trip.save()

        vehicle = Vehicle.objects.select_for_update().get(pk=trip.vehicle_id)
        if ending_km > vehicle.current_odometer:
            vehicle.current_odometer = ending_km
        if not Trip.objects.filter(vehicle=vehicle, status__in=Trip.ACTIVE_STATUSES).exclude(pk=trip.pk).exists():
            if vehicle.status == Vehicle.Status.ON_TRIP:
                has_active_maint = MaintenanceRecord.objects.filter(
                    vehicle=vehicle,
                    status=MaintenanceRecord.Status.IN_PROGRESS,
                ).exists()
                vehicle.status = Vehicle.Status.MAINTENANCE if has_active_maint else Vehicle.Status.AVAILABLE
        vehicle.save(update_fields=['current_odometer', 'status', 'updated_at'])

        # Re-evaluate rule-based maintenance predictions after trip odometer update
        from maintenance.predictor import evaluate_and_notify_vehicle
        evaluate_and_notify_vehicle(vehicle)

        driver = Driver.objects.select_for_update().get(pk=trip.driver_id)
        if not Trip.objects.filter(driver=driver, status__in=Trip.ACTIVE_STATUSES).exclude(pk=trip.pk).exists():
            if driver.status == Driver.Status.ON_TRIP:
                driver.status = Driver.Status.AVAILABLE
        driver.save(update_fields=['status', 'updated_at'])

        booking = trip.booking
        if not booking.trips.filter(status__in=Trip.ACTIVE_STATUSES).exists():
            booking.status = Booking.Status.DELIVERED
            booking.save(update_fields=['status', 'updated_at'])

        log_activity(
            request,
            ActivityLog.Action.STATUS_CHANGE,
            'trips',
            f'Completed trip {trip.trip_id} ({trip.total_distance} km)',
            obj=trip,
            user=user,
        )
        notify_org_staff(
            trip.organization,
            f'Trip Completed: {trip.trip_id}',
            f'Trip {trip.trip_id} completed. Distance covered: {trip.total_distance} km.',
            category=Notification.Category.TRIP,
            link=f'/trips/{trip.pk}/',
        )
        if booking.customer.user:
            notify_user(
                booking.customer.user,
                f'Delivery Completed: {booking.booking_id}',
                f'Your shipment under booking {booking.booking_id} (Trip {trip.trip_id}) has been delivered.',
                category=Notification.Category.TRIP,
                link=f'/customer-portal/bookings/{booking.pk}/',
                organization=trip.organization,
                send_email=True,
                email_context={
                    'details': [
                        ('Booking ID', booking.booking_id),
                        ('Trip ID', trip.trip_id),
                        ('Destination', trip.destination),
                        ('Distance Covered', f'{trip.total_distance} km'),
                        ('Delivery Proof', 'Available in Customer Portal' if trip.delivery_proof else 'Confirmed'),
                    ],
                },
            )
        return trip


def cancel_trip_atomic(trip, user=None, request=None):
    with transaction.atomic():
        trip = Trip.objects.select_for_update().select_related('vehicle', 'driver', 'booking').get(pk=trip.pk)
        if trip.status == Trip.Status.COMPLETED:
            raise ValueError('Completed trips cannot be cancelled.')
        if trip.status == Trip.Status.CANCELLED:
            return trip

        trip.status = Trip.Status.CANCELLED
        trip.save(update_fields=['status', 'updated_at'])

        vehicle = Vehicle.objects.select_for_update().get(pk=trip.vehicle_id)
        if vehicle.status == Vehicle.Status.ON_TRIP and not Trip.objects.filter(
            vehicle=vehicle, status__in=[Trip.Status.IN_TRANSIT, Trip.Status.LOADING, Trip.Status.UNLOADING]
        ).exists():
            has_active_maint = MaintenanceRecord.objects.filter(
                vehicle=vehicle,
                status=MaintenanceRecord.Status.IN_PROGRESS,
            ).exists()
            vehicle.status = Vehicle.Status.MAINTENANCE if has_active_maint else Vehicle.Status.AVAILABLE
            vehicle.save(update_fields=['status', 'updated_at'])

        driver = Driver.objects.select_for_update().get(pk=trip.driver_id)
        if driver.status == Driver.Status.ON_TRIP and not Trip.objects.filter(
            driver=driver, status__in=[Trip.Status.IN_TRANSIT, Trip.Status.LOADING, Trip.Status.UNLOADING]
        ).exists():
            driver.status = Driver.Status.AVAILABLE
            driver.save(update_fields=['status', 'updated_at'])

        booking = trip.booking
        if booking and booking.status == Booking.Status.IN_TRANSIT and not booking.trips.filter(
            status__in=[Trip.Status.IN_TRANSIT, Trip.Status.LOADING, Trip.Status.UNLOADING]
        ).exclude(pk=trip.pk).exists():
            booking.status = (
                Booking.Status.VEHICLE_ASSIGNED
                if (booking.assigned_vehicle_id or booking.assigned_driver_id)
                else Booking.Status.CONFIRMED
            )
            booking.save(update_fields=['status', 'updated_at'])

        log_activity(request, ActivityLog.Action.STATUS_CHANGE, 'trips', f'Cancelled trip {trip.trip_id}', obj=trip, user=user)
        return trip


def record_gps_location(trip=None, latitude=None, longitude=None, speed_kmh=None,
                        location_note='', user=None, vehicle=None, heading_deg=None,
                        odometer_km=None, source=TripLocationLog.Source.MANUAL):
    """Record a validated real GPS ping on a trip and/or vehicle (never fabricated)."""
    target_vehicle = vehicle or (trip.vehicle if trip else None)
    log = TripLocationLog.objects.create(
        trip=trip,
        vehicle=target_vehicle,
        latitude=latitude,
        longitude=longitude,
        speed_kmh=speed_kmh,
        heading_deg=heading_deg,
        odometer_km=odometer_km,
        source=source,
        location_note=location_note[:255],
        recorded_by=user,
    )
    if target_vehicle and odometer_km is not None and odometer_km > target_vehicle.current_odometer:
        target_vehicle.current_odometer = odometer_km
        target_vehicle.save(update_fields=['current_odometer', 'updated_at'])
        from maintenance.predictor import evaluate_and_notify_vehicle
        evaluate_and_notify_vehicle(target_vehicle)
    return log


def compute_gps_freshness(last_recorded_at, stale_minutes=30):
    """Return freshness dict ('live', 'outdated', or 'none') for honest GPS display."""
    if not last_recorded_at:
        return {'state': 'none', 'label': 'No GPS Signal', 'badge_class': 'bg-secondary-subtle text-dark'}
    age = timezone.now() - last_recorded_at
    if age <= timedelta(minutes=stale_minutes):
        return {'state': 'live', 'label': 'Live', 'badge_class': 'bg-success-subtle text-success'}
    mins = int(age.total_seconds() // 60)
    if mins < 120:
        age_txt = f'{mins}m ago'
    else:
        age_txt = f'{mins // 60}h ago'
    return {'state': 'outdated', 'label': f'Outdated ({age_txt})', 'badge_class': 'bg-warning-subtle text-warning-emphasis'}


def hash_device_key(raw_key):
    return hashlib.sha256(raw_key.encode('utf-8')).hexdigest()


def register_gps_tracker(vehicle, device_id, device_name=''):
    """Create or rotate a VehicleGPSTracker and return (tracker, raw_api_key)."""
    raw_key = f"tms_gps_{secrets.token_urlsafe(24)}"
    tracker, _ = VehicleGPSTracker.objects.update_or_create(
        vehicle=vehicle,
        defaults={
            'device_id': device_id.strip(),
            'device_name': device_name.strip(),
            'api_key_hash': hash_device_key(raw_key),
            'is_active': True,
        },
    )
    return tracker, raw_key
