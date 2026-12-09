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
