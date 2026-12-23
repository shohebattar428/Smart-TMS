from datetime import date, datetime, timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from bookings.models import (
    Booking,
    BookingChangeRequest,
    BookingDraft,
    CustomerFavoriteRoute,
)
from customers.models import Customer
from drivers.models import Driver
from finance.models import Invoice, Payment
from notifications.models import Notification
from organizations.models import Branch, Organization
from trips.models import Trip
from vehicles.models import Vehicle


class CustomerDashboard2Tests(TestCase):
    def setUp(self):
        self.org_a = Organization.objects.create(
            name='Apex Logistics', code='APXD', phone='9999000201', address='Mumbai', default_gst_rate=Decimal('5.00')
        )
        self.org_b = Organization.objects.create(
            name='Zenith Freight', code='ZEND', phone='9999000202', address='Pune', default_gst_rate=Decimal('5.00')
        )
        self.branch_a = Branch.objects.create(organization=self.org_a, name='Mumbai West', code='MBW', address='Mumbai')

        self.admin_a = User.objects.create_user(
            username='dash_admin_a', password='Password@123', role=User.Role.ADMIN, organization=self.org_a
        )
        self.cust_user_a = User.objects.create_user(
            username='dash_cust_a',
            password='Password@123',
            role=User.Role.CUSTOMER,
            organization=self.org_a,
            email='dusha@example.com',
            email_verified=True,
        )
        self.cust_user_a2 = User.objects.create_user(
            username='dash_cust_a2', password='Password@123', role=User.Role.CUSTOMER, organization=self.org_a
        )
        self.cust_user_b = User.objects.create_user(
            username='dash_cust_b', password='Password@123', role=User.Role.CUSTOMER, organization=self.org_b
        )
        self.cust_user_empty = User.objects.create_user(
            username='dash_cust_empty', password='Password@123', role=User.Role.CUSTOMER, organization=self.org_a
        )

        self.cust_a = Customer.objects.create(
            organization=self.org_a,
            branch=self.branch_a,
            user=self.cust_user_a,
            name='Apex Client Alpha',
            mobile='9810000001',
            email='dusha@example.com',
            address='Andheri Mumbai',
        )
        self.cust_a2 = Customer.objects.create(
            organization=self.org_a, user=self.cust_user_a2, name='Apex Client Beta', mobile='9810000002', address='Thane'
        )
        self.cust_b = Customer.objects.create(
            organization=self.org_b, user=self.cust_user_b, name='Zenith Client', mobile='9810000003', address='Pune'
        )
        self.cust_empty = Customer.objects.create(
            organization=self.org_a, user=self.cust_user_empty, name='Brand New Client', mobile='9810000004', address='Vashi'
        )

        self.veh_a = Vehicle.objects.create(
            organization=self.org_a,
            registration_number='MH01DS1001',
            name='Tata Prima Dash',
            vehicle_type=Vehicle.VehicleType.HEAVY_TRUCK,
            capacity_tons=Decimal('15.00'),
        )
        self.drv_a = Driver.objects.create(
            organization=self.org_a,
            full_name='Private Driver Name',
            phone='7777888899',
            licence_number='DL-PRIVATE-999',
            status=Driver.Status.ON_TRIP,
        )

        today = timezone.localdate()
        # Customer A: 1 pending, 1 active in-transit, 1 delivered, 1 cancelled + 1 draft
        self.bk_pending = Booking.objects.create(
            organization=self.org_a,
            customer=self.cust_a,
            booking_date=today,
            pickup_date=today + timedelta(days=2),
            expected_delivery_date=today + timedelta(days=4),
            pickup_address='Mumbai Port A',
            delivery_address='Surat Hub A',
            material_description='Pending Pharma',
            transport_charges=Decimal('4000.00'),
            status=Booking.Status.PENDING,
        )
        self.bk_active = Booking.objects.create(
            organization=self.org_a,
            customer=self.cust_a,
            booking_date=today,
            pickup_date=today,
            expected_delivery_date=today + timedelta(days=3),
            pickup_address='Bhiwandi Warehouse',
            delivery_address='Pune Chakan',
            material_description='Active Machinery',
            transport_charges=Decimal('6000.00'),
            assigned_vehicle=self.veh_a,
            assigned_driver=self.drv_a,
            status=Booking.Status.IN_TRANSIT,
        )
        self.bk_delivered = Booking.objects.create(
            organization=self.org_a,
            customer=self.cust_a,
            booking_date=today - timedelta(days=5),
            pickup_date=today - timedelta(days=5),
            expected_delivery_date=today - timedelta(days=2),
            pickup_address='Thane Depot',
            delivery_address='Nashik Plant',
            material_description='Delivered Steel',
            transport_charges=Decimal('8000.00'),
            assigned_vehicle=self.veh_a,
            assigned_driver=self.drv_a,
            status=Booking.Status.DELIVERED,
        )
        self.bk_cancelled = Booking.objects.create(
            organization=self.org_a,
            customer=self.cust_a,
            booking_date=today,
            pickup_address='Mumbai',
            delivery_address='Vapi',
            material_description='Cancelled Load',
            transport_charges=Decimal('3000.00'),
            status=Booking.Status.CANCELLED,
        )
        BookingDraft.objects.create(
            organization=self.org_a,
            customer=self.cust_a,
            current_step=2,
            form_data={'material_description': 'Unsubmitted Draft Item'},
            estimated_total=Decimal('99999.00'),
            created_by=self.cust_user_a,
        )

        # Trips for delivery performance (real timestamps: 10 hrs on-time)
        start_dt = timezone.now() - timedelta(days=3, hours=10)
        end_dt = timezone.now() - timedelta(days=3)
        Trip.objects.create(
            organization=self.org_a,
            booking=self.bk_delivered,
            vehicle=self.veh_a,
            driver=self.drv_a,
            starting_location='Thane Depot',
            destination='Nashik Plant',
            start_time=start_dt,
            actual_arrival=end_dt,
            status=Trip.Status.COMPLETED,
        )
        Trip.objects.create(
            organization=self.org_a,
            booking=self.bk_active,
            vehicle=self.veh_a,
            driver=self.drv_a,
            starting_location='Bhiwandi Warehouse',
            destination='Pune Chakan',
            start_time=timezone.now() - timedelta(hours=2),
            status=Trip.Status.IN_TRANSIT,
        )

        # Invoice & Payment (one active invoice, one cancelled invoice ignored, one pending verification payment)
        self.inv_a = Invoice.objects.create(
            organization=self.org_a,
            customer=self.cust_a,
            booking=self.bk_delivered,
            invoice_date=today,
            due_date=today + timedelta(days=7),
            is_gst=False,
            transport_charges=Decimal('8000.00'),
        )
        Invoice.objects.create(
            organization=self.org_a,
            customer=self.cust_a,
            booking=self.bk_cancelled,
            invoice_date=today,
            is_gst=False,
            transport_charges=Decimal('50000.00'),
            status=Invoice.Status.CANCELLED,
        )
        Payment.objects.create(
            organization=self.org_a,
            party_type=Payment.PartyType.CUSTOMER,
            payment_category=Payment.Category.INVOICE_PAYMENT,
            customer=self.cust_a,
            booking=self.bk_delivered,
            invoice=self.inv_a,
            amount=Decimal('2500.00'),
            payment_date=today,
            status=Payment.Status.COMPLETED,
        )
        # Pending payment must NOT reduce outstanding or inflate paid KPI
        Payment.objects.create(
            organization=self.org_a,
            party_type=Payment.PartyType.CUSTOMER,
            payment_category=Payment.Category.INVOICE_PAYMENT,
            customer=self.cust_a,
            booking=self.bk_delivered,
            invoice=self.inv_a,
            amount=Decimal('5500.00'),
            payment_date=today,
            status=Payment.Status.PENDING,
        )
        self.inv_a.sync_payments()
        self.inv_a.save()

        # Pending change request & Notification
        BookingChangeRequest.objects.create(
            organization=self.org_a,
            booking=self.bk_active,
            customer=self.cust_a,
            request_type=BookingChangeRequest.RequestType.MODIFICATION,
            reason='Update dock contact',
        )
        self.notif_a = Notification.objects.create(
            organization=self.org_a,
            recipient=self.cust_user_a,
            category=Notification.Category.BOOKING,
            title='Shipment Update Test',
            message='Your truck has departed warehouse.',
            link=f'/customer-portal/bookings/{self.bk_active.pk}/',
        )

        # Other Customer / Other Org data (must NEVER leak to cust_user_a)
        self.bk_other_same_org = Booking.objects.create(
            organization=self.org_a,
            customer=self.cust_a2,
            booking_date=today,
            pickup_date=today + timedelta(days=1),
            pickup_address='Secret Same-Org Origin',
            delivery_address='Secret Same-Org Dest',
            material_description='Secret Client Beta Cargo',
            transport_charges=Decimal('7777.00'),
        )
        self.bk_other_org = Booking.objects.create(
            organization=self.org_b,
            customer=self.cust_b,
            booking_date=today,
            pickup_address='Secret Org B Origin',
            delivery_address='Secret Org B Dest',
            material_description='Secret Zenith Cargo',
            transport_charges=Decimal('8888.00'),
        )
        self.route_other = CustomerFavoriteRoute.objects.create(
            organization=self.org_a,
            customer=self.cust_a2,
            label='Secret Beta Lane',
            pickup_address='Secret Origin',
            delivery_address='Secret Dest',
        )
        Notification.objects.create(
            organization=self.org_a,
            recipient=self.cust_user_a2,
            category=Notification.Category.BOOKING,
            title='Secret Beta Notification',
            message='Should not appear on Alpha dashboard.',
        )

    def test_dashboard_kpis_analytics_financial_separation_and_isolation(self):
        self.client.force_login(self.cust_user_a)
        resp = self.client.get(reverse('dashboard:customer_portal'))
        self.assertEqual(resp.status_code, 200)
        ctx = resp.context

        # Exact KPI accuracy (drafts & cancelled excluded properly)
        self.assertEqual(ctx['total_bookings'], 4)
        self.assertEqual(ctx['active_bookings'], 1)
        self.assertEqual(ctx['completed_bookings'], 1)
        self.assertEqual(ctx['pending_bookings_count'], 1)
        self.assertEqual(ctx['cancelled_bookings'], 1)
        self.assertEqual(ctx['saved_drafts_count'], 1)
        self.assertEqual(ctx['pending_change_requests_count'], 1)
        self.assertEqual(ctx['upcoming_deliveries_count'], 2)  # bk_pending + bk_active

        # Strict financial separation (estimates vs invoiced vs verified completed payments)
        self.assertEqual(ctx['total_billed'], Decimal('8000.00'))
        self.assertEqual(ctx['total_paid'], Decimal('2500.00'))
        self.assertEqual(ctx['outstanding'], Decimal('5500.00'))
        self.assertEqual(ctx['estimated_bookings_total'], Decimal('18000.00'))  # 4000+6000+8000 (excl cancelled 3000 & draft 99999)

        # Delivery performance from real timestamps only
        perf = ctx['delivery_perf']
        self.assertTrue(perf['has_timestamps'])
        self.assertEqual(perf['on_time_pct'], 100.0)
        self.assertEqual(perf['avg_delivery_hours'], 10.0)

        # Isolation & Zero Driver Personal Info Leak
        self.assertNotContains(resp, 'Secret Client Beta Cargo')
        self.assertNotContains(resp, 'Secret Zenith Cargo')
        self.assertNotContains(resp, 'Secret Beta Notification')
        self.assertNotContains(resp, '7777888899')
        self.assertNotContains(resp, 'DL-PRIVATE-999')
        self.assertNotContains(resp, 'Private Driver Name')
        self.assertContains(resp, 'MH01DS1001')

    def test_filters_calendar_notifications_and_favorite_routes_crud(self):
        self.client.force_login(self.cust_user_a)

        # Booking preview filters & malformed date tolerance
        r_filter = self.client.get(reverse('dashboard:customer_portal'), {
            'q': 'Active Machinery',
            'status': 'in_transit',
            'date_from': 'bad-date',
            'cal_view': 'calendar',
            'cal_from': (date.today() + timedelta(days=10)).isoformat(),
            'cal_to': date.today().isoformat(),
        })
        self.assertEqual(r_filter.status_code, 200)
        self.assertEqual(len(r_filter.context['preview_rows']), 1)
        self.assertEqual(r_filter.context['preview_rows'][0]['booking'].pk, self.bk_active.pk)
        self.assertEqual(r_filter.context['cal_view_mode'], 'calendar')

        # Notification AJAX mark read + mark all read
        r_read = self.client.post(
            reverse('notifications:mark_read', args=[self.notif_a.pk]),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r_read.status_code, 200)
        self.assertEqual(r_read.json()['unread_count'], 0)
        self.notif_a.refresh_from_db()
        self.assertTrue(self.notif_a.is_read)

        # Save Favorite Route + Book pre-fill + Cross-customer delete prevention
        r_save = self.client.post(reverse('dashboard:customer_favorite_route_create'), {
            'label': 'Mumbai-Pune Express Lane',
            'pickup_address': 'JNPT Port, Mumbai',
            'delivery_address': 'Chakan MIDC, Pune',
            'estimated_distance_km': '160',
            'preferred_goods_category': Booking.GoodsCategory.INDUSTRIAL,
            'preferred_priority': Booking.DeliveryPriority.EARLY,
            'default_loading_required': 'on',
            'default_unloading_required': 'on',
        })
        self.assertEqual(r_save.status_code, 302)
        rt = CustomerFavoriteRoute.objects.get(customer=self.cust_a, label='Mumbai-Pune Express Lane')
        wizard_prefill = self.client.get(f"{reverse('dashboard:customer_booking_create')}?route={rt.pk}")
        self.assertEqual(wizard_prefill.status_code, 200)
        self.assertContains(wizard_prefill, 'JNPT Port, Mumbai')

        # Cannot delete another customer's route
        self.assertEqual(
            self.client.post(reverse('dashboard:customer_favorite_route_delete', args=[self.route_other.pk])).status_code,
            404,
        )
        # Can delete own route
        self.assertEqual(
            self.client.post(reverse('dashboard:customer_favorite_route_delete', args=[rt.pk])).status_code,
            302,
        )
        self.assertFalse(CustomerFavoriteRoute.objects.filter(pk=rt.pk).exists())

    def test_empty_state_profile_security_and_role_restriction(self):
        # Brand-new customer sees onboarding & zero invented delivery performance
        self.client.force_login(self.cust_user_empty)
        resp = self.client.get(reverse('dashboard:customer_portal'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['total_bookings'], 0)
        self.assertFalse(resp.context['delivery_perf']['has_timestamps'])
        self.assertContains(resp, 'Getting Started with Smart-TMS')
        self.assertContains(resp, 'N/A')

        # Customer profile update succeeds without privilege escalation
        prof_resp = self.client.post(reverse('accounts:profile'), {
            'first_name': 'Updated',
            'last_name': 'Customer',
            'email': '',
            'phone': '9000011111',
            'role': User.Role.SUPER_ADMIN,
        })
        self.assertEqual(prof_resp.status_code, 302)
        self.cust_user_empty.refresh_from_db()
        self.assertEqual(self.cust_user_empty.role, User.Role.CUSTOMER)
        self.assertEqual(self.cust_user_empty.first_name, 'Updated')

        # Non-customer staff user is blocked from customer portal view
        self.client.force_login(self.admin_a)
        self.assertEqual(self.client.get(reverse('dashboard:customer_portal')).status_code, 403)
