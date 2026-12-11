from datetime import date
from decimal import Decimal
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from bookings.models import Booking
from customers.models import Customer
from drivers.models import Driver
from expenses.models import Expense, sync_fuel_expense
from finance.models import Invoice, Payment
from fuel.models import FuelEntry
from organizations.models import Organization
from trips.models import Trip
from vehicles.models import Vehicle


class FinanceBillingAndProfitLossTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(
            name='Prime Logistics', code='PRIME', phone='9800012345', address='Pune', default_gst_rate=Decimal('5.00')
        )
        self.accountant = User.objects.create_user(
            username='acc1', password='Password@123', role=User.Role.ACCOUNTANT, organization=self.org
        )
        self.customer = Customer.objects.create(
            organization=self.org, name='Bharat Industries', mobile='9811122233', address='Pune', gst_number='27ABCDE1234F1Z5'
        )
        self.vehicle = Vehicle.objects.create(
            organization=self.org, registration_number='MH14XY1234', name='Container Truck', ownership_type=Vehicle.OwnershipType.RENTED, owner_name='Mr. Kale'
        )
        self.driver = Driver.objects.create(
            organization=self.org, full_name='Vikram Shinde', phone='9777766666', licence_number='MH14-999'
        )

    def test_invoice_links_booking_advance_without_double_counting_and_partial_payments(self):
        booking = Booking.objects.create(
            organization=self.org,
            customer=self.customer,
            pickup_address='Pune',
            delivery_address='Bangalore',
            material_description='Machinery',
            transport_charges=Decimal('20000.00'),
            advance_amount=Decimal('5000.00'),
        )
        # Advance recorded as a Payment
        Payment.objects.create(
            organization=self.org,
            party_type=Payment.PartyType.CUSTOMER,
            payment_category=Payment.Category.ADVANCE,
            customer=self.customer,
            booking=booking,
            amount=Decimal('5000.00'),
            payment_date=date.today(),
            payment_method=Payment.PaymentMethod.UPI,
            reference_number='UTR-ADV-001',
        )

        self.client.force_login(self.accountant)
        resp = self.client.post(reverse('finance:invoice_create'), {
            'booking': booking.pk,
            'customer': self.customer.pk,
            'invoice_date': date.today().isoformat(),
            'is_gst': 'on',
            'gst_rate': '5.00',
            'transport_charges': '20000.00',
            'loading_charges': '0.00',
            'unloading_charges': '0.00',
            'additional_charges': '0.00',
            'discount': '0.00',
        })
        inv = Invoice.objects.first()
        self.assertRedirects(resp, reverse('finance:invoice_detail', args=[inv.pk]))
        # 20000 + 5% GST = 21000; 5000 advance applied ONCE -> 16000 pending!
        self.assertEqual(inv.subtotal, Decimal('20000.00'))
        self.assertEqual(inv.tax_amount, Decimal('1000.00'))
        self.assertEqual(inv.cgst_amount, Decimal('500.00'))
        self.assertEqual(inv.sgst_amount, Decimal('500.00'))
        self.assertEqual(inv.total_amount, Decimal('21000.00'))
        self.assertEqual(inv.advance_received, Decimal('5000.00'))
        self.assertEqual(inv.paid_amount, Decimal('5000.00'))
        self.assertEqual(inv.pending_amount, Decimal('16000.00'))
        self.assertEqual(inv.status, Invoice.Status.PARTIALLY_PAID)

        # Overpayment (>16000) is rejected
        self.client.post(reverse('finance:payment_create'), {
            'party_type': Payment.PartyType.CUSTOMER,
            'payment_category': Payment.Category.PARTIAL,
            'payment_method': Payment.PaymentMethod.BANK_TRANSFER,
            'invoice': inv.pk,
            'customer': self.customer.pk,
            'amount': '17000.00',
            'payment_date': date.today().isoformat(),
            'reference_number': 'UTR-OVER-1',
        })
        inv.refresh_from_db()
        self.assertEqual(inv.pending_amount, Decimal('16000.00'))

        # Valid partial payment of 6000 -> pending becomes 10000
        self.client.post(reverse('finance:payment_create'), {
            'party_type': Payment.PartyType.CUSTOMER,
            'payment_category': Payment.Category.PARTIAL,
            'payment_method': Payment.PaymentMethod.BANK_TRANSFER,
            'invoice': inv.pk,
            'customer': self.customer.pk,
            'amount': '6000.00',
            'payment_date': date.today().isoformat(),
            'reference_number': 'UTR-PART-002',
        })
        inv.refresh_from_db()
        self.assertEqual(inv.paid_amount, Decimal('11000.00'))
        self.assertEqual(inv.pending_amount, Decimal('10000.00'))
        self.assertEqual(inv.status, Invoice.Status.PARTIALLY_PAID)

        # Duplicate reference rejected
        self.client.post(reverse('finance:payment_create'), {
            'party_type': Payment.PartyType.CUSTOMER,
            'payment_category': Payment.Category.PARTIAL,
            'payment_method': Payment.PaymentMethod.BANK_TRANSFER,
            'invoice': inv.pk,
            'customer': self.customer.pk,
            'amount': '1000.00',
            'payment_date': date.today().isoformat(),
            'reference_number': 'UTR-PART-002',
        })
        inv.refresh_from_db()
        self.assertEqual(inv.paid_amount, Decimal('11000.00'))

        # Final balance payment of 10000 -> status PAID
        self.client.post(reverse('finance:payment_create'), {
            'party_type': Payment.PartyType.CUSTOMER,
            'payment_category': Payment.Category.FULL,
            'payment_method': Payment.PaymentMethod.CASH,
            'invoice': inv.pk,
            'customer': self.customer.pk,
            'amount': '10000.00',
            'payment_date': date.today().isoformat(),
        })
        inv.refresh_from_db()
        self.assertEqual(inv.pending_amount, Decimal('0.00'))
        self.assertEqual(inv.status, Invoice.Status.PAID)

        # Invoice PDF generation works
        pdf_resp = self.client.get(reverse('finance:invoice_pdf', args=[inv.pk]))
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertTrue(pdf_resp.content.startswith(b'%PDF'))

    def test_trip_profit_and_loss_calculation(self):
        booking = Booking.objects.create(
            organization=self.org,
            customer=self.customer,
            pickup_address='Pune',
            delivery_address='Hyderabad',
            material_description='Auto Parts',
            transport_charges=Decimal('25000.00'),
        )
        trip = Trip.objects.create(
            organization=self.org,
            booking=booking,
            vehicle=self.vehicle,
            driver=self.driver,
            starting_location='Pune',
            destination='Hyderabad',
            starting_km=5000,
            ending_km=5560,
            status=Trip.Status.COMPLETED,
        )
        fuel = FuelEntry.objects.create(
            organization=self.org,
            vehicle=self.vehicle,
            trip=trip,
            driver=self.driver,
            quantity_litres=Decimal('100.00'),
            rate_per_litre=Decimal('90.00'),
        )
        sync_fuel_expense(fuel)
        Expense.objects.create(
            organization=self.org,
            category=Expense.Category.TOLL,
            vehicle=self.vehicle,
            trip=trip,
            amount=Decimal('2000.00'),
        )
        Expense.objects.create(
            organization=self.org,
            category=Expense.Category.DRIVER_PAYMENT,
            vehicle=self.vehicle,
            trip=trip,
            amount=Decimal('1500.00'),
        )
        # Income = 25000, Expenses = 9000 + 2000 + 1500 = 12500, Profit = 12500
        self.assertEqual(trip.trip_income, Decimal('25000.00'))
        self.assertEqual(trip.total_expenses, Decimal('12500.00'))
        self.assertEqual(trip.net_profit, Decimal('12500.00'))

    def test_customer_portal_booking_and_pending_payment_verification(self):
        cust_user = User.objects.create_user(
            username='cp_cust', password='Password@123', role=User.Role.CUSTOMER, organization=self.org
        )
        self.customer.user = cust_user
        self.customer.save()

        self.client.force_login(cust_user)
        resp = self.client.post(reverse('dashboard:customer_booking_create'), {
            'pickup_address': 'Pune',
            'delivery_address': 'Indore',
            'material_description': 'Electronics',
            'weight': '2.50',
            'weight_unit': 'Tons',
            'quantity': '10',
        })
        booking = Booking.objects.get(customer=self.customer, delivery_address='Indore')
        self.assertEqual(booking.status, Booking.Status.PENDING)
        self.assertRedirects(resp, reverse('dashboard:customer_booking_detail', args=[booking.pk]))

        inv = Invoice.objects.create(
            organization=self.org,
            customer=self.customer,
            booking=booking,
            transport_charges=Decimal('10000.00'),
            is_gst=False,
        )
        # Customer submits payment reference -> stays PENDING until accountant approves
        self.client.post(reverse('dashboard:customer_invoice_detail', args=[inv.pk]), {
            'amount': '4000.00',
            'payment_method': Payment.PaymentMethod.UPI,
            'reference_number': 'UPI-CP-100',
        })
        inv.refresh_from_db()
        self.assertEqual(inv.paid_amount, Decimal('0.00'))
        self.assertEqual(inv.pending_amount, Decimal('10000.00'))

        # Accountant approves pending payment
        pending_pay = Payment.objects.get(reference_number='UPI-CP-100')
        self.client.force_login(self.accountant)
        self.client.post(reverse('finance:payment_verify', args=[pending_pay.pk]), {'decision': 'approve'})
        inv.refresh_from_db()
        self.assertEqual(inv.paid_amount, Decimal('4000.00'))
        self.assertEqual(inv.pending_amount, Decimal('6000.00'))
        self.assertEqual(inv.status, Invoice.Status.PARTIALLY_PAID)

        # Customer portal booking history, booking document, and receipt PDF work & isolate other customers
        self.client.force_login(cust_user)
        self.assertEqual(self.client.get(reverse('dashboard:customer_bookings_list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('dashboard:customer_booking_document', args=[booking.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('dashboard:customer_payment_receipt', args=[pending_pay.pk])).status_code, 200)
        pdf_rcp = self.client.get(f"{reverse('dashboard:customer_payment_receipt', args=[pending_pay.pk])}?format=pdf")
        self.assertTrue(pdf_rcp.content.startswith(b'%PDF'))

        other_cust_user = User.objects.create_user(
            username='cp_other', password='Password@123', role=User.Role.CUSTOMER, organization=self.org
        )
        Customer.objects.create(organization=self.org, user=other_cust_user, name='Other Co', mobile='9000012345', address='Surat')
        self.client.force_login(other_cust_user)
        self.assertEqual(self.client.get(reverse('dashboard:customer_payment_receipt', args=[pending_pay.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('dashboard:customer_booking_document', args=[booking.pk])).status_code, 404)

    def test_finance_dashboard_cash_flow_and_payment_reminders(self):
        from datetime import timedelta
        from django.core.management import call_command
        from notifications.models import Notification

        # Create overdue invoice + completed payment + fuel expense
        overdue_inv = Invoice.objects.create(
            organization=self.org,
            customer=self.customer,
            invoice_date=date.today() - timedelta(days=20),
            due_date=date.today() - timedelta(days=5),
            transport_charges=Decimal('10000.00'),
            is_gst=False,
        )
        Payment.objects.create(
            organization=self.org,
            party_type=Payment.PartyType.CUSTOMER,
            payment_category=Payment.Category.PARTIAL,
            customer=self.customer,
            invoice=overdue_inv,
            amount=Decimal('3000.00'),
            payment_date=date.today(),
            payment_method=Payment.PaymentMethod.UPI,
            reference_number='CF-IN-01',
        )
        overdue_inv.sync_payments()
        overdue_inv.save()

        Expense.objects.create(
            organization=self.org,
            category=Expense.Category.TOLL,
            vehicle=self.vehicle,
            amount=Decimal('500.00'),
            expense_date=date.today(),
        )

        self.client.force_login(self.accountant)
        dash_resp = self.client.get(reverse('finance:dashboard'))
        self.assertEqual(dash_resp.status_code, 200)
        cf_resp = self.client.get(reverse('finance:cash_flow'))
        self.assertEqual(cf_resp.status_code, 200)
        self.assertEqual(cf_resp.context['total_received'], Decimal('3000.00'))
        self.assertEqual(cf_resp.context['total_paid'], Decimal('500.00'))
        self.assertEqual(cf_resp.context['net_cash_flow'], Decimal('2500.00'))
        self.assertEqual(self.client.get(f"{reverse('finance:cash_flow')}?export=xlsx").status_code, 200)
        self.assertTrue(self.client.get(f"{reverse('finance:cash_flow')}?export=pdf").content.startswith(b'%PDF'))

        # Payment reminders dashboard + scheduled command deduplication
        self.assertEqual(self.client.get(reverse('finance:payment_reminders')).status_code, 200)
        call_command('send_payment_reminders')
        cnt = Notification.objects.filter(category=Notification.Category.PAYMENT).count()
        self.assertGreater(cnt, 0)
        call_command('send_payment_reminders')
        self.assertEqual(Notification.objects.filter(category=Notification.Category.PAYMENT).count(), cnt)
        call_command('generate_scheduled_summaries')

    def test_invoice_forms_xml_pdf_and_cross_org_payment_isolation(self):
        other_org = Organization.objects.create(name='Other Org & Co', code='OTHERCO', phone='9999888877', address='Surat')
        other_cust = Customer.objects.create(organization=other_org, name='Rao & Sons <Exports>', mobile='9123456789', address='A & B Rd')
        other_inv = Invoice.objects.create(
            organization=other_org,
            customer=other_cust,
            transport_charges=Decimal('15000.00'),
        )

        self.client.force_login(self.accountant)
        # Create (without ?booking) & Edit invoice forms render without VariableDoesNotExist
        self.assertEqual(self.client.get(reverse('finance:invoice_create')).status_code, 200)
        self.assertEqual(self.client.get(reverse('finance:invoice_edit', args=[other_inv.pk])).status_code, 404)

        inv_a = Invoice.objects.create(
            organization=self.org,
            customer=self.customer,
            transport_charges=Decimal('10000.00'),
            loading_charges=Decimal('250.50'),
            unloading_charges=Decimal('100.25'),
        )
        self.assertEqual(self.client.get(reverse('finance:invoice_edit', args=[inv_a.pk])).status_code, 200)

        # Cross-org invoice IDOR & blank customer POST do not mutate other_inv or raise 500
        idor_resp = self.client.post(reverse('finance:payment_create'), {
            'party_type': Payment.PartyType.CUSTOMER,
            'payment_category': Payment.Category.INVOICE_PAYMENT,
            'invoice': other_inv.pk,
            'customer': '',
            'amount': '500.00',
            'payment_date': date.today().isoformat(),
            'payment_method': Payment.PaymentMethod.CASH,
        })
        self.assertEqual(idor_resp.status_code, 200)
        other_inv.refresh_from_db()
        self.assertEqual(other_inv.paid_amount, Decimal('0.00'))

        # XML special chars (&, <, >) in customer/org names render PDF cleanly
        from finance.pdf_utils import build_invoice_pdf
        pdf_bytes = build_invoice_pdf(other_inv)
        self.assertTrue(pdf_bytes.startswith(b'%PDF'))

        # Malformed query parameters across finance/drivers/analytics/reports return 200 safely
        self.assertEqual(self.client.get(f"{reverse('finance:payment_list')}?date_from=invalid").status_code, 200)
        self.assertEqual(self.client.get(f"{reverse('drivers:salaries')}?month=bad&year=bad").status_code, 200)
        self.assertEqual(self.client.get(f"{reverse('reports:analytics')}?preset=custom&date_from=bad").status_code, 200)


class RazorpayIntegrationTests(TestCase):
    """Automated tests for Razorpay checkout, verification, webhooks, RBAC & reconciliation."""

    DUMMY_KEY_ID = 'rzp_test_dummy_key_01'
    DUMMY_KEY_SECRET = 'dummy_secret_for_tests_01'
    DUMMY_WEBHOOK_SECRET = 'dummy_webhook_secret_01'

    def setUp(self):
        self.org = Organization.objects.create(
            name='Apex Freight', code='APEXRZP', phone='9800099900', address='Mumbai', default_gst_rate=Decimal('5.00')
        )
        self.other_org = Organization.objects.create(
            name='Zenith Cargo', code='ZENRZP', phone='9800088800', address='Bengaluru', default_gst_rate=Decimal('5.00')
        )
        self.accountant = User.objects.create_user(
            username='rzp_acc', password='Password@123', role=User.Role.ACCOUNTANT, organization=self.org
        )
        self.admin = User.objects.create_user(
            username='rzp_admin', password='Password@123', role=User.Role.ADMIN, organization=self.org
        )
        self.tm = User.objects.create_user(
            username='rzp_tm', password='Password@123', role=User.Role.TRANSPORT_MANAGER, organization=self.org
        )
        self.driver_user = User.objects.create_user(
            username='rzp_drv', password='Password@123', role=User.Role.DRIVER, organization=self.org
        )
        self.cust_user = User.objects.create_user(
            username='rzp_cust1', password='Password@123', role=User.Role.CUSTOMER, organization=self.org, email='c1@demo.local'
        )
        self.other_cust_user = User.objects.create_user(
            username='rzp_cust2', password='Password@123', role=User.Role.CUSTOMER, organization=self.org, email='c2@demo.local'
        )
        self.cross_org_cust_user = User.objects.create_user(
            username='rzp_cust_otherorg', password='Password@123', role=User.Role.CUSTOMER, organization=self.other_org
        )
        self.customer1 = Customer.objects.create(
            organization=self.org, user=self.cust_user, name='Reliance Demo', mobile='9811100001', address='Mumbai', email='c1@demo.local'
        )
        self.customer2 = Customer.objects.create(
            organization=self.org, user=self.other_cust_user, name='Tata Demo', mobile='9811100002', address='Pune'
        )
        self.cross_cust = Customer.objects.create(
            organization=self.other_org, user=self.cross_org_cust_user, name='Deccan Agro', mobile='9811100003', address='BLR'
        )
        self.booking = Booking.objects.create(
            organization=self.org,
            customer=self.customer1,
            pickup_address='Mumbai',
            delivery_address='Pune',
            material_description='Industrial Valves',
            transport_charges=Decimal('10000.00'),
        )
        self.invoice = Invoice.objects.create(
            organization=self.org,
            customer=self.customer1,
            booking=self.booking,
            transport_charges=Decimal('10000.00'),
            is_gst=False,
        )
        self.other_cust_invoice = Invoice.objects.create(
            organization=self.org,
            customer=self.customer2,
            transport_charges=Decimal('5000.00'),
            is_gst=False,
        )
        self.cross_org_invoice = Invoice.objects.create(
            organization=self.other_org,
            customer=self.cross_cust,
            transport_charges=Decimal('7500.00'),
            is_gst=False,
        )

    @staticmethod
    def _sign_checkout(order_id, payment_id, secret):
        import hashlib, hmac
        msg = f'{order_id}|{payment_id}'.encode('utf-8')
        return hmac.new(secret.encode('utf-8'), msg, hashlib.sha256).hexdigest()

    @staticmethod
    def _sign_webhook(raw_bytes, secret):
        import hashlib, hmac
        return hmac.new(secret.encode('utf-8'), raw_bytes, hashlib.sha256).hexdigest()

    def _mock_client(self, order_id='order_test_001', payment_status='captured', amount_paise=1000000, method='upi'):
        import razorpay
        from unittest.mock import MagicMock

        client = MagicMock()
        client.auth = (self.DUMMY_KEY_ID, self.DUMMY_KEY_SECRET)
        client.order.create.return_value = {'id': order_id, 'amount': amount_paise, 'currency': 'INR', 'status': 'created'}
        client.payment.fetch.return_value = {
            'id': 'pay_test_001',
            'order_id': order_id,
            'amount': amount_paise,
            'status': payment_status,
            'method': method,
        }
        client.order.payments.return_value = {
            'items': [{
                'id': 'pay_test_001',
                'order_id': order_id,
                'amount': amount_paise,
                'status': payment_status,
                'method': method,
            }]
        }
        real_util = razorpay.Utility(client)
        client.utility = real_util
        return client

    def test_invoice_partial_and_full_razorpay_payment_and_idempotency(self):
        import json
        from unittest.mock import patch
        from django.test import override_settings
        from finance.models import RazorpayTransaction

        with override_settings(
            RAZORPAY_KEY_ID=self.DUMMY_KEY_ID,
            RAZORPAY_KEY_SECRET=self.DUMMY_KEY_SECRET,
            RAZORPAY_WEBHOOK_SECRET=self.DUMMY_WEBHOOK_SECRET,
        ):
            self.client.force_login(self.cust_user)

            # 1. Negative / zero / overpayment rejections
            bad_zero = self.client.post(
                reverse('finance:razorpay_create_order'),
                data=json.dumps({'target_type': 'invoice', 'target_id': self.invoice.pk, 'amount': '0'}),
                content_type='application/json',
            )
            self.assertEqual(bad_zero.status_code, 400)

            bad_over = self.client.post(
                reverse('finance:razorpay_create_order'),
                data=json.dumps({'target_type': 'invoice', 'target_id': self.invoice.pk, 'amount': '15000.00'}),
                content_type='application/json',
            )
            self.assertEqual(bad_over.status_code, 400)

            # 2. Partial payment (Rs. 4000.00 = 400000 paise)
            mock_c1 = self._mock_client(order_id='order_part_4000', amount_paise=400000, method='upi')
            with patch('finance.razorpay_service.get_razorpay_client', return_value=mock_c1):
                res1 = self.client.post(
                    reverse('finance:razorpay_create_order'),
                    data=json.dumps({'target_type': 'invoice', 'target_id': self.invoice.pk, 'amount': '4000.00'}),
                    content_type='application/json',
                )
                self.assertEqual(res1.status_code, 200)
                body1 = res1.json()
                self.assertEqual(body1['amount'], 400000)
                self.assertEqual(body1['key_id'], self.DUMMY_KEY_ID)
                self.assertNotIn(self.DUMMY_KEY_SECRET, res1.content.decode('utf-8'))

                # Invalid signature must be rejected without modifying balances
                bad_sig = self.client.post(
                    reverse('finance:razorpay_verify'),
                    data=json.dumps({
                        'razorpay_order_id': 'order_part_4000',
                        'razorpay_payment_id': 'pay_test_001',
                        'razorpay_signature': 'tampered_sig',
                    }),
                    content_type='application/json',
                )
                self.assertEqual(bad_sig.status_code, 400)
                self.invoice.refresh_from_db()
                self.assertEqual(self.invoice.pending_amount, Decimal('10000.00'))

                # Valid signature verification
                valid_sig = self._sign_checkout('order_part_4000', 'pay_test_001', self.DUMMY_KEY_SECRET)
                ok_verify = self.client.post(
                    reverse('finance:razorpay_verify'),
                    data=json.dumps({
                        'razorpay_order_id': 'order_part_4000',
                        'razorpay_payment_id': 'pay_test_001',
                        'razorpay_signature': valid_sig,
                    }),
                    content_type='application/json',
                )
                self.assertEqual(ok_verify.status_code, 200)
                v_json = ok_verify.json()
                self.assertEqual(v_json['status'], 'captured')
                self.assertTrue(v_json['created'])

                # Duplicate callback must be idempotent (only 1 Payment created!)
                dup_verify = self.client.post(
                    reverse('finance:razorpay_verify'),
                    data=json.dumps({
                        'razorpay_order_id': 'order_part_4000',
                        'razorpay_payment_id': 'pay_test_001',
                        'razorpay_signature': valid_sig,
                    }),
                    content_type='application/json',
                )
                self.assertEqual(dup_verify.status_code, 200)
                self.assertFalse(dup_verify.json()['created'])

            self.invoice.refresh_from_db()
            self.booking.refresh_from_db()
            self.assertEqual(self.invoice.paid_amount, Decimal('4000.00'))
            self.assertEqual(self.invoice.pending_amount, Decimal('6000.00'))
            self.assertEqual(self.invoice.status, Invoice.Status.PARTIALLY_PAID)
            self.assertEqual(self.booking.advance_amount, Decimal('4000.00'))
            self.assertEqual(self.booking.remaining_balance, Decimal('6000.00'))
            self.assertEqual(Payment.objects.filter(invoice=self.invoice, status=Payment.Status.COMPLETED).count(), 1)

            # Receipt HTML & PDF work
            tx1 = RazorpayTransaction.objects.get(razorpay_order_id='order_part_4000')
            self.assertEqual(tx1.gateway_status, RazorpayTransaction.GatewayStatus.CAPTURED)
            self.assertEqual(self.client.get(reverse('dashboard:customer_payment_receipt', args=[tx1.payment.pk])).status_code, 200)
            pdf_rcp = self.client.get(reverse('dashboard:customer_payment_receipt', args=[tx1.payment.pk]) + '?format=pdf')
            self.assertTrue(pdf_rcp.content.startswith(b'%PDF'))

            # 3. Remaining balance full completion (Rs. 6000.00)
            mock_c2 = self._mock_client(order_id='order_rem_6000', amount_paise=600000, method='netbanking')
            mock_c2.payment.fetch.return_value['id'] = 'pay_test_002'
            with patch('finance.razorpay_service.get_razorpay_client', return_value=mock_c2):
                res2 = self.client.post(
                    reverse('finance:razorpay_create_order'),
                    data=json.dumps({'target_type': 'invoice', 'target_id': self.invoice.pk, 'amount': '6000.00'}),
                    content_type='application/json',
                )
                self.assertEqual(res2.status_code, 200)
                sig2 = self._sign_checkout('order_rem_6000', 'pay_test_002', self.DUMMY_KEY_SECRET)
                v2 = self.client.post(
                    reverse('finance:razorpay_verify'),
                    data=json.dumps({
                        'razorpay_order_id': 'order_rem_6000',
                        'razorpay_payment_id': 'pay_test_002',
                        'razorpay_signature': sig2,
                    }),
                    content_type='application/json',
                )
                self.assertEqual(v2.status_code, 200)

            self.invoice.refresh_from_db()
            self.booking.refresh_from_db()
            self.assertEqual(self.invoice.pending_amount, Decimal('0.00'))
            self.assertEqual(self.invoice.status, Invoice.Status.PAID)
            self.assertEqual(self.booking.remaining_balance, Decimal('0.00'))

    def test_booking_direct_advance_payment_and_failure_logging(self):
        import json
        from unittest.mock import patch
        from django.test import override_settings
        from finance.models import RazorpayTransaction

        direct_booking = Booking.objects.create(
            organization=self.org,
            customer=self.customer1,
            pickup_address='Thane',
            delivery_address='Nashik',
            material_description='Steel Coils',
            transport_charges=Decimal('12000.00'),
        )
        with override_settings(
            RAZORPAY_KEY_ID=self.DUMMY_KEY_ID,
            RAZORPAY_KEY_SECRET=self.DUMMY_KEY_SECRET,
        ):
            self.client.force_login(self.cust_user)

            # Failed booking payment attempt must NOT alter remaining_balance
            mock_fail = self._mock_client(order_id='order_bk_fail', amount_paise=300000)
            with patch('finance.razorpay_service.get_razorpay_client', return_value=mock_fail):
                self.client.post(
                    reverse('finance:razorpay_create_order'),
                    data=json.dumps({'target_type': 'booking', 'target_id': direct_booking.pk, 'amount': '3000.00'}),
                    content_type='application/json',
                )
            fail_resp = self.client.post(
                reverse('finance:razorpay_fail'),
                data=json.dumps({
                    'razorpay_order_id': 'order_bk_fail',
                    'razorpay_payment_id': 'pay_fail_01',
                    'error_code': 'BAD_REQUEST_ERROR',
                    'error_description': 'Insufficient funds in test wallet',
                }),
                content_type='application/json',
            )
            self.assertEqual(fail_resp.status_code, 200)
            direct_booking.refresh_from_db()
            self.assertEqual(direct_booking.advance_amount, Decimal('0.00'))
            self.assertEqual(direct_booking.remaining_balance, Decimal('12000.00'))
            self.assertEqual(
                RazorpayTransaction.objects.get(razorpay_order_id='order_bk_fail').gateway_status,
                RazorpayTransaction.GatewayStatus.FAILED,
            )

            # Valid partial advance payment (Rs. 5000.00) on booking -> syncs booking & links cleanly on invoice create
            mock_ok = self._mock_client(order_id='order_bk_ok', amount_paise=500000)
            mock_ok.payment.fetch.return_value['id'] = 'pay_bk_ok_01'
            with patch('finance.razorpay_service.get_razorpay_client', return_value=mock_ok):
                self.client.post(
                    reverse('finance:razorpay_create_order'),
                    data=json.dumps({'target_type': 'booking', 'target_id': direct_booking.pk, 'amount': '5000.00'}),
                    content_type='application/json',
                )
                sig = self._sign_checkout('order_bk_ok', 'pay_bk_ok_01', self.DUMMY_KEY_SECRET)
                v_resp = self.client.post(
                    reverse('finance:razorpay_verify'),
                    data=json.dumps({
                        'razorpay_order_id': 'order_bk_ok',
                        'razorpay_payment_id': 'pay_bk_ok_01',
                        'razorpay_signature': sig,
                    }),
                    content_type='application/json',
                )
                self.assertEqual(v_resp.status_code, 200)

            direct_booking.refresh_from_db()
            self.assertEqual(direct_booking.advance_amount, Decimal('5000.00'))
            self.assertEqual(direct_booking.remaining_balance, Decimal('7000.00'))

            # Generate invoice for this booking -> advance is linked once cleanly
            self.client.force_login(self.accountant)
            self.client.post(reverse('finance:invoice_create'), {
                'booking': direct_booking.pk,
                'customer': self.customer1.pk,
                'invoice_date': date.today().isoformat(),
                'transport_charges': '12000.00',
                'loading_charges': '0.00',
                'unloading_charges': '0.00',
                'additional_charges': '0.00',
                'discount': '0.00',
            })
            inv_bk = Invoice.objects.get(booking=direct_booking)
            self.assertEqual(inv_bk.paid_amount, Decimal('5000.00'))
            self.assertEqual(inv_bk.pending_amount, Decimal('7000.00'))

    def test_webhook_signature_idempotency_and_out_of_order_safety(self):
        import json
        from unittest.mock import patch
        from django.test import override_settings
        from finance.models import RazorpayTransaction, RazorpayWebhookLog

        with override_settings(
            RAZORPAY_KEY_ID=self.DUMMY_KEY_ID,
            RAZORPAY_KEY_SECRET=self.DUMMY_KEY_SECRET,
            RAZORPAY_WEBHOOK_SECRET='',
        ):
            # Missing webhook secret must reject with 503
            r_unconf = self.client.post(reverse('finance:razorpay_webhook'), data=b'{}', content_type='application/json')
            self.assertEqual(r_unconf.status_code, 503)

        with override_settings(
            RAZORPAY_KEY_ID=self.DUMMY_KEY_ID,
            RAZORPAY_KEY_SECRET=self.DUMMY_KEY_SECRET,
            RAZORPAY_WEBHOOK_SECRET=self.DUMMY_WEBHOOK_SECRET,
        ):
            self.client.force_login(self.cust_user)
            mock_c = self._mock_client(order_id='order_wh_01', amount_paise=1000000)
            with patch('finance.razorpay_service.get_razorpay_client', return_value=mock_c):
                self.client.post(
                    reverse('finance:razorpay_create_order'),
                    data=json.dumps({'target_type': 'invoice', 'target_id': self.invoice.pk, 'amount': '10000.00'}),
                    content_type='application/json',
                )
            self.client.logout()

            payload = json.dumps({
                'event': 'payment.captured',
                'payload': {
                    'payment': {
                        'entity': {
                            'id': 'pay_wh_01',
                            'order_id': 'order_wh_01',
                            'amount': 1000000,
                            'currency': 'INR',
                            'status': 'captured',
                            'method': 'upi',
                        }
                    }
                },
            }).encode('utf-8')

            # Invalid signature -> 400 and no DB mutation
            r_bad = self.client.post(
                reverse('finance:razorpay_webhook'),
                data=payload,
                content_type='application/json',
                HTTP_X_RAZORPAY_SIGNATURE='bad_sig',
                HTTP_X_RAZORPAY_EVENT_ID='evt_wh_01',
            )
            self.assertEqual(r_bad.status_code, 400)
            self.invoice.refresh_from_db()
            self.assertEqual(self.invoice.paid_amount, Decimal('0.00'))

            # Valid webhook -> captures & pays invoice
            valid_wh_sig = self._sign_webhook(payload, self.DUMMY_WEBHOOK_SECRET)
            r_ok = self.client.post(
                reverse('finance:razorpay_webhook'),
                data=payload,
                content_type='application/json',
                HTTP_X_RAZORPAY_SIGNATURE=valid_wh_sig,
                HTTP_X_RAZORPAY_EVENT_ID='evt_wh_01',
            )
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(r_ok.json()['status'], 'processed')
            self.invoice.refresh_from_db()
            self.assertEqual(self.invoice.status, Invoice.Status.PAID)

            # Duplicate webhook delivery -> ignored cleanly
            r_dup = self.client.post(
                reverse('finance:razorpay_webhook'),
                data=payload,
                content_type='application/json',
                HTTP_X_RAZORPAY_SIGNATURE=valid_wh_sig,
                HTTP_X_RAZORPAY_EVENT_ID='evt_wh_01',
            )
            self.assertEqual(r_dup.status_code, 200)
            self.assertEqual(r_dup.json()['status'], 'ignored_duplicate')
            self.assertEqual(Payment.objects.filter(invoice=self.invoice, status=Payment.Status.COMPLETED).count(), 1)

            # Out-of-order delayed payment.failed must NOT downgrade CAPTURED order
            fail_payload = json.dumps({
                'event': 'payment.failed',
                'payload': {
                    'payment': {
                        'entity': {
                            'id': 'pay_wh_failed_old',
                            'order_id': 'order_wh_01',
                            'error_code': 'LATE_TIMEOUT',
                            'error_description': 'Delayed failure event',
                        }
                    }
                },
            }).encode('utf-8')
            fail_sig = self._sign_webhook(fail_payload, self.DUMMY_WEBHOOK_SECRET)
            r_ooo = self.client.post(
                reverse('finance:razorpay_webhook'),
                data=fail_payload,
                content_type='application/json',
                HTTP_X_RAZORPAY_SIGNATURE=fail_sig,
                HTTP_X_RAZORPAY_EVENT_ID='evt_wh_ooo_02',
            )
            self.assertEqual(r_ooo.status_code, 200)
            tx_wh = RazorpayTransaction.objects.get(razorpay_order_id='order_wh_01')
            self.assertEqual(tx_wh.gateway_status, RazorpayTransaction.GatewayStatus.CAPTURED)
            self.assertTrue(RazorpayWebhookLog.objects.filter(razorpay_order_id='order_wh_01', signature_verified=True).exists())

    def test_rbac_cross_org_isolation_and_accountant_reconciliation(self):
        import json
        from unittest.mock import patch
        from django.test import override_settings
        from finance.models import RazorpayTransaction

        with override_settings(
            RAZORPAY_KEY_ID=self.DUMMY_KEY_ID,
            RAZORPAY_KEY_SECRET=self.DUMMY_KEY_SECRET,
        ):
            # Customer 1 cannot initiate payment on Customer 2's or Cross-Org's invoice
            self.client.force_login(self.cust_user)
            r_other = self.client.post(
                reverse('finance:razorpay_create_order'),
                data=json.dumps({'target_type': 'invoice', 'target_id': self.other_cust_invoice.pk}),
                content_type='application/json',
            )
            self.assertEqual(r_other.status_code, 404)

            r_cross = self.client.post(
                reverse('finance:razorpay_create_order'),
                data=json.dumps({'target_type': 'invoice', 'target_id': self.cross_org_invoice.pk}),
                content_type='application/json',
            )
            self.assertEqual(r_cross.status_code, 404)

            # Non-customer roles blocked from Customer checkout APIs
            for non_cust in (self.driver_user, self.tm, self.accountant):
                self.client.force_login(non_cust)
                r_blk = self.client.post(
                    reverse('finance:razorpay_create_order'),
                    data=json.dumps({'target_type': 'invoice', 'target_id': self.invoice.pk}),
                    content_type='application/json',
                )
                self.assertEqual(r_blk.status_code, 403)

            # Driver & Transport Manager blocked from Finance Razorpay monitor
            for blocked_staff in (self.driver_user, self.tm, self.cust_user):
                self.client.force_login(blocked_staff)
                self.assertEqual(self.client.get(reverse('finance:razorpay_transactions')).status_code, 403)

            # Seed an uncaptured order in self.org and one in other_org
            tx_local = RazorpayTransaction.objects.create(
                organization=self.org,
                customer=self.customer1,
                invoice=self.invoice,
                razorpay_order_id='order_rec_local',
                amount=Decimal('10000.00'),
                amount_paise=1000000,
                gateway_status=RazorpayTransaction.GatewayStatus.CREATED,
                initiated_by=self.cust_user,
            )
            tx_cross = RazorpayTransaction.objects.create(
                organization=self.other_org,
                customer=self.cross_cust,
                invoice=self.cross_org_invoice,
                razorpay_order_id='order_rec_cross',
                amount=Decimal('7500.00'),
                amount_paise=750000,
                gateway_status=RazorpayTransaction.GatewayStatus.CREATED,
                initiated_by=self.cross_org_cust_user,
            )

            # Accountant sees only self.org and can reconcile tx_local
            self.client.force_login(self.accountant)
            mon_resp = self.client.get(reverse('finance:razorpay_transactions'))
            self.assertEqual(mon_resp.status_code, 200)
            self.assertContains(mon_resp, 'order_rec_local')
            self.assertNotContains(mon_resp, 'order_rec_cross')

            # Cross-org reconcile is rejected 404
            self.assertEqual(self.client.post(reverse('finance:razorpay_reconcile', args=[tx_cross.pk])).status_code, 404)

            mock_rec = self._mock_client(order_id='order_rec_local', amount_paise=1000000, method='card')
            mock_rec.order.payments.return_value['items'][0]['id'] = 'pay_rec_local_01'
            with patch('finance.razorpay_service.get_razorpay_client', return_value=mock_rec):
                rec_resp = self.client.post(reverse('finance:razorpay_reconcile', args=[tx_local.pk]))
                self.assertRedirects(rec_resp, reverse('finance:razorpay_transactions'))

            tx_local.refresh_from_db()
            self.invoice.refresh_from_db()
            self.assertEqual(tx_local.gateway_status, RazorpayTransaction.GatewayStatus.CAPTURED)
            self.assertEqual(self.invoice.status, Invoice.Status.PAID)

            # Admin can also view monitor in org scope
            self.client.force_login(self.admin)
            self.assertEqual(self.client.get(reverse('finance:razorpay_transactions')).status_code, 200)
