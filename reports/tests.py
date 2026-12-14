from decimal import Decimal
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from bookings.models import Booking
from customers.models import Customer
from drivers.models import Driver
from organizations.models import Organization
from reports.views import REPORT_CATALOG
from vehicles.models import Vehicle


class ReportsAndExportsTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(
            name='Metro Transport', code='METRO', phone='9876500001', address='Nagpur'
        )
        self.admin = User.objects.create_user(
            username='rep_admin', password='Password@123', role=User.Role.ADMIN, organization=self.org
        )
        self.customer = Customer.objects.create(
            organization=self.org, name='Kisan Agro', mobile='9000099999', address='Nagpur'
        )
        self.vehicle = Vehicle.objects.create(
            organization=self.org, registration_number='MH31AA1111', name='Eicher Pro'
        )
        self.driver = Driver.objects.create(
            organization=self.org, full_name='Anil Deshmukh', phone='9000088888', licence_number='MH31-101'
        )
        Booking.objects.create(
            organization=self.org,
            customer=self.customer,
            pickup_address='Nagpur',
            delivery_address='Pune',
            material_description='Grain',
            transport_charges=Decimal('18000.00'),
        )

    def test_all_reports_render_and_export_excel_pdf_print(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('reports:index')).status_code, 200)

        for key, _, _ in REPORT_CATALOG:
            url = reverse('reports:detail', args=[key])
            self.assertEqual(self.client.get(url).status_code, 200, msg=f'Failed HTML report: {key}')
            self.assertEqual(self.client.get(f'{url}?print=1').status_code, 200, msg=f'Failed Print report: {key}')

            xlsx_resp = self.client.get(f'{url}?export=xlsx')
            self.assertEqual(xlsx_resp.status_code, 200, msg=f'Failed Excel export: {key}')
            self.assertIn('spreadsheetml', xlsx_resp['Content-Type'])

            pdf_resp = self.client.get(f'{url}?export=pdf')
            self.assertEqual(pdf_resp.status_code, 200, msg=f'Failed PDF export: {key}')
            self.assertTrue(pdf_resp.content.startswith(b'%PDF'), msg=f'Invalid PDF bytes for: {key}')

    def test_bi_analytics_dashboard_presets_and_isolation(self):
        org2 = Organization.objects.create(name='Other Org', code='OTHER', phone='9000000000', address='Delhi')
        Vehicle.objects.create(organization=org2, registration_number='DL01ZZ9999', name='Other Truck')

        self.client.force_login(self.admin)
        for preset in ('all', 'today', 'week', 'month', 'prev_month', 'year'):
            resp = self.client.get(f"{reverse('reports:analytics')}?preset={preset}")
            self.assertEqual(resp.status_code, 200, msg=f'Failed BI preset: {preset}')
        resp_all = self.client.get(reverse('reports:analytics'))
        self.assertContains(resp_all, 'MH31AA1111')
        self.assertNotContains(resp_all, 'DL01ZZ9999')
