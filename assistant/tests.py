from datetime import date
from decimal import Decimal
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import User
from assistant.models import ChatMessage
from bookings.models import Booking
from customers.models import Customer
from drivers.models import Driver
from finance.models import Invoice
from organizations.models import Organization
from trips.models import Trip
from vehicles.models import Vehicle


class BusinessAssistantTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(
            name='Horizon Carriers', code='HORIZON', phone='9888877777', address='Pune'
        )
        self.admin = User.objects.create_user(
            username='ai_admin', password='Password@123', role=User.Role.ADMIN, organization=self.org
        )
        self.tm = User.objects.create_user(
            username='ai_tm', password='Password@123', role=User.Role.TRANSPORT_MANAGER, organization=self.org
        )
        self.drv_u = User.objects.create_user(
            username='ai_drv', password='Password@123', role=User.Role.DRIVER, organization=self.org
        )
        self.cust_u = User.objects.create_user(
            username='ai_cust', password='Password@123', role=User.Role.CUSTOMER, organization=self.org
        )
        self.customer = Customer.objects.create(
            organization=self.org, user=self.cust_u, name='Star Traders', mobile='9123456789', address='Pune'
        )
        self.driver = Driver.objects.create(
            organization=self.org, user=self.drv_u, full_name='Kiran Mane', phone='9234567890', licence_number='MH12-AI-1'
        )
        self.vehicle = Vehicle.objects.create(
            organization=self.org, registration_number='MH12AI0001', name='Ashok Leyland'
        )
        self.booking = Booking.objects.create(
            organization=self.org, customer=self.customer, pickup_address='Pune', delivery_address='Goa',
            material_description='Goods', transport_charges=Decimal('22000.00'),
        )
        Trip.objects.create(
            organization=self.org, booking=self.booking, vehicle=self.vehicle, driver=self.driver,
            starting_location='Pune', destination='Goa', starting_km=1000, ending_km=1450, status=Trip.Status.COMPLETED,
        )
        Invoice.objects.create(
            organization=self.org, customer=self.customer, booking=self.booking,
            invoice_date=date.today(), transport_charges=Decimal('22000.00'), is_gst=False,
        )

    @override_settings(GEMINI_API_KEY='')
    def test_assistant_rule_based_fallback_and_rbac_isolation(self):
        # Admin can ask financial and operational questions in fallback mode
        self.client.force_login(self.admin)
        resp = self.client.post(
            reverse('assistant:chat'),
            {'question': 'What is our total revenue this month?'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['ok'])
        self.assertIn('22000.00', data['answer'])
        self.assertEqual(data['provider'], 'Rule-Based Engine')

        # Driver cannot query company revenue
        self.client.force_login(self.drv_u)
        drv_resp = self.client.post(
            reverse('assistant:chat'),
            {'question': 'What is our total revenue this month?'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertIn('Access restricted', drv_resp.json()['answer'])

        # Driver can query own trips
        drv_ok = self.client.post(
            reverse('assistant:chat'),
            {'question': 'Show my completed trips'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertIn('Kiran Mane', drv_ok.json()['answer'])

        # Customer cannot query top vehicle profit
        self.client.force_login(self.cust_u)
        cust_resp = self.client.post(
            reverse('assistant:chat'),
            {'question': 'Which vehicle generated the highest profit?'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertIn('Access restricted', cust_resp.json()['answer'])

        # Transport Manager cannot query company revenue, but can query top drivers
        self.client.force_login(self.tm)
        tm_fin = self.client.post(
            reverse('assistant:chat'),
            {'question': 'What is our total revenue this month?'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertIn('Accountant', tm_fin.json()['answer'])
        tm_drv = self.client.post(
            reverse('assistant:chat'),
            {'question': 'Which drivers completed the most trips?'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertIn('Kiran Mane', tm_drv.json()['answer'])
        self.assertTrue(ChatMessage.objects.filter(user=self.tm).exists())
