from datetime import date, timedelta
from decimal import Decimal
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from bookings.models import Booking
from customers.models import Customer
from drivers.models import Driver
from expenses.models import Expense
from fuel.models import FuelEntry
from maintenance.models import MaintenanceRecord
from notifications.models import Notification
from notifications.services import generate_system_reminders
from organizations.models import Organization
from trips.models import Trip
from vehicles.models import Vehicle


class FleetOperationsAndIsolationTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(
            name='Swift Freight', code='SWIFT', phone='9988776655', address='Pune'
        )
        self.tm = User.objects.create_user(
            username='tm1', password='Password@123', role=User.Role.TRANSPORT_MANAGER, organization=self.org
        )
        self.drv_user_1 = User.objects.create_user(
            username='drv_u1', password='Password@123', role=User.Role.DRIVER, organization=self.org
        )
        self.drv_user_2 = User.objects.create_user(
            username='drv_u2', password='Password@123', role=User.Role.DRIVER, organization=self.org
        )
        self.cust_user_1 = User.objects.create_user(
            username='cust_u1', password='Password@123', role=User.Role.CUSTOMER, organization=self.org
        )
        self.cust_user_2 = User.objects.create_user(
            username='cust_u2', password='Password@123', role=User.Role.CUSTOMER, organization=self.org
        )

        self.vehicle = Vehicle.objects.create(
            organization=self.org,
            registration_number='MH12TR1001',
            name='Tata 1613',
            current_odometer=10000,
            insurance_expiry=date.today() + timedelta(days=5),
        )
        self.driver1 = Driver.objects.create(
            organization=self.org,
            user=self.drv_user_1,
            full_name='Ramesh Patil',
            phone='9000011111',
            licence_number='MH12-DL-001',
            licence_expiry=date.today() + timedelta(days=10),
        )
        self.driver2 = Driver.objects.create(
            organization=self.org,
            user=self.drv_user_2,
            full_name='Suresh Jadhav',
            phone='9000022222',
            licence_number='MH12-DL-002',
        )
        self.customer1 = Customer.objects.create(
            organization=self.org, user=self.cust_user_1, name='Acme Steel', mobile='9111100001', address='Pune'
        )
        self.customer2 = Customer.objects.create(
            organization=self.org, user=self.cust_user_2, name='Zenith Foods', mobile='9111100002', address='Mumbai'
        )

    def test_booking_trip_lifecycle_conflict_and_distance(self):
        self.client.force_login(self.tm)
        # Create Booking with advance
        resp = self.client.post(reverse('bookings:create'), {
            'customer': self.customer1.pk,
            'booking_date': date.today().isoformat(),
            'pickup_address': 'Pune',
            'delivery_address': 'Mumbai',
            'material_description': 'Steel Rods',
            'weight': '10.00',
            'weight_unit': 'Tons',
            'quantity': '5',
            'transport_charges': '20000.00',
            'loading_charges': '1500.00',
            'unloading_charges': '1500.00',
            'other_charges': '0.00',
            'advance_amount': '5000.00',
            'advance_payment_method': 'upi',
            'assigned_vehicle': self.vehicle.pk,
            'assigned_driver': self.driver1.pk,
        })
        booking = Booking.objects.first()
        self.assertIsNotNone(booking)
        self.assertRedirects(resp, reverse('bookings:detail', args=[booking.pk]))
        self.assertEqual(booking.total_charges, Decimal('23000.00'))
        self.assertEqual(booking.remaining_balance, Decimal('18000.00'))
        self.assertEqual(booking.status, Booking.Status.VEHICLE_ASSIGNED)

        # QR code and public tracking work
        self.assertEqual(self.client.get(reverse('bookings:qr_code', args=[booking.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('bookings:track', args=[booking.tracking_token])).status_code, 200)

        # Create Trip and start immediately
        resp = self.client.post(reverse('trips:create'), {
            'booking': booking.pk,
            'vehicle': self.vehicle.pk,
            'driver': self.driver1.pk,
            'starting_location': 'Pune',
            'destination': 'Mumbai',
            'starting_km': '10000',
            'start_immediately': 'on',
        })
        trip = Trip.objects.first()
        self.assertRedirects(resp, reverse('trips:detail', args=[trip.pk]))
        self.vehicle.refresh_from_db()
        self.driver1.refresh_from_db()
        self.assertEqual(self.vehicle.status, Vehicle.Status.ON_TRIP)
        self.assertEqual(self.driver1.status, Driver.Status.ON_TRIP)

        # Overlapping trip assignment must be blocked
        booking2 = Booking.objects.create(
            organization=self.org,
            customer=self.customer2,
            pickup_address='Pune',
            delivery_address='Nashik',
            material_description='Food',
            transport_charges=Decimal('10000.00'),
        )
        self.client.post(reverse('trips:create'), {
            'booking': booking2.pk,
            'vehicle': self.vehicle.pk,
            'driver': self.driver2.pk,
            'starting_location': 'Pune',
            'destination': 'Nashik',
            'starting_km': '10000',
        })
        self.assertEqual(Trip.objects.count(), 1)

        # Cannot complete trip with ending_km < starting_km
        self.client.post(reverse('trips:complete', args=[trip.pk]), {'ending_km': '9900'})
        trip.refresh_from_db()
        self.assertEqual(trip.status, Trip.Status.IN_TRANSIT)

        # Complete trip validly
        self.client.post(reverse('trips:complete', args=[trip.pk]), {
            'ending_km': '10160',
            'confirmed_by_name': 'Warehouse Mgr',
        })
        trip.refresh_from_db()
        self.vehicle.refresh_from_db()
        self.driver1.refresh_from_db()
        booking.refresh_from_db()
        self.assertEqual(trip.status, Trip.Status.COMPLETED)
        self.assertEqual(trip.total_distance, 160)
        self.assertEqual(self.vehicle.status, Vehicle.Status.AVAILABLE)
        self.assertEqual(self.driver1.status, Driver.Status.AVAILABLE)
        self.assertEqual(booking.status, Booking.Status.DELIVERED)

    def test_fuel_and_maintenance_sync_no_double_counting_and_status(self):
        self.client.force_login(self.tm)
        # Fuel entry auto-creates exactly 1 Expense
        self.client.post(reverse('fuel:create'), {
            'vehicle': self.vehicle.pk,
            'fuel_date': date.today().isoformat(),
            'fuel_type': FuelEntry.FuelType.DIESEL,
            'quantity_litres': '50.00',
            'rate_per_litre': '92.00',
            'fuel_station': 'HP Pump',
        })
        fuel = FuelEntry.objects.first()
        self.assertEqual(fuel.total_cost, Decimal('4600.00'))
        self.assertEqual(Expense.objects.filter(fuel_entry=fuel).count(), 1)
        self.assertEqual(Expense.objects.filter(vehicle=self.vehicle).count(), 1)

        # Maintenance in progress puts vehicle in Maintenance, completed restores Available
        self.client.post(reverse('maintenance:create'), {
            'vehicle': self.vehicle.pk,
            'maintenance_type': MaintenanceRecord.MaintenanceType.SERVICING,
            'service_date': date.today().isoformat(),
            'garage_name': 'Tata Service',
            'service_cost': '3500.00',
            'status': MaintenanceRecord.Status.IN_PROGRESS,
        })
        self.vehicle.refresh_from_db()
        self.assertEqual(self.vehicle.status, Vehicle.Status.MAINTENANCE)
        maint = MaintenanceRecord.objects.first()
        self.assertEqual(Expense.objects.filter(maintenance_record=maint).count(), 1)

        self.client.post(reverse('maintenance:edit', args=[maint.pk]), {
            'vehicle': self.vehicle.pk,
            'maintenance_type': MaintenanceRecord.MaintenanceType.SERVICING,
            'service_date': date.today().isoformat(),
            'garage_name': 'Tata Service',
            'service_cost': '3500.00',
            'status': MaintenanceRecord.Status.COMPLETED,
        })
        self.vehicle.refresh_from_db()
        self.assertEqual(self.vehicle.status, Vehicle.Status.AVAILABLE)

    def test_driver_and_customer_data_isolation(self):
        booking1 = Booking.objects.create(
            organization=self.org, customer=self.customer1,
            pickup_address='Pune', delivery_address='Goa', material_description='Parts',
            transport_charges=Decimal('15000.00'),
        )
        booking2 = Booking.objects.create(
            organization=self.org, customer=self.customer2,
            pickup_address='Mumbai', delivery_address='Surat', material_description='Oil',
            transport_charges=Decimal('12000.00'),
        )
        trip1 = Trip.objects.create(
            organization=self.org, booking=booking1, vehicle=self.vehicle, driver=self.driver1,
            starting_location='Pune', destination='Goa', starting_km=10000,
        )

        # Driver 2 cannot access Driver 1's trip
        self.client.force_login(self.drv_user_2)
        self.assertEqual(self.client.get(reverse('dashboard:driver_trip_detail', args=[trip1.pk])).status_code, 404)

        # Driver 1 can access and start their own trip
        self.client.force_login(self.drv_user_1)
        self.assertEqual(self.client.get(reverse('dashboard:driver_trip_detail', args=[trip1.pk])).status_code, 200)
        self.client.post(reverse('dashboard:driver_trip_detail', args=[trip1.pk]), {
            'action': 'start',
            'starting_km': '10005',
        })
        trip1.refresh_from_db()
        self.assertEqual(trip1.status, Trip.Status.IN_TRANSIT)

        # Customer 1 cannot access Customer 2's booking
        self.client.force_login(self.cust_user_1)
        self.assertEqual(self.client.get(reverse('dashboard:customer_booking_detail', args=[booking1.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('dashboard:customer_booking_detail', args=[booking2.pk])).status_code, 404)

    def test_expiry_reminders_generation(self):
        count = generate_system_reminders(organization=self.org)
        self.assertGreater(count, 0)
        self.assertTrue(Notification.objects.filter(category=Notification.Category.EXPIRY).exists())
        # Running again same day does not duplicate notifications
        count_again = generate_system_reminders(organization=self.org)
        self.assertEqual(count_again, 0)

    def test_live_tracking_gps_ingest_validation_and_permissions(self):
        from datetime import timedelta
        import json
        from django.utils import timezone
        from trips.models import TripLocationLog, VehicleGPSTracker
        from trips.services import compute_gps_freshness, register_gps_tracker

        booking = Booking.objects.create(
            organization=self.org, customer=self.customer1,
            pickup_address='Pune', delivery_address='Mumbai', material_description='Steel',
            transport_charges=Decimal('10000.00'),
        )
        trip = Trip.objects.create(
            organization=self.org, booking=booking, vehicle=self.vehicle, driver=self.driver1,
            starting_location='Pune', destination='Mumbai', starting_km=10000, status=Trip.Status.IN_TRANSIT,
        )

        # Register GPS tracker device
        tracker, raw_key = register_gps_tracker(self.vehicle, 'DEV-IMEI-001', 'Teltonika FMB')

        # Unauthenticated ingest fails with 401
        resp_unauth = self.client.post(reverse('trips:gps_ingest_api'), {'latitude': '18.52', 'longitude': '73.85'})
        self.assertEqual(resp_unauth.status_code, 401)

        # Invalid device key fails with 403
        resp_bad_key = self.client.post(
            reverse('trips:gps_ingest_api'),
            data=json.dumps({'latitude': '18.52', 'longitude': '73.85'}),
            content_type='application/json',
            HTTP_X_GPS_DEVICE_ID='DEV-IMEI-001',
            HTTP_X_GPS_DEVICE_KEY='wrong-key',
        )
        self.assertEqual(resp_bad_key.status_code, 403)

        # Invalid coordinates (>90 lat) rejected with 400
        resp_bad_coords = self.client.post(
            reverse('trips:gps_ingest_api'),
            data=json.dumps({'latitude': '125.00', 'longitude': '73.85'}),
            content_type='application/json',
            HTTP_X_GPS_DEVICE_ID='DEV-IMEI-001',
            HTTP_X_GPS_DEVICE_KEY=raw_key,
        )
        self.assertEqual(resp_bad_coords.status_code, 400)

        # Valid hardware device ingest succeeds and attaches to active trip
        resp_ok = self.client.post(
            reverse('trips:gps_ingest_api'),
            data=json.dumps({'latitude': '18.520430', 'longitude': '73.856744', 'speed_kmh': '54.5', 'odometer_km': 10050}),
            content_type='application/json',
            HTTP_X_GPS_DEVICE_ID='DEV-IMEI-001',
            HTTP_X_GPS_DEVICE_KEY=raw_key,
        )
        self.assertEqual(resp_ok.status_code, 201)
        self.assertEqual(TripLocationLog.objects.filter(trip=trip, source=TripLocationLog.Source.GPS_DEVICE).count(), 1)
        self.vehicle.refresh_from_db()
        self.assertEqual(self.vehicle.current_odometer, 10050)

        # Freshness check: live now, outdated if > 30 mins
        self.assertEqual(compute_gps_freshness(timezone.now())['state'], 'live')
        self.assertEqual(compute_gps_freshness(timezone.now() - timedelta(minutes=45))['state'], 'outdated')
        self.assertEqual(compute_gps_freshness(None)['state'], 'none')

        # Tracking dashboard & history access: TM allowed, Customer denied
        self.client.force_login(self.tm)
        self.assertEqual(self.client.get(reverse('trips:live_tracking')).status_code, 200)
        self.assertEqual(self.client.get(reverse('trips:tracking_history')).status_code, 200)
        self.assertEqual(self.client.get(reverse('trips:gps_data_api', args=[trip.pk])).status_code, 200)

        # Customer 1 can read GPS API for own trip; Customer 2 gets 403
        self.client.force_login(self.cust_user_1)
        self.assertEqual(self.client.get(reverse('trips:live_tracking')).status_code, 403)
        self.assertEqual(self.client.get(reverse('trips:gps_data_api', args=[trip.pk])).status_code, 200)
        self.client.force_login(self.cust_user_2)
        self.assertEqual(self.client.get(reverse('trips:gps_data_api', args=[trip.pk])).status_code, 403)

    def test_map_referrer_policy_and_shared_leaflet_assets(self):
        from django.contrib.staticfiles import finders

        for asset in (
            'vendor/leaflet/leaflet.css',
            'vendor/leaflet/leaflet.js',
            'vendor/leaflet/images/marker-icon.png',
            'vendor/leaflet/images/marker-icon-2x.png',
            'vendor/leaflet/images/marker-shadow.png',
            'vendor/leaflet/images/layers.png',
            'vendor/leaflet/images/layers-2x.png',
            'js/smart_tms_maps.js',
        ):
            self.assertIsNotNone(finders.find(asset), msg=f'Missing static map asset: {asset}')

        booking = Booking.objects.create(
            organization=self.org, customer=self.customer1,
            pickup_address='Pune', delivery_address='Mumbai', material_description='Steel',
            transport_charges=Decimal('10000.00'),
        )
        trip = Trip.objects.create(
            organization=self.org, booking=booking, vehicle=self.vehicle, driver=self.driver1,
            starting_location='Pune', destination='Mumbai', starting_km=10000, status=Trip.Status.IN_TRANSIT,
        )

        # Public QR tracking page
        pub_resp = self.client.get(reverse('bookings:track', args=[booking.tracking_token]))
        self.assertEqual(pub_resp.status_code, 200)
        self.assertEqual(pub_resp['Referrer-Policy'], 'strict-origin-when-cross-origin')
        self.assertContains(pub_resp, 'smart_tms_maps.js')
        self.assertContains(pub_resp, 'publicTrackMap')

        # Staff map pages
        self.client.force_login(self.tm)
        for url, map_id in (
            (reverse('trips:live_tracking'), 'liveFleetMap'),
            (reverse('trips:tracking_history'), 'historyMap'),
            (reverse('trips:detail', args=[trip.pk]), 'tripDetailMap'),
        ):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp['Referrer-Policy'], 'strict-origin-when-cross-origin')
            self.assertContains(resp, 'smart_tms_maps.js')
            self.assertContains(resp, map_id)

        # Customer map page
        self.client.force_login(self.cust_user_1)
        cust_resp = self.client.get(reverse('dashboard:customer_booking_detail', args=[booking.pk]))
        self.assertEqual(cust_resp.status_code, 200)
        self.assertEqual(cust_resp['Referrer-Policy'], 'strict-origin-when-cross-origin')
        self.assertContains(cust_resp, 'customerTrackMap')
