from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from bookings.models import Booking
from customers.models import Customer
from drivers.models import Driver
from notifications.models import Notification, NotificationDeliveryLog
from organizations.models import Branch, Organization
from trips.models import Trip, TripLocationLog
from vehicles.models import Vehicle
from website.models import (
    ContactInquiry,
    QuoteRequest,
    WebsiteBlogPost,
    WebsiteFAQ,
    WebsiteFleetCategory,
    WebsiteService,
    WebsiteSettings,
)
from website.services import ensure_website_defaults


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class PublicWebsiteAndManagementTests(TestCase):
    def setUp(self):
        cache.clear()
        self.org_a = Organization.objects.create(
            name='Apex Fleet Corp',
            code='APEX-WEB',
            email='apex@example.com',
            phone='9800011122',
            address='Mumbai, MH',
        )
        self.org_b = Organization.objects.create(
            name='Zenith Freight',
            code='ZEN-WEB',
            email='zen@example.com',
            phone='9800033344',
            address='Bengaluru, KA',
        )
        self.branch_a1 = Branch.objects.create(organization=self.org_a, name='Mumbai Branch', code='MUM-W', is_head_office=True)
        self.branch_a2 = Branch.objects.create(organization=self.org_a, name='Pune Branch', code='PUN-W')

        self.super_admin = User.objects.create_user(
            username='web_sa', email='sa@example.com', password='Password@123',
            role=User.Role.SUPER_ADMIN, organization=self.org_a,
        )
        self.admin_a = User.objects.create_user(
            username='web_admin_a', email='adma@example.com', password='Password@123',
            role=User.Role.ADMIN, organization=self.org_a,
        )
        self.branch_admin_a1 = User.objects.create_user(
            username='web_badmin_a1', email='ba1@example.com', password='Password@123',
            role=User.Role.ADMIN, organization=self.org_a, branch=self.branch_a1,
        )
        self.tm_a = User.objects.create_user(
            username='web_tm_a', email='tma@example.com', password='Password@123',
            role=User.Role.TRANSPORT_MANAGER, organization=self.org_a,
        )
        self.acc_a = User.objects.create_user(
            username='web_acc_a', email='acca@example.com', password='Password@123',
            role=User.Role.ACCOUNTANT, organization=self.org_a,
        )
        self.cust_user_a = User.objects.create_user(
            username='web_cust_a', email='custa@example.com', password='Password@123',
            role=User.Role.CUSTOMER, organization=self.org_a,
        )
        self.cust_user_other = User.objects.create_user(
            username='web_cust_other', email='other@example.com', password='Password@123',
            role=User.Role.CUSTOMER, organization=self.org_a,
        )
        self.customer_a = Customer.objects.create(
            organization=self.org_a, branch=self.branch_a1, user=self.cust_user_a,
            name='Alpha Shippers', mobile='9811122233', email='custa@example.com', address='Mumbai',
        )
        self.vehicle_a = Vehicle.objects.create(
            organization=self.org_a, branch=self.branch_a1,
            registration_number='MH04SECRET9988', name='Confidential Unit',
            vehicle_type=Vehicle.VehicleType.HEAVY_TRUCK, status=Vehicle.Status.AVAILABLE,
        )
        self.driver_a = Driver.objects.create(
            organization=self.org_a, branch=self.branch_a1,
            full_name='Private Driver Confidential', phone='9999888877',
            licence_number='MH04PRIVATELIC', licence_expiry=timezone.localdate() + timedelta(days=180),
        )

        self.site, _ = ensure_website_defaults(force=True)
        self.site.organization = self.org_a
        self.site.save(update_fields=['organization'])

    def test_all_public_pages_and_seo_routes_load_for_anonymous_visitors(self):
        first_service = WebsiteService.objects.filter(is_active=True).first()
        first_post = WebsiteBlogPost.objects.filter(status=WebsiteBlogPost.Status.PUBLISHED).first()

        routes = [
            reverse('website:home'),
            reverse('website:about'),
            reverse('website:services'),
            reverse('website:service_detail', args=[first_service.slug]),
            reverse('website:fleet'),
            reverse('website:why_choose_us'),
            reverse('website:request_quote'),
            reverse('website:track'),
            reverse('website:contact'),
            reverse('website:faqs'),
            reverse('website:privacy_policy'),
            reverse('website:terms'),
            reverse('website:blog_list'),
            reverse('website:blog_detail', args=[first_post.slug]),
            reverse('public_login'),
            reverse('public_register'),
            reverse('website:sitemap'),
            reverse('website:robots'),
        ]
        for url in routes:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, f'Expected 200 on public URL: {url}')

        self.assertEqual(reverse('dashboard:home'), '/dashboard/')
        self.assertContains(self.client.get(reverse('website:sitemap')), '<urlset')
        self.assertContains(self.client.get(reverse('website:robots')), 'Sitemap:')

    def test_public_fleet_never_exposes_private_vehicle_or_driver_records(self):
        resp = self.client.get(reverse('website:fleet'))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, 'MH04SECRET9988')
        self.assertNotContains(resp, 'Confidential Unit')
        self.assertNotContains(resp, 'Private Driver Confidential')
        self.assertNotContains(resp, 'MH04PRIVATELIC')

    def test_quote_request_validation_spam_duplicate_and_notification(self):
        tomorrow = (timezone.localdate() + timedelta(days=2)).isoformat()
        yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()

        # Invalid submission (past date & missing consent) rejected
        bad = self.client.post(reverse('website:request_quote'), {
            'customer_name': 'Bad Request',
            'email': 'invalid-email',
            'phone': '12',
            'pickup_location': 'Mumbai',
            'delivery_location': 'Pune',
            'goods_description': 'Steel',
            'approximate_weight': '-5',
            'expected_pickup_date': yesterday,
        })
        self.assertEqual(bad.status_code, 200)
        self.assertEqual(QuoteRequest.objects.count(), 0)

        # Honeypot spam rejected
        spam = self.client.post(reverse('website:request_quote'), {
            'website_url': 'https://spam-bot.example',
            'customer_name': 'Spammer',
            'email': 'spam@example.com',
            'phone': '9876543210',
            'pickup_location': 'Mumbai',
            'delivery_location': 'Pune',
            'goods_description': 'Spam',
            'approximate_weight': '5',
            'expected_pickup_date': tomorrow,
            'privacy_consent': 'on',
        })
        self.assertEqual(spam.status_code, 200)
        self.assertEqual(QuoteRequest.objects.count(), 0)

        # Valid submission succeeds, creates Pending Review quote (no auto Booking), emails customer & notifies staff
        mail.outbox.clear()
        payload = {
            'customer_name': 'Rohan Logistics',
            'company_name': 'Rohan Industries',
            'email': 'rohan@example.com',
            'phone': '+91 9822001122',
            'pickup_location': 'Bhiwandi Warehouse, Thane',
            'delivery_location': 'Chakan MIDC, Pune',
            'goods_description': 'Machinery Parts',
            'approximate_weight': '14.50',
            'weight_unit': 'Tons',
            'vehicle_type_preference': Vehicle.VehicleType.HEAVY_TRUCK,
            'expected_pickup_date': tomorrow,
            'additional_requirements': 'Need GPS-enabled truck',
            'privacy_consent': 'on',
        }
        r_ok = self.client.post(reverse('website:request_quote'), payload)
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(QuoteRequest.objects.count(), 1)
        self.assertEqual(Booking.objects.count(), 0)
        qr = QuoteRequest.objects.first()
        self.assertEqual(qr.status, QuoteRequest.Status.PENDING_REVIEW)
        self.assertTrue(qr.quote_reference.startswith('QT-'))
        self.assertTrue(Notification.objects.filter(recipient=self.admin_a, title__icontains=qr.quote_reference).exists())
        self.assertTrue(any('Quote Request Received' in m.subject for m in mail.outbox))

        # Identical duplicate submission within 5 minutes does not create a second quote
        self.client.post(reverse('website:request_quote'), payload)
        self.assertEqual(QuoteRequest.objects.count(), 1)

    def test_quote_and_inquiry_rate_limit_and_smtp_failure_safety(self):
        cache.clear()
        for i in range(6):
            self.client.post(reverse('website:contact'), {
                'name': f'Sender {i}',
                'email': f'sender{i}@example.com',
                'phone': '9876543210',
                'subject': f'Inquiry {i}',
                'message': 'Please send tariff card.',
            })
        self.assertEqual(ContactInquiry.objects.count(), 6)
        r_limit = self.client.post(reverse('website:contact'), {
            'name': 'Sender 7',
            'email': 'sender7@example.com',
            'phone': '9876543210',
            'subject': 'Over Limit',
            'message': 'Message',
        })
        self.assertEqual(r_limit.status_code, 429)

        # Even if SMTP crashes, contact submission saves and records FAILED DeliveryLog cleanly
        cache.clear()
        with patch('notifications.services.get_connection', side_effect=OSError('SMTP down')):
            r_fail_mail = self.client.post(reverse('website:contact'), {
                'name': 'SMTP Fallback Tester',
                'email': 'smtpfail@example.com',
                'phone': '9876543210',
                'subject': 'Need Freight Quote',
                'message': 'Checking fallback resilience.',
            })
        self.assertEqual(r_fail_mail.status_code, 200)
        self.assertTrue(ContactInquiry.objects.filter(email='smtpfail@example.com').exists())
        self.assertTrue(NotificationDeliveryLog.objects.filter(
            recipient_address='smtpfail@example.com',
            status=NotificationDeliveryLog.DeliveryStatus.FAILED,
        ).exists())

    def test_public_tracking_idor_protection_and_privacy(self):
        booking = Booking.objects.create(
            organization=self.org_a,
            branch=self.branch_a1,
            customer=self.customer_a,
            pickup_address='Mumbai Port',
            delivery_address='Nashik Warehouse',
            material_description='Industrial Valves',
            transport_charges=Decimal('18500.00'),
        )
        Trip.objects.create(
            organization=self.org_a,
            booking=booking,
            vehicle=self.vehicle_a,
            driver=self.driver_a,
            starting_location='Mumbai Port',
            destination='Nashik Warehouse',
            starting_km=25000,
            status=Trip.Status.IN_TRANSIT,
        )

        # Predictable sequential ID or Booking ID rejected for anonymous public visitors (anti-IDOR)
        r_id = self.client.get(f"{reverse('website:track')}?token={booking.pk}")
        self.assertEqual(r_id.status_code, 200)
        self.assertNotContains(r_id, 'Industrial Valves')

        r_bk = self.client.get(f"{reverse('website:track')}?token={booking.booking_id}")
        self.assertNotContains(r_bk, 'Industrial Valves')

        # Valid high-entropy tracking token displays permitted milestone info WITHOUT leaking private fields
        r_tok = self.client.get(f"{reverse('website:track')}?token={booking.tracking_token}")
        self.assertEqual(r_tok.status_code, 200)
        self.assertContains(r_tok, 'Industrial Valves')
        self.assertContains(r_tok, 'Mumbai Port')
        self.assertNotContains(r_tok, '18500')
        self.assertNotContains(r_tok, 'Private Driver Confidential')
        self.assertNotContains(r_tok, 'MH04SECRET9988')
        self.assertNotContains(r_tok, '9811122233')

    def test_customer_only_sees_own_quotes(self):
        tomorrow = timezone.localdate() + timedelta(days=2)
        QuoteRequest.objects.create(
            organization=self.org_a,
            user=self.cust_user_a,
            customer=self.customer_a,
            customer_name='Alpha Client',
            email='custa@example.com',
            phone='9811122233',
            pickup_location='Mumbai',
            delivery_location='Surat',
            goods_description='Confidential Cargo Alpha',
            approximate_weight=Decimal('5.00'),
            expected_pickup_date=tomorrow,
            privacy_consent=True,
        )
        self.client.force_login(self.cust_user_other)
        r = self.client.get(reverse('website:request_quote'))
        self.assertNotContains(r, 'Confidential Cargo Alpha')

    def test_website_admin_rbac_org_branch_isolation_and_atomic_conversion(self):
        tomorrow = timezone.localdate() + timedelta(days=3)
        q_branch1 = QuoteRequest.objects.create(
            organization=self.org_a,
            branch=self.branch_a1,
            customer_name='Mumbai Buyer',
            email='mumbuyer@example.com',
            phone='9811100011',
            pickup_location='Mumbai',
            delivery_location='Vapi',
            goods_description='Steel Coils',
            approximate_weight=Decimal('15.00'),
            expected_pickup_date=tomorrow,
            privacy_consent=True,
        )
        q_branch2 = QuoteRequest.objects.create(
            organization=self.org_a,
            branch=self.branch_a2,
            customer_name='Pune Secret Buyer',
            email='punbuyer@example.com',
            phone='9811100022',
            pickup_location='Pune',
            delivery_location='Satara',
            goods_description='Motors',
            approximate_weight=Decimal('8.00'),
            expected_pickup_date=tomorrow,
            privacy_consent=True,
        )
        q_org_b = QuoteRequest.objects.create(
            organization=self.org_b,
            customer_name='Org B Client',
            email='orgb@example.com',
            phone='9811100033',
            pickup_location='Bengaluru',
            delivery_location='Mysuru',
            goods_description='Textiles',
            approximate_weight=Decimal('4.00'),
            expected_pickup_date=tomorrow,
            privacy_consent=True,
        )

        # Unauthorized roles blocked
        self.client.force_login(self.cust_user_a)
        self.assertEqual(self.client.get(reverse('website:admin_dashboard')).status_code, 403)
        self.client.force_login(self.acc_a)
        self.assertEqual(self.client.get(reverse('website:admin_quote_list')).status_code, 403)
        self.client.force_login(self.tm_a)
        self.assertEqual(self.client.get(reverse('website:admin_dashboard')).status_code, 200)
        self.assertEqual(self.client.get(reverse('website:admin_settings')).status_code, 403)

        # Branch A1 admin isolated from Branch A2 and Org B
        self.client.force_login(self.branch_admin_a1)
        r_list = self.client.get(reverse('website:admin_quote_list'))
        self.assertContains(r_list, q_branch1.quote_reference)
        self.assertNotContains(r_list, q_branch2.quote_reference)
        self.assertNotContains(r_list, q_org_b.quote_reference)
        self.assertEqual(self.client.get(reverse('website:admin_quote_detail', args=[q_org_b.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('website:admin_quote_detail', args=[q_branch2.pk])).status_code, 404)

        # Staff prepares quote -> approves -> converts atomically to Booking -> duplicate conversion blocked
        self.client.force_login(self.admin_a)
        mail.outbox.clear()
        self.client.post(reverse('website:admin_quote_detail', args=[q_branch1.pk]), {
            'action': 'update_quote',
            'status': QuoteRequest.Status.APPROVED,
            'assigned_to': self.tm_a.pk,
            'proposed_price': '27500.00',
            'quote_notes': 'Inclusive of loading assistance',
            'internal_notes': 'Standard tariff',
            'notify_customer': 'on',
        })
        q_branch1.refresh_from_db()
        self.assertEqual(q_branch1.status, QuoteRequest.Status.APPROVED)
        self.assertEqual(q_branch1.proposed_price, Decimal('27500.00'))

        r_conv = self.client.post(reverse('website:admin_quote_detail', args=[q_branch1.pk]), {
            'action': 'convert_booking',
            'transport_charges': '27500.00',
            'branch_id': self.branch_a1.pk,
        })
        q_branch1.refresh_from_db()
        self.assertEqual(q_branch1.status, QuoteRequest.Status.CONVERTED)
        self.assertIsNotNone(q_branch1.converted_booking)
        self.assertRedirects(r_conv, reverse('bookings:detail', args=[q_branch1.converted_booking.pk]))
        self.assertEqual(Booking.objects.count(), 1)

        # Second conversion attempt does NOT create duplicate booking
        self.client.post(reverse('website:admin_quote_detail', args=[q_branch1.pk]), {
            'action': 'convert_booking',
            'transport_charges': '27500.00',
        })
        self.assertEqual(Booking.objects.count(), 1)

    def test_inquiry_reply_cms_crud_and_upload_validation(self):
        inq = ContactInquiry.objects.create(
            organization=self.org_a,
            branch=self.branch_a1,
            name='Inquiry Client',
            email='inqclient@example.com',
            phone='9811144455',
            subject='Enterprise Fleet Contract',
            message='Looking for monthly fleet contract.',
        )
        self.client.force_login(self.admin_a)
        r_det = self.client.get(reverse('website:admin_inquiry_detail', args=[inq.pk]))
        self.assertEqual(r_det.status_code, 200)
        inq.refresh_from_db()
        self.assertTrue(inq.is_read)

        mail.outbox.clear()
        self.client.post(reverse('website:admin_inquiry_detail', args=[inq.pk]), {
            'action': 'reply_email',
            'reply_subject': 'Re: Enterprise Fleet Contract',
            'reply_message': 'Thank you, let us schedule a tariff call.',
        })
        inq.refresh_from_db()
        self.assertEqual(inq.status, ContactInquiry.Status.RESOLVED)
        self.assertEqual(len(mail.outbox), 1)

        # Reject invalid executable file upload on Website Settings
        bad_file = SimpleUploadedFile('malware.exe', b'MZ...', content_type='application/octet-stream')
        r_set = self.client.post(reverse('website:admin_settings'), {
            'company_name': 'Smart-TMS Custom Name',
            'tagline': 'Trusted Fleet',
            'logo': bad_file,
        })
        self.assertRedirects(r_set, reverse('website:admin_settings'))
        self.site.refresh_from_db()
        self.assertFalse(bool(self.site.logo))

        # Admin can manage FAQs via Content Hub
        self.client.post(f"{reverse('website:admin_content_hub')}?tab=faqs", {
            'item_type': 'faq',
            'category': WebsiteFAQ.Category.PRICING,
            'question': 'Do you offer GST billing?',
            'answer': 'Yes, full GST and non-GST invoices are supported.',
            'display_order': '10',
            'is_featured': 'on',
            'is_active': 'on',
        })
        self.assertTrue(WebsiteFAQ.objects.filter(question='Do you offer GST billing?').exists())
