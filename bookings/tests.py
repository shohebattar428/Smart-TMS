from datetime import date, timedelta
from decimal import Decimal
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from bookings.models import (
    Booking,
    BookingChangeRequest,
    BookingDocument,
    BookingDraft,
    CustomerFeedback,
    TransportPricingConfig,
    VehicleCategoryRate,
)
from customers.models import Customer
from drivers.models import Driver
from maintenance.models import MaintenanceRecord
from notifications.models import Notification
from organizations.models import Organization
from trips.models import Trip
from vehicles.models import Vehicle


class BookingAuditRegressionTests(TestCase):
    def setUp(self):
        self.org_a = Organization.objects.create(name='Org & Co <A>', code='ORGA', phone='9999000011', address='Mumbai')
        self.org_b = Organization.objects.create(name='Org B', code='ORGB', phone='9999000022', address='Pune')
        self.tm_a = User.objects.create_user(username='tm_bk_a', password='Password@123', role=User.Role.TRANSPORT_MANAGER, organization=self.org_a)
        self.acc_a = User.objects.create_user(username='acc_bk_a', password='Password@123', role=User.Role.ACCOUNTANT, organization=self.org_a)
        self.cust_user_a = User.objects.create_user(username='cust_bk_a', password='Password@123', role=User.Role.CUSTOMER, organization=self.org_a)
        self.cust_user_b = User.objects.create_user(username='cust_bk_b', password='Password@123', role=User.Role.CUSTOMER, organization=self.org_b)
        self.cust_a = Customer.objects.create(organization=self.org_a, user=self.cust_user_a, name='Cust & Sons', mobile='9000000001', address='Mumbai')
        self.cust_b = Customer.objects.create(organization=self.org_b, user=self.cust_user_b, name='Cust B', mobile='9000000002', address='Pune')
        self.booking_a = Booking.objects.create(
            organization=self.org_a,
            customer=self.cust_a,
            booking_date=date.today(),
            pickup_address='Mumbai',
            delivery_address='Surat',
            material_description='Steel & Pipes',
            transport_charges=Decimal('12000.00'),
            loading_charges=Decimal('500.50'),
            unloading_charges=Decimal('250.75'),
        )
        self.booking_b = Booking.objects.create(
            organization=self.org_b,
            customer=self.cust_b,
            booking_date=date.today(),
            pickup_address='Pune',
            delivery_address='Nashik',
            material_description='Cement',
            transport_charges=Decimal('8000.00'),
        )

    def test_qr_code_requires_auth_and_isolation(self):
        qr_url_a = reverse('bookings:qr_code', args=[self.booking_a.pk])
        # Anonymous rejected
        self.assertEqual(self.client.get(qr_url_a).status_code, 302)
        # Other customer cannot access Booking A's QR
        self.client.force_login(self.cust_user_b)
        self.assertEqual(self.client.get(qr_url_a).status_code, 404)
        # Owning customer & Org A staff can download PNG
        self.client.force_login(self.cust_user_a)
        resp_c = self.client.get(qr_url_a)
        self.assertEqual(resp_c.status_code, 200)
        self.assertEqual(resp_c['Content-Type'], 'image/png')

        self.client.force_login(self.tm_a)
        self.assertEqual(self.client.get(qr_url_a).status_code, 200)
        self.assertEqual(self.client.get(reverse('bookings:qr_code', args=[self.booking_b.pk])).status_code, 404)

    def test_booking_edit_renders_cleanly_and_preserves_decimal_totals(self):
        self.client.force_login(self.tm_a)
        edit_resp = self.client.get(reverse('bookings:edit', args=[self.booking_a.pk]))
        self.assertEqual(edit_resp.status_code, 200)
        detail_resp = self.client.get(reverse('bookings:detail', args=[self.booking_a.pk]))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, '751.25')
        self.assertNotContains(detail_resp, 'Generate Invoice')

        # Malformed date query filter does not crash
        self.assertEqual(self.client.get(f"{reverse('bookings:list')}?date_from=not-a-date").status_code, 200)


class CustomerBookingExperienceUpgradeTests(TestCase):
    def setUp(self):
        self.org_a = Organization.objects.create(
            name='Commercial Org A', code='COMA', phone='9999000101', address='Mumbai', default_gst_rate=Decimal('5.00')
        )
        self.org_b = Organization.objects.create(
            name='Commercial Org B', code='COMB', phone='9999000102', address='Pune', default_gst_rate=Decimal('12.00')
        )
        self.admin_a = User.objects.create_user(
            username='admin_cb_a', password='Password@123', role=User.Role.ADMIN, organization=self.org_a
        )
        self.tm_a = User.objects.create_user(
            username='tm_cb_a', password='Password@123', role=User.Role.TRANSPORT_MANAGER, organization=self.org_a
        )
        self.admin_b = User.objects.create_user(
            username='admin_cb_b', password='Password@123', role=User.Role.ADMIN, organization=self.org_b
        )
        self.cust_user_a = User.objects.create_user(
            username='cust_cb_a', password='Password@123', role=User.Role.CUSTOMER, organization=self.org_a
        )
        self.cust_user_a2 = User.objects.create_user(
            username='cust_cb_a2', password='Password@123', role=User.Role.CUSTOMER, organization=self.org_a
        )
        self.cust_user_b = User.objects.create_user(
            username='cust_cb_b', password='Password@123', role=User.Role.CUSTOMER, organization=self.org_b
        )
        self.cust_a = Customer.objects.create(
            organization=self.org_a, user=self.cust_user_a, name='Alpha Traders', mobile='9811111111', address='Mumbai'
        )
        self.cust_a2 = Customer.objects.create(
            organization=self.org_a, user=self.cust_user_a2, name='Beta Traders', mobile='9822222222', address='Thane'
        )
        self.cust_b = Customer.objects.create(
            organization=self.org_b, user=self.cust_user_b, name='Gamma Co', mobile='9833333333', address='Pune'
        )

        # Configure org pricing & category rates
        self.config_a = TransportPricingConfig.objects.create(
            organization=self.org_a,
            name='Org A 2026 Tariff',
            default_base_rate=Decimal('1500.00'),
            default_per_km_rate=Decimal('25.00'),
            default_min_charge=Decimal('2000.00'),
            loading_fee=Decimal('300.00'),
            unloading_fee=Decimal('250.00'),
            fragile_handling_fee=Decimal('400.00'),
            extra_stop_charge=Decimal('500.00'),
            toll_rate_per_km=Decimal('2.00'),
            early_delivery_surcharge=Decimal('600.00'),
            express_delivery_surcharge=Decimal('1200.00'),
            scheduled_delivery_surcharge=Decimal('200.00'),
            tax_rate_percent=Decimal('10.00'),
            bulk_weight_threshold_tons=Decimal('8.00'),
            bulk_discount_percent=Decimal('5.00'),
            pending_cancellation_fee=Decimal('100.00'),
            confirmed_cancellation_fee=Decimal('750.00'),
        )
        VehicleCategoryRate.objects.create(
            pricing_config=self.config_a,
            vehicle_type=Vehicle.VehicleType.TRUCK,
            base_rate=Decimal('2000.00'),
            per_km_rate=Decimal('30.00'),
            min_booking_charge=Decimal('3000.00'),
            loading_charge=Decimal('350.00'),
            unloading_charge=Decimal('300.00'),
        )

        # Available driver with valid licence
        self.driver_a = Driver.objects.create(
            organization=self.org_a,
            full_name='Ramesh Driver',
            phone='9800000001',
            licence_number='MH12-DL-0001',
            licence_expiry=date.today() + timedelta(days=180),
            status=Driver.Status.AVAILABLE,
        )

        # Vehicles in Org A & Org B
        self.veh_truck = Vehicle.objects.create(
            organization=self.org_a,
            registration_number='MH12TR1001',
            name='Tata LPT 1618',
            vehicle_type=Vehicle.VehicleType.TRUCK,
            body_type='Closed Container',
            capacity_tons=Decimal('10.00'),
            cargo_volume_cbm=Decimal('35.00'),
            suitable_goods_categories='general,fmcg,electronics',
            owner_name='Secret Fleet Owner',
            owner_phone='9999999999',
            owner_rate_per_trip=Decimal('5000.00'),
            supports_early_delivery=True,
            supports_express_delivery=True,
        )
        self.veh_tempo_maint = Vehicle.objects.create(
            organization=self.org_a,
            registration_number='MH12TP2002',
            name='Tempo Traveller',
            vehicle_type=Vehicle.VehicleType.TEMPO,
            capacity_tons=Decimal('2.00'),
            status=Vehicle.Status.AVAILABLE,
            supports_early_delivery=False,
        )
        MaintenanceRecord.objects.create(
            organization=self.org_a,
            vehicle=self.veh_tempo_maint,
            service_date=date.today(),
            garage_name='Test Garage',
            status=MaintenanceRecord.Status.IN_PROGRESS,
        )
        self.veh_org_b = Vehicle.objects.create(
            organization=self.org_b,
            registration_number='MH14BB9999',
            name='Org B Heavy Truck',
            vehicle_type=Vehicle.VehicleType.HEAVY_TRUCK,
            capacity_tons=Decimal('20.00'),
        )

    def test_quote_api_filtering_decimal_calculation_and_confidentiality(self):
        self.client.force_login(self.cust_user_a)
        resp = self.client.get(reverse('dashboard:customer_booking_quote_api'), {
            'pickup_date': date.today().isoformat(),
            'estimated_distance_km': '100',
            'goods_category': 'electronics',
            'weight': '5',
            'weight_unit': 'Tons',
            'is_fragile': '1',
            'loading_required': '1',
            'unloading_required': '1',
            'extra_stops_count': '1',
            'delivery_priority': 'early',
            'requested_vehicle': str(self.veh_truck.pk),
        })
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        # Only veh_truck should be eligible (veh_tempo_maint is in maintenance; veh_org_b is other org)
        veh_ids = [v['id'] for v in data['vehicles']]
        self.assertEqual(veh_ids, [self.veh_truck.pk])
        self.assertEqual(data['excluded_vehicles_count'], 1)
        # Confidential owner fields must NOT appear in JSON payload
        raw_text = resp.content.decode('utf-8')
        self.assertNotIn('Secret Fleet Owner', raw_text)
        self.assertNotIn('9999999999', raw_text)
        self.assertNotIn('MH12TR1001', raw_text)

        # Authoritative Decimal check:
        # base(2000) + 100*30(3000) = 5000 transport; loading=350; unloading=300;
        # early=600; fragile=400; extra_stop=500; toll=100*2=200
        # subtotal = 5000+350+300+600+400+500+200 = 7350.00; tax 10% = 735.00; total = 8085.00
        p = data['pricing']
        self.assertEqual(p['transport_charges'], '5000.00')
        self.assertEqual(p['priority_surcharge'], '600.00')
        self.assertEqual(p['subtotal'], '7350.00')
        self.assertEqual(p['tax_amount'], '735.00')
        self.assertEqual(p['estimated_total'], '8085.00')

    def test_price_tampering_rejected_and_rates_locked_on_booking(self):
        self.client.force_login(self.cust_user_a)
        resp = self.client.post(reverse('dashboard:customer_booking_create'), {
            'wizard_mode': '1',
            'action': 'submit',
            'pickup_address': 'Andheri Warehouse, Mumbai',
            'delivery_address': 'Hinjewadi Phase 2, Pune',
            'pickup_date': date.today().isoformat(),
            'estimated_distance_km': '100',
            'material_description': 'Server Racks',
            'goods_category': 'electronics',
            'weight': '5',
            'weight_unit': 'Tons',
            'quantity': '10',
            'is_fragile': '1',
            'loading_required': '1',
            'unloading_required': '1',
            'extra_stops_count': '1',
            'delivery_priority': 'early',
            'requested_vehicle': str(self.veh_truck.pk),
            'terms_accepted': '1',
            # Attempt price & status tampering
            'transport_charges': '1.00',
            'total_charges': '1.00',
            'tax_amount': '0.00',
            'status': 'delivered',
        })
        self.assertEqual(resp.status_code, 302)
        booking = Booking.objects.get(customer=self.cust_a, material_description='Server Racks')
        self.assertEqual(booking.status, Booking.Status.PENDING)
        self.assertEqual(booking.total_charges, Decimal('8085.00'))
        self.assertEqual(booking.priority_surcharge, Decimal('600.00'))
        self.assertTrue(booking.terms_accepted)

        # Updating pricing config later must NOT mutate historical booking snapshot/totals
        self.config_a.early_delivery_surcharge = Decimal('2500.00')
        self.config_a.save()
        booking.refresh_from_db()
        self.assertEqual(booking.total_charges, Decimal('8085.00'))
        self.assertEqual(booking.pricing_snapshot.get('priority_surcharge'), '600.00')

        # Cross-org vehicle selection rejected cleanly
        bad_resp = self.client.post(reverse('dashboard:customer_booking_create'), {
            'wizard_mode': '1',
            'action': 'submit',
            'pickup_address': 'A',
            'delivery_address': 'B',
            'material_description': 'Tamper Org Vehicle',
            'weight': '1',
            'weight_unit': 'Tons',
            'quantity': '1',
            'requested_vehicle': str(self.veh_org_b.pk),
            'terms_accepted': '1',
        })
        self.assertEqual(bad_resp.status_code, 200)
        self.assertFalse(Booking.objects.filter(material_description='Tamper Org Vehicle').exists())

    def test_early_priority_driver_feasibility_and_schedule_conflict_protection(self):
        # Remove available driver -> Early/Express priority must become unavailable
        self.driver_a.status = Driver.Status.ON_TRIP
        self.driver_a.save()
        self.client.force_login(self.cust_user_a)
        quote = self.client.get(reverse('dashboard:customer_booking_quote_api'), {
            'estimated_distance_km': '80',
            'requested_vehicle': str(self.veh_truck.pk),
        }).json()
        early_opt = next(p for p in quote['priorities'] if p['code'] == 'early')
        self.assertFalse(early_opt['available'])

        # Submitting with unavailable Early priority fails validation
        fail_post = self.client.post(reverse('dashboard:customer_booking_create'), {
            'wizard_mode': '1',
            'action': 'submit',
            'pickup_address': 'Mumbai',
            'delivery_address': 'Surat',
            'pickup_date': date.today().isoformat(),
            'estimated_distance_km': '80',
            'material_description': 'Blocked Early Shipment',
            'weight': '2',
            'weight_unit': 'Tons',
            'quantity': '1',
            'delivery_priority': 'early',
            'requested_vehicle': str(self.veh_truck.pk),
            'terms_accepted': '1',
        })
        self.assertEqual(fail_post.status_code, 200)
        self.assertFalse(Booking.objects.filter(material_description='Blocked Early Shipment').exists())

        # Standard booking reserves vehicle on pickup_date -> second overlapping customer sees conflict
        self.driver_a.status = Driver.Status.AVAILABLE
        self.driver_a.save()
        target_day = (date.today() + timedelta(days=2)).isoformat()
        ok_post = self.client.post(reverse('dashboard:customer_booking_create'), {
            'wizard_mode': '1',
            'action': 'submit',
            'pickup_address': 'Mumbai',
            'delivery_address': 'Nashik',
            'pickup_date': target_day,
            'expected_delivery_date': target_day,
            'estimated_distance_km': '120',
            'material_description': 'First Customer Load',
            'weight': '3',
            'weight_unit': 'Tons',
            'quantity': '1',
            'delivery_priority': 'standard',
            'requested_vehicle': str(self.veh_truck.pk),
            'terms_accepted': '1',
        })
        self.assertEqual(ok_post.status_code, 302)

        # Overlapping booking for same vehicle by Customer A2 must be rejected
        self.client.force_login(self.cust_user_a2)
        conflict_post = self.client.post(reverse('dashboard:customer_booking_create'), {
            'wizard_mode': '1',
            'action': 'submit',
            'pickup_address': 'Thane',
            'delivery_address': 'Pune',
            'pickup_date': target_day,
            'expected_delivery_date': target_day,
            'estimated_distance_km': '100',
            'material_description': 'Conflicting Load',
            'weight': '2',
            'weight_unit': 'Tons',
            'quantity': '1',
            'delivery_priority': 'standard',
            'requested_vehicle': str(self.veh_truck.pk),
            'terms_accepted': '1',
        })
        self.assertEqual(conflict_post.status_code, 200)
        self.assertFalse(Booking.objects.filter(material_description='Conflicting Load').exists())

    def test_draft_save_resume_submit_and_repeat_booking(self):
        self.client.force_login(self.cust_user_a)
        draft_resp = self.client.post(reverse('dashboard:customer_booking_create'), {
            'wizard_mode': '1',
            'action': 'save_draft',
            'current_step': '2',
            'pickup_address': 'Bhiwandi',
            'delivery_address': 'Ahmedabad',
            'estimated_distance_km': '500',
            'material_description': 'Cotton Bales',
            'weight': '6',
            'weight_unit': 'Tons',
            'quantity': '20',
            'requested_vehicle': str(self.veh_truck.pk),
        })
        self.assertEqual(draft_resp.status_code, 302)
        draft = BookingDraft.objects.get(customer=self.cust_a)
        self.assertEqual(draft.current_step, 2)
        # Draft does NOT create a real Booking
        self.assertFalse(Booking.objects.filter(material_description='Cotton Bales').exists())

        # Submit from draft -> deletes draft & creates real Booking
        sub_resp = self.client.post(f"{reverse('dashboard:customer_booking_create')}?draft={draft.pk}", {
            'wizard_mode': '1',
            'action': 'submit',
            'draft_id': str(draft.pk),
            'pickup_address': 'Bhiwandi',
            'delivery_address': 'Ahmedabad',
            'pickup_date': date.today().isoformat(),
            'estimated_distance_km': '500',
            'material_description': 'Cotton Bales',
            'weight': '6',
            'weight_unit': 'Tons',
            'quantity': '20',
            'delivery_priority': 'standard',
            'terms_accepted': '1',
        })
        self.assertEqual(sub_resp.status_code, 302)
        self.assertFalse(BookingDraft.objects.filter(pk=draft.pk).exists())
        bk = Booking.objects.get(customer=self.cust_a, material_description='Cotton Bales')

        # Repeat booking pre-fills wizard safely with source_booking
        repeat_resp = self.client.get(reverse('dashboard:customer_booking_repeat', args=[bk.pk]), follow=True)
        self.assertEqual(repeat_resp.status_code, 200)
        self.assertContains(repeat_resp, 'Cotton Bales')

    def test_modification_cancellation_documents_review_and_staff_pricing_rbac(self):
        booking = Booking.objects.create(
            organization=self.org_a,
            customer=self.cust_a,
            booking_date=date.today(),
            pickup_date=date.today() + timedelta(days=3),
            pickup_address='Mumbai Dock',
            delivery_address='Surat Depot',
            estimated_distance_km=Decimal('250.00'),
            material_description='Industrial Valves',
            weight=Decimal('4.00'),
            transport_charges=Decimal('9500.00'),
        )

        # 1. Pending direct edit by customer recalculates pricing safely
        self.client.force_login(self.cust_user_a)
        self.assertEqual(
            self.client.post(reverse('dashboard:customer_booking_modify', args=[booking.pk]), {
                'pickup_address': 'Nhava Sheva Port',
                'delivery_address': 'Surat Depot',
                'material_description': 'Industrial Valves',
                'delivery_priority': 'early',
                'loading_required': '1',
                'unloading_required': '1',
            }).status_code,
            302,
        )
        booking.refresh_from_db()
        self.assertEqual(booking.pickup_address, 'Nhava Sheva Port')
        self.assertEqual(booking.delivery_priority, Booking.DeliveryPriority.EARLY)
        self.assertEqual(booking.priority_surcharge, Decimal('600.00'))

        # 2. Confirm booking -> subsequent edit creates ChangeRequest; staff approves
        booking.status = Booking.Status.CONFIRMED
        booking.save()
        self.client.post(reverse('dashboard:customer_booking_modify', args=[booking.pk]), {
            'pickup_address': 'Nhava Sheva Terminal 2',
            'delivery_address': 'Surat Depot',
            'material_description': 'Industrial Valves',
            'delivery_priority': 'express',
            'reason': 'Gate shifted to Terminal 2 and urgent need',
        })
        cr = BookingChangeRequest.objects.get(booking=booking, request_type='modification')
        self.assertEqual(cr.status, BookingChangeRequest.Status.PENDING)
        booking.refresh_from_db()
        self.assertEqual(booking.pickup_address, 'Nhava Sheva Port')  # Not mutated before staff approval

        # Customer cannot approve own change request
        self.assertEqual(
            self.client.post(reverse('bookings:change_request_action', args=[cr.pk]), {'decision': 'approve'}).status_code,
            403,
        )

        # Transport Manager approves change request
        self.client.force_login(self.tm_a)
        self.assertEqual(
            self.client.post(reverse('bookings:change_request_action', args=[cr.pk]), {
                'decision': 'approve',
                'staff_remarks': 'Approved T2 gate shift',
            }).status_code,
            302,
        )
        cr.refresh_from_db()
        booking.refresh_from_db()
        self.assertEqual(cr.status, BookingChangeRequest.Status.APPROVED)
        self.assertEqual(booking.pickup_address, 'Nhava Sheva Terminal 2')
        self.assertEqual(booking.delivery_priority, Booking.DeliveryPriority.EXPRESS)

        # 3. Confirmed booking cancellation submits Cancellation Request; Delivered blocks cancel
        self.client.force_login(self.cust_user_a)
        self.client.post(reverse('dashboard:customer_booking_cancel', args=[booking.pk]), {
            'cancellation_reason': 'Client deferred shipment',
        })
        cancel_req = BookingChangeRequest.objects.get(booking=booking, request_type='cancellation')
        self.assertEqual(cancel_req.estimated_fee_impact, Decimal('750.00'))

        # 4. Supporting document upload + secure media isolation
        pdf_file = SimpleUploadedFile('packing.pdf', b'%PDF-1.4\n1 0 obj<<>>endobj\n', content_type='application/pdf')
        self.assertEqual(
            self.client.post(reverse('dashboard:customer_booking_upload_document', args=[booking.pk]), {
                'title': 'Packing List #1',
                'doc_type': BookingDocument.DocType.PACKING_LIST,
                'file': pdf_file,
            }).status_code,
            302,
        )
        doc = BookingDocument.objects.get(booking=booking)
        media_url = reverse('secure_media', args=['booking_doc', doc.pk, 'file'])
        self.assertEqual(self.client.get(media_url).status_code, 200)

        # Other customer or Org B admin cannot access booking doc
        self.client.force_login(self.cust_user_a2)
        self.assertEqual(self.client.get(media_url).status_code, 404)
        self.client.force_login(self.admin_b)
        self.assertEqual(self.client.get(media_url).status_code, 404)

        # 5. Delivery review blocked before DELIVERED, allowed once DELIVERED, single review w/ explicit update
        self.client.force_login(self.cust_user_a)
        review_url = reverse('dashboard:customer_booking_delivery_review', args=[booking.pk])
        self.client.post(review_url, {
            'rating': '5', 'vehicle_condition_rating': '5', 'driver_behavior_rating': '5', 'delivery_timing_rating': '5',
            'message': 'Too early',
        })
        self.assertFalse(CustomerFeedback.objects.filter(booking=booking, is_delivery_review=True).exists())

        booking.status = Booking.Status.DELIVERED
        booking.save()
        self.client.post(review_url, {
            'rating': '5', 'vehicle_condition_rating': '4', 'driver_behavior_rating': '5', 'delivery_timing_rating': '5',
            'message': 'Smooth delivery',
        })
        self.assertEqual(CustomerFeedback.objects.filter(booking=booking, is_delivery_review=True).count(), 1)
        # Duplicate without allow_update ignored
        self.client.post(review_url, {
            'rating': '1', 'vehicle_condition_rating': '1', 'driver_behavior_rating': '1', 'delivery_timing_rating': '1',
            'message': 'Duplicate attempt',
        })
        fb = CustomerFeedback.objects.get(booking=booking, is_delivery_review=True)
        self.assertEqual(fb.rating, 5)
        # Explicit update succeeds
        self.client.post(review_url, {
            'allow_update': '1',
            'rating': '4', 'vehicle_condition_rating': '4', 'driver_behavior_rating': '5', 'delivery_timing_rating': '4',
            'message': 'Updated review',
        })
        fb.refresh_from_db()
        self.assertEqual(fb.rating, 4)

        # 6. Admin Pricing Config RBAC: Customer 403, Admin/TM 200
        self.assertEqual(self.client.get(reverse('bookings:pricing_config')).status_code, 403)
        self.client.force_login(self.admin_a)
        self.assertEqual(self.client.get(reverse('bookings:pricing_config')).status_code, 200)
