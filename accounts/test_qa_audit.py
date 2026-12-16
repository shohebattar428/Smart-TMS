import json
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook
import io

from accounts.models import ActivityLog, User
from accounts.utils import log_activity
from bookings.models import Booking, CustomerFeedback
from customers.models import Customer
from drivers.models import Driver
from expenses.models import Expense
from finance.models import Invoice, Payment, RazorpayTransaction
from finance.models import record_customer_payment_atomic
from finance.razorpay_service import process_razorpay_webhook_event, verify_and_capture_checkout_payment
from fuel.models import FuelEntry
from maintenance.models import MaintenanceRecord
from notifications.models import Notification, NotificationDeliveryLog
from notifications.services import generate_system_reminders
from organizations.models import Organization
from reports.exports import export_report_excel
from trips.models import Trip
from trips.services import cancel_trip_atomic, start_trip_atomic
from vehicles.models import Vehicle
from website.models import WebsiteSettings
from website.services import ensure_website_defaults


class QAWorkspaceRoleMatrixAndWorkflowTests(TestCase):
    QA_PASS = 'QAStrongTest!99'

    def setUp(self):
        # Non-QA existing organization & users that MUST remain completely untouched
        self.real_org = Organization.objects.create(
            name='Real Existing Carrier',
            code='REAL01',
            phone='9800098000',
            address='Mumbai Real HQ',
        )
        self.superadmin = User.objects.create_user(
            username='real_superadmin',
            email='sa@real.example',
            password='RealStrongPassword!1',
            role=User.Role.SUPER_ADMIN,
        )
        self.real_cust_user = User.objects.create_user(
            username='real_customer',
            email='cust@real.example',
            password='RealStrongPassword!2',
            role=User.Role.CUSTOMER,
            organization=self.real_org,
        )
        self.real_customer = Customer.objects.create(
            organization=self.real_org,
            user=self.real_cust_user,
            name='Real Client Ltd',
            mobile='9811111111',
            address='Mumbai',
        )
        self.real_booking = Booking.objects.create(
            organization=self.real_org,
            customer=self.real_customer,
            pickup_address='Mumbai',
            delivery_address='Delhi',
            material_description='Real Private Cargo',
            transport_charges=Decimal('45000.00'),
        )
        self.real_vehicle = Vehicle.objects.create(
            organization=self.real_org,
            registration_number='MH01REAL9999',
            name='Real Protected Truck',
        )

    def _seed_qa(self):
        call_command('seed_qa_data', password=self.QA_PASS, verbosity=0)
        self.qa_org = Organization.objects.get(code='QA-TMS-ORG')
        self.steve = User.objects.get(username='steve')
        self.qa_admin = User.objects.get(username='qa_admin')
        self.qa_tm = User.objects.get(username='qa_transport_manager')
        self.qa_acc = User.objects.get(username='qa_accountant')
        self.qa_driver = User.objects.get(username='qa_driver')
        self.qa_customer = User.objects.get(username='qa_customer')

    def test_qa_seeder_idempotency_and_non_qa_protection(self):
        with self.assertRaises(CommandError):
            call_command('seed_qa_data', password='short')

        self._seed_qa()
        counts_before = (
            Organization.objects.count(),
            User.objects.count(),
            Vehicle.objects.filter(organization=self.qa_org).count(),
            Driver.objects.filter(organization=self.qa_org).count(),
            Customer.objects.filter(organization=self.qa_org).count(),
            Booking.objects.filter(organization=self.qa_org).count(),
            Trip.objects.filter(organization=self.qa_org).count(),
            Invoice.objects.filter(organization=self.qa_org).count(),
            Payment.objects.filter(organization=self.qa_org).count(),
            Notification.objects.filter(organization=self.qa_org).count(),
        )
        # Re-run must create ZERO duplicates and must NOT touch real_org records
        self._seed_qa()
        counts_after = (
            Organization.objects.count(),
            User.objects.count(),
            Vehicle.objects.filter(organization=self.qa_org).count(),
            Driver.objects.filter(organization=self.qa_org).count(),
            Customer.objects.filter(organization=self.qa_org).count(),
            Booking.objects.filter(organization=self.qa_org).count(),
            Trip.objects.filter(organization=self.qa_org).count(),
            Invoice.objects.filter(organization=self.qa_org).count(),
            Payment.objects.filter(organization=self.qa_org).count(),
            Notification.objects.filter(organization=self.qa_org).count(),
        )
        self.assertEqual(counts_before, counts_after)
        self.assertEqual(User.objects.filter(is_superuser=True).count(), 1)
        self.real_cust_user.refresh_from_db()
        self.assertTrue(self.real_cust_user.check_password('RealStrongPassword!2'))
        self.assertEqual(self.real_cust_user.organization_id, self.real_org.pk)

        # Must refuse overwriting a user belonging to a non-QA organization
        User.objects.filter(username='qa_admin').update(organization=self.real_org)
        with self.assertRaises(CommandError):
            call_command('seed_qa_data', password=self.QA_PASS, verbosity=0)

    def test_all_6_roles_login_dashboards_permissions_and_isolation(self):
        self._seed_qa()
        for uname in ('steve', 'qa_admin', 'qa_transport_manager', 'qa_accountant', 'qa_driver', 'qa_customer'):
            self.client.logout()
            ok = self.client.login(username=uname, password=self.QA_PASS)
            self.assertTrue(ok, f'Login failed for {uname}')
            dash = self.client.get(reverse('dashboard:home'), follow=True)
            self.assertEqual(dash.status_code, 200, f'Dashboard failed for {uname}')

        # 1. Customer (steve & qa_customer): own portal OK, cross-customer 404, staff views 403
        steve_booking = Booking.objects.filter(customer__user=self.steve).first()
        qa_cust_booking = Booking.objects.filter(customer__user=self.qa_customer).first()
        self.client.force_login(self.steve)
        self.assertEqual(self.client.get(reverse('dashboard:customer_portal')).status_code, 200)
        self.assertEqual(self.client.get(reverse('dashboard:customer_booking_detail', args=[steve_booking.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('dashboard:customer_booking_detail', args=[qa_cust_booking.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('dashboard:customer_booking_detail', args=[self.real_booking.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('bookings:list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('finance:invoice_list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('accounts:user_list')).status_code, 403)

        # Regression fix: customer feedback with a linked booking must NOT raise TypeError on sliced queryset!
        fb_resp = self.client.post(
            reverse('dashboard:customer_feedbacks'),
            {
                'feedback_type': CustomerFeedback.FeedbackType.FEEDBACK,
                'booking': steve_booking.pk,
                'subject': 'Booking Feedback Fixed',
                'message': 'Great tracking updates.',
                'rating': '5',
            },
        )
        self.assertEqual(fb_resp.status_code, 302)
        self.assertTrue(CustomerFeedback.objects.filter(customer__user=self.steve, subject='Booking Feedback Fixed').exists())

        # 2. Driver (qa_driver): own trip OK, staff URLs 403, cannot log fuel on closed trip
        qa_active_trip = Trip.objects.get(organization=self.qa_org, status=Trip.Status.IN_TRANSIT)
        qa_done_trip = Trip.objects.get(organization=self.qa_org, status=Trip.Status.COMPLETED)
        self.client.force_login(self.qa_driver)
        self.assertEqual(self.client.get(reverse('dashboard:driver_portal')).status_code, 200)
        self.assertEqual(self.client.get(reverse('dashboard:driver_trip_detail', args=[qa_active_trip.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('dashboard:driver_trip_detail', args=[qa_done_trip.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('vehicles:create')).status_code, 403)
        self.assertEqual(self.client.get(reverse('finance:payment_create')).status_code, 403)

        # 3. Transport Manager: fleet/bookings/trips/reports allowed; user management, orgs, invoice create blocked; top_vehicle_profit blocked in AI
        self.client.force_login(self.qa_tm)
        for url_name in ('vehicles:list', 'drivers:list', 'bookings:list', 'trips:list', 'maintenance:list', 'reports:index'):
            self.assertEqual(self.client.get(reverse(url_name)).status_code, 200)
        for forbidden_name in ('accounts:user_list', 'organizations:list', 'finance:invoice_create', 'finance:payment_create'):
            self.assertEqual(self.client.get(reverse(forbidden_name)).status_code, 403)
        # AI Assistant RBAC & intent fixes
        ai_profit = self.client.post(
            reverse('assistant:chat'),
            {'question': 'Which vehicle generated the highest profit?'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertIn('Accountant', ai_profit.json()['answer'])
        ai_due_inv = self.client.post(
            reverse('assistant:chat'),
            {'question': 'Which invoices are due?'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertIn('Accountant', ai_due_inv.json()['answer'])

        # 4. Accountant: finance/reports allowed; fleet create & user management blocked
        self.client.force_login(self.qa_acc)
        for url_name in ('finance:dashboard', 'finance:invoice_list', 'finance:payment_list', 'finance:cash_flow', 'reports:analytics'):
            self.assertEqual(self.client.get(reverse(url_name)).status_code, 200)
        for forbidden_name in ('vehicles:create', 'drivers:create', 'trips:create', 'accounts:user_list', 'organizations:list'):
            self.assertEqual(self.client.get(reverse(forbidden_name)).status_code, 403)

        # 5. QA Admin: isolated to QA org; cannot create orgs or see real_org or Super Admin, cannot self-deactivate
        self.client.force_login(self.qa_admin)
        self.assertEqual(self.client.get(reverse('accounts:user_list')).status_code, 200)
        org_list_resp = self.client.get(reverse('organizations:list'))
        self.assertEqual(org_list_resp.status_code, 200)
        self.assertContains(org_list_resp, self.qa_org.name)
        self.assertNotContains(org_list_resp, self.real_org.name)
        self.assertEqual(self.client.get(reverse('organizations:create')).status_code, 403)
        self.assertEqual(self.client.get(reverse('vehicles:detail', args=[self.real_vehicle.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('accounts:user_edit', args=[self.superadmin.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse('accounts:user_edit', args=[self.real_cust_user.pk])).status_code, 403)
        self.client.post(
            reverse('accounts:user_edit', args=[self.qa_admin.pk]),
            {'first_name': 'QA', 'last_name': 'Admin', 'email': self.qa_admin.email, 'phone': '9900022002', 'role': User.Role.ADMIN},
        )
        self.qa_admin.refresh_from_db()
        self.assertTrue(self.qa_admin.is_active)

    def test_admin_driver_user_creation_and_workflow_state_fixes(self):
        self._seed_qa()
        self.client.force_login(self.qa_admin)

        # Creating a Driver user via User Management now auto-links a Driver profile cleanly!
        resp = self.client.post(
            reverse('accounts:user_create'),
            {
                'username': 'qa_new_driver_u',
                'email': 'newdrv@qa.example',
                'first_name': 'New',
                'last_name': 'Driver',
                'phone': '9888811111',
                'role': User.Role.DRIVER,
                'password': self.QA_PASS,
                'is_active': 'on',
            },
        )
        self.assertEqual(resp.status_code, 302)
        drv_user = User.objects.get(username='qa_new_driver_u')
        self.assertTrue(Driver.objects.filter(user=drv_user, organization=self.qa_org).exists())
        self.client.force_login(drv_user)
        self.assertEqual(self.client.get(reverse('dashboard:driver_portal')).status_code, 200)
        self.assertNotContains(
            self.client.get(reverse('dashboard:driver_portal')),
            'not yet linked to a Driver profile',
        )

        # Trip SCHEDULED -> IN_TRANSIT via update_status uses start_trip_atomic (sets start_time & booking IN_TRANSIT)
        self.client.force_login(self.qa_tm)
        veh = Vehicle.objects.create(organization=self.qa_org, registration_number='QA12STATE01', name='State Truck')
        drv = Driver.objects.get(user=drv_user)
        cust = Customer.objects.get(user=self.steve)
        bk = Booking.objects.create(
            organization=self.qa_org,
            customer=cust,
            pickup_address='Pune',
            delivery_address='Surat',
            material_description='Auto Parts',
            transport_charges=Decimal('15000.00'),
            assigned_vehicle=veh,
            assigned_driver=drv,
            status=Booking.Status.VEHICLE_ASSIGNED,
        )
        trip = Trip.objects.create(
            organization=self.qa_org,
            booking=bk,
            vehicle=veh,
            driver=drv,
            starting_location='Pune',
            destination='Surat',
            starting_km=5000,
        )
        self.client.post(reverse('trips:update_status', args=[trip.pk]), {'status': Trip.Status.IN_TRANSIT})
        trip.refresh_from_db()
        bk.refresh_from_db()
        veh.refresh_from_db()
        self.assertIsNotNone(trip.start_time)
        self.assertEqual(bk.status, Booking.Status.IN_TRANSIT)
        self.assertEqual(veh.status, Vehicle.Status.ON_TRIP)

        # Active IN_PROGRESS maintenance keeps vehicle in MAINTENANCE after trip completes
        MaintenanceRecord.objects.create(
            organization=self.qa_org,
            vehicle=veh,
            garage_name='QA Garage',
            service_cost=Decimal('1000.00'),
            status=MaintenanceRecord.Status.IN_PROGRESS,
        )
        comp_resp = self.client.post(
            reverse('trips:complete', args=[trip.pk]),
            {'ending_km': '5240'},
            follow=True,
        )
        self.assertContains(comp_resp, 'Distance: 240 km')
        veh.refresh_from_db()
        self.assertEqual(veh.status, Vehicle.Status.MAINTENANCE)

        # cancel_trip_atomic reverts booking out of IN_TRANSIT
        veh2 = Vehicle.objects.create(organization=self.qa_org, registration_number='QA12CANC02', name='Cancel Truck')
        drv2 = Driver.objects.create(organization=self.qa_org, full_name='QA Cancel Drv', phone='9000012345', licence_number='QA-CANC-02')
        bk2 = Booking.objects.create(
            organization=self.qa_org, customer=cust, pickup_address='Pune', delivery_address='Goa',
            material_description='Tiles', assigned_vehicle=veh2, assigned_driver=drv2, status=Booking.Status.VEHICLE_ASSIGNED,
        )
        trip2 = Trip.objects.create(
            organization=self.qa_org, booking=bk2, vehicle=veh2, driver=drv2,
            starting_location='Pune', destination='Goa', starting_km=100,
        )
        start_trip_atomic(trip2)
        cancel_trip_atomic(trip2)
        bk2.refresh_from_db()
        self.assertEqual(bk2.status, Booking.Status.VEHICLE_ASSIGNED)

    def test_security_finance_reports_notifications_and_gps_fixes(self):
        self._seed_qa()

        # 1. Maintenance rule cross-org IDOR blocked for non-super-admin
        unassigned_tm = User.objects.create_user(
            username='qa_unassigned_tm', password=self.QA_PASS, role=User.Role.TRANSPORT_MANAGER,
        )
        self.client.force_login(unassigned_tm)
        self.client.post(
            reverse('maintenance:save_rules'),
            {'organization_id': self.real_org.pk},
        )
        # No MaintenanceRuleConfig should have been auto-created for real_org by unassigned_tm
        self.assertEqual(self.real_org.maintenance_rules.count(), 0)

        # Unassigned admin cannot see other orgs' delivery logs in monitor
        unassigned_admin = User.objects.create_user(
            username='qa_unassigned_admin', password=self.QA_PASS, role=User.Role.ADMIN,
        )
        NotificationDeliveryLog.objects.create(
            recipient_address='orphan@example.com',
            channel=Notification.Channel.EMAIL,
            status=NotificationDeliveryLog.DeliveryStatus.SENT,
            subject='Orphan Global Log',
        )
        self.client.force_login(unassigned_admin)
        mon = self.client.get(reverse('notifications:admin_monitor'))
        self.assertEqual(mon.status_code, 200)
        self.assertEqual(mon.context['summary']['total'], 0)

        # 2. payment_verify syncs BOTH Invoice and Booking; over-refund is blocked
        self.client.force_login(self.qa_acc)
        pending_pay = Payment.objects.get(organization=self.qa_org, status=Payment.Status.PENDING)
        inv_unpaid = pending_pay.invoice
        bk_unpaid = pending_pay.booking
        self.client.post(reverse('finance:payment_verify', args=[pending_pay.pk]), {'decision': 'approve'})
        inv_unpaid.refresh_from_db()
        bk_unpaid.refresh_from_db()
        self.assertEqual(inv_unpaid.paid_amount, Decimal('3500.00'))
        self.assertEqual(bk_unpaid.advance_amount, Decimal('3500.00'))
        with self.assertRaises(ValueError):
            record_customer_payment_atomic(
                invoice=inv_unpaid,
                customer=inv_unpaid.customer,
                organization=self.qa_org,
                amount=Decimal('9000.00'),
                payment_date=date.today(),
                payment_method=Payment.PaymentMethod.BANK_TRANSFER,
                payment_category=Payment.Category.REFUND,
            )

        # 3. Razorpay uncaptured payment rejected + refund webhook updates Payment/Invoice
        rzp_tx = RazorpayTransaction.objects.create(
            organization=self.qa_org,
            invoice=inv_unpaid,
            booking=bk_unpaid,
            customer=inv_unpaid.customer,
            razorpay_order_id='order_uncaptured_qa',
            amount_paise=100000,
            amount=Decimal('1000.00'),
        )
        from unittest.mock import MagicMock
        import razorpay
        mock_c = MagicMock()
        mock_c.auth = ('rzp_test_id', 'rzp_test_sec')
        mock_c.utility = razorpay.Utility(mock_c)
        mock_c.payment.fetch.return_value = {
            'id': 'pay_auth_qa',
            'order_id': 'order_uncaptured_qa',
            'amount': 100000,
            'status': 'authorized',
            'method': 'upi',
        }
        import hashlib, hmac
        sig = hmac.new(b'rzp_test_sec', b'order_uncaptured_qa|pay_auth_qa', hashlib.sha256).hexdigest()
        with override_settings(RAZORPAY_KEY_ID='rzp_test_id', RAZORPAY_KEY_SECRET='rzp_test_sec', RAZORPAY_WEBHOOK_SECRET='wh_sec_test'):
            with patch('finance.razorpay_service.get_razorpay_client', return_value=mock_c):
                with self.assertRaises(ValueError):
                    verify_and_capture_checkout_payment(
                        rzp_tx=rzp_tx,
                        razorpay_order_id='order_uncaptured_qa',
                        razorpay_payment_id='pay_auth_qa',
                        razorpay_signature=sig,
                    )

            # Refund webhook on a captured transaction marks Payment REFUNDED & restores Invoice/Booking balance
            captured_pay = Payment.objects.filter(invoice=inv_unpaid, status=Payment.Status.COMPLETED).first()
            rzp_tx.payment = captured_pay
            rzp_tx.razorpay_payment_id = 'pay_captured_qa'
            rzp_tx.gateway_status = RazorpayTransaction.GatewayStatus.CAPTURED
            rzp_tx.save()
            wh_body = json.dumps({
                'event': 'refund.processed',
                'payload': {
                    'payment': {'entity': {'id': 'pay_captured_qa', 'order_id': 'order_uncaptured_qa', 'amount': 350000}}
                },
            }).encode('utf-8')
            wh_sig = hmac.new(b'wh_sec_test', wh_body, hashlib.sha256).hexdigest()
            code, _ = process_razorpay_webhook_event(
                raw_body=wh_body,
                signature=wh_sig,
                event_id_header='evt_refund_qa_1',
            )
            self.assertEqual(code, 200)
            captured_pay.refresh_from_db()
            inv_unpaid.refresh_from_db()
            bk_unpaid.refresh_from_db()
            self.assertEqual(captured_pay.status, Payment.Status.REFUNDED)
            self.assertEqual(inv_unpaid.paid_amount, Decimal('0.00'))
            self.assertEqual(bk_unpaid.advance_amount, Decimal('0.00'))

        # 4. Reports: invalid BI filter params do NOT 500 + Excel formula injection sanitized
        self.client.force_login(self.qa_acc)
        bi_bad = self.client.get(reverse('reports:analytics'), {'vehicle': 'abc', 'driver': 'xyz'})
        self.assertEqual(bi_bad.status_code, 200)
        xlsx_bytes = export_report_excel('QA Report', ['Name'], [['=CMD("calc")'], ['+1+1'], ['Safe Name']])
        wb = load_workbook(io.BytesIO(xlsx_bytes))
        ws = wb.active
        self.assertEqual(ws['A4'].value, "'=CMD(\"calc\")")
        self.assertEqual(ws['A5'].value, "'+1+1")
        self.assertEqual(ws['A6'].value, 'Safe Name')

        # 5. Website XSS social link rejection + json_script on track page
        site, _ = ensure_website_defaults(force=True)
        self.client.force_login(self.qa_admin)
        bad_social = self.client.post(
            reverse('website:admin_settings'),
            {'company_name': site.company_name, 'facebook_url': 'javascript:alert(1)'},
        )
        self.assertEqual(bad_social.status_code, 302)
        site.refresh_from_db()
        self.assertNotEqual(site.facebook_url, 'javascript:alert(1)')

        # 6. GPS non-dict JSON returns 400 (no AttributeError) & generate_system_reminders runs cleanly
        self.client.force_login(self.qa_tm)
        bad_gps = self.client.post(
            reverse('trips:gps_ingest_api'),
            data=json.dumps([1, 2, 3]),
            content_type='application/json',
        )
        self.assertEqual(bad_gps.status_code, 400)
        generate_system_reminders(organization=self.qa_org)

        # 7. log_activity does not raise on oversized/malformed X-Forwarded-For
        class DummyReq:
            META = {'HTTP_X_FORWARDED_FOR': 'x' * 80}
            user = self.qa_admin
        log_activity(DummyReq(), ActivityLog.Action.UPDATE, 'qa', 'Oversized XFF test', organization=self.qa_org)

    def test_needs_review_items_fixes_and_design_guarantees(self):
        self._seed_qa()
        active_trip = Trip.objects.get(organization=self.qa_org, status=Trip.Status.IN_TRANSIT)
        active_veh = active_trip.vehicle
        active_drv = active_trip.driver

        # 1. Vehicle manual status change blocked while active trip is in progress; blank odometer does not reset to 0
        self.client.force_login(self.qa_tm)
        self.client.post(
            reverse('vehicles:edit', args=[active_veh.pk]),
            {
                'registration_number': active_veh.registration_number,
                'name': active_veh.name,
                'vehicle_type': active_veh.vehicle_type,
                'ownership_type': active_veh.ownership_type,
                'status': Vehicle.Status.AVAILABLE,
                'current_odometer': '',
            },
        )
        active_veh.refresh_from_db()
        self.assertEqual(active_veh.status, Vehicle.Status.ON_TRIP)
        self.assertGreater(active_veh.current_odometer, 0)

        # 2A. Driver edit cannot mark an active-trip driver Inactive; inactive driver without active trip deactivates login user
        self.client.post(
            reverse('drivers:edit', args=[active_drv.pk]),
            {
                'full_name': active_drv.full_name,
                'phone': active_drv.phone,
                'licence_number': active_drv.licence_number,
                'status': Driver.Status.INACTIVE,
                'base_salary': '28000.00',
            },
        )
        active_drv.refresh_from_db()
        self.assertEqual(active_drv.status, Driver.Status.ON_TRIP)

        idle_drv_u = User.objects.create_user(
            username='qa_idle_drv_u', password=self.QA_PASS, role=User.Role.DRIVER, organization=self.qa_org
        )
        idle_drv = Driver.objects.create(
            organization=self.qa_org,
            user=idle_drv_u,
            full_name='Idle QA Driver',
            phone='9000088888',
            licence_number='QA-DL-IDLE-01',
            licence_expiry=date.today() + timedelta(days=90),
            status=Driver.Status.AVAILABLE,
        )
        self.client.post(
            reverse('drivers:edit', args=[idle_drv.pk]),
            {
                'full_name': idle_drv.full_name,
                'phone': idle_drv.phone,
                'licence_number': idle_drv.licence_number,
                'licence_expiry': (date.today() + timedelta(days=90)).isoformat(),
                'status': Driver.Status.INACTIVE,
                'base_salary': '20000.00',
            },
        )
        idle_drv_u.refresh_from_db()
        self.assertFalse(idle_drv_u.is_active)
        self.assertFalse(self.client.login(username='qa_idle_drv_u', password=self.QA_PASS))

        # Re-activating driver restores portal user active state
        self.client.force_login(self.qa_tm)
        self.client.post(
            reverse('drivers:edit', args=[idle_drv.pk]),
            {
                'full_name': idle_drv.full_name,
                'phone': idle_drv.phone,
                'licence_number': idle_drv.licence_number,
                'licence_expiry': (date.today() + timedelta(days=90)).isoformat(),
                'status': Driver.Status.AVAILABLE,
                'base_salary': '20000.00',
            },
        )
        idle_drv_u.refresh_from_db()
        self.assertTrue(idle_drv_u.is_active)

        # 2B. Expired driving licence blocks booking assignment & trip dispatch
        idle_drv.licence_expiry = date.today() - timedelta(days=2)
        idle_drv.save(update_fields=['licence_expiry'])
        avail_veh = Vehicle.objects.get(organization=self.qa_org, registration_number='QA12TR1001')
        pending_bk = Booking.objects.filter(organization=self.qa_org, status=Booking.Status.PENDING).first()
        self.client.post(
            reverse('bookings:assign', args=[pending_bk.pk]),
            {'assigned_vehicle': avail_veh.pk, 'assigned_driver': idle_drv.pk},
        )
        pending_bk.refresh_from_db()
        self.assertEqual(pending_bk.status, Booking.Status.PENDING)

        # Even if scheduled before expiry, start_trip_atomic refuses an expired driver licence
        scheduled_trip = Trip.objects.create(
            organization=self.qa_org,
            booking=pending_bk,
            vehicle=avail_veh,
            driver=idle_drv,
            starting_location='Pune',
            destination='Satara',
            starting_km=42500,
        )
        with self.assertRaises(ValueError):
            start_trip_atomic(scheduled_trip)

        # 3. Fuel list invalid query filter does not 500 + fuel_edit syncs vehicle odometer
        self.assertEqual(self.client.get(reverse('fuel:list'), {'vehicle': 'not-an-id'}).status_code, 200)
        fuel_entry = FuelEntry.objects.filter(organization=self.qa_org).first()
        target_veh = fuel_entry.vehicle
        new_odo = target_veh.current_odometer + 350
        self.client.post(
            reverse('fuel:edit', args=[fuel_entry.pk]),
            {
                'vehicle': target_veh.pk,
                'fuel_date': date.today().isoformat(),
                'fuel_type': FuelEntry.FuelType.DIESEL,
                'quantity_litres': '90.00',
                'rate_per_litre': '95.00',
                'odometer_reading': str(new_odo),
            },
        )
        target_veh.refresh_from_db()
        self.assertEqual(target_veh.current_odometer, new_odo)

        # 4. Expense invalid query filters do not 500; TM can edit manual expense, Accountant only can delete
        self.assertEqual(self.client.get(reverse('expenses:list'), {'vehicle': 'abc', 'trip': 'xyz'}).status_code, 200)
        manual_exp = Expense.objects.filter(
            organization=self.qa_org, fuel_entry__isnull=True, maintenance_record__isnull=True
        ).first()
        self.assertEqual(self.client.get(reverse('expenses:edit', args=[manual_exp.pk])).status_code, 200)
        self.assertEqual(self.client.post(reverse('expenses:delete', args=[manual_exp.pk])).status_code, 403)
        self.client.force_login(self.qa_acc)
        self.assertEqual(self.client.post(reverse('expenses:delete', args=[manual_exp.pk])).status_code, 302)
        self.assertFalse(Expense.objects.filter(pk=manual_exp.pk).exists())

        # 6. Inactive organization blocks login AND immediately blocks existing session data access
        self.client.force_login(self.qa_admin)
        self.assertEqual(self.client.get(reverse('vehicles:list')).context['page_obj'].paginator.count, 3)
        self.qa_org.is_active = False
        self.qa_org.save(update_fields=['is_active'])
        # Existing active session immediately sees zero org data
        self.assertEqual(self.client.get(reverse('vehicles:list')).context['page_obj'].paginator.count, 0)
        # Fresh login rejected with clear message
        self.client.logout()
        login_blocked = self.client.post(
            reverse('accounts:login'),
            {'username': 'qa_admin', 'password': self.QA_PASS},
            follow=True,
        )
        self.assertFalse(login_blocked.wsgi_request.user.is_authenticated)
        self.assertContains(login_blocked, 'organization is currently inactive')
