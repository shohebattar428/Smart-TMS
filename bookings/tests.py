from datetime import date
from decimal import Decimal
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from bookings.models import Booking
from customers.models import Customer
from organizations.models import Organization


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
