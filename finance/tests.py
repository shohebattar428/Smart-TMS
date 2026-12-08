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
