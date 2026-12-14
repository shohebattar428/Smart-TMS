import io
import re
from unittest.mock import patch
from django.core import mail
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import ActivityLog, User
from bookings.models import Booking
from config.storage import (
    SmartTMSCloudinaryStorage,
    build_cloudinary_public_id_and_format,
    get_signed_private_media_url,
    is_private_media_path,
)
from customers.models import Customer
from drivers.models import Driver
from organizations.models import Branch, Organization
from trips.models import Trip
from vehicles.models import Vehicle


class AuthenticationAndRBACTests(TestCase):
    def setUp(self):
        self.org_a = Organization.objects.create(
            name='Alpha Transport', code='ALPHA', phone='9999900001', address='Pune'
        )
        self.org_b = Organization.objects.create(
            name='Beta Logistics', code='BETA', phone='9999900002', address='Mumbai'
        )
        self.superadmin = User.objects.create_superuser(
            username='sa1', email='sa1@example.com', password='Password@123'
        )
        self.admin_a = User.objects.create_user(
            username='admin_a', password='Password@123', role=User.Role.ADMIN, organization=self.org_a
        )
        self.tm_a = User.objects.create_user(
            username='tm_a', password='Password@123', role=User.Role.TRANSPORT_MANAGER, organization=self.org_a
        )
        self.acc_a = User.objects.create_user(
            username='acc_a', password='Password@123', role=User.Role.ACCOUNTANT, organization=self.org_a
        )
        self.driver_u = User.objects.create_user(
            username='drv1', password='Password@123', role=User.Role.DRIVER, organization=self.org_a
        )
        self.cust_u = User.objects.create_user(
            username='cust1', password='Password@123', role=User.Role.CUSTOMER, organization=self.org_a
        )
        self.veh_b = Vehicle.objects.create(
            organization=self.org_b, registration_number='MH01BB9999', name='Beta Truck'
        )

    def test_login_and_logout_creates_activity_logs(self):
        resp = self.client.post(reverse('accounts:login'), {'username': 'admin_a', 'password': 'Password@123'})
        self.assertRedirects(resp, reverse('dashboard:home'))
        self.assertTrue(ActivityLog.objects.filter(user=self.admin_a, action=ActivityLog.Action.LOGIN).exists())

        resp = self.client.post(reverse('accounts:logout'))
        self.assertRedirects(resp, reverse('accounts:login'))
        self.assertTrue(ActivityLog.objects.filter(user=self.admin_a, action=ActivityLog.Action.LOGOUT).exists())

    def test_customer_registration_creates_customer_and_user(self):
        resp = self.client.post(reverse('accounts:register'), {
            'organization': self.org_a.pk,
            'full_name': 'Ravi Traders',
            'phone': '9876543210',
            'username': 'ravi_traders',
            'email': 'ravi@example.com',
            'address': 'Nashik',
            'password': 'Password@123',
            'confirm_password': 'Password@123',
        })
        self.assertRedirects(resp, reverse('accounts:login'))
        user = User.objects.get(username='ravi_traders')
        self.assertEqual(user.role, User.Role.CUSTOMER)
        self.assertEqual(user.customer_profile.name, 'Ravi Traders')

    def test_last_super_admin_cannot_be_deactivated_or_deleted(self):
        self.client.force_login(self.superadmin)
        # Cannot toggle inactive
        self.client.post(reverse('accounts:user_toggle_active', args=[self.superadmin.pk]))
        self.superadmin.refresh_from_db()
        self.assertTrue(self.superadmin.is_active)

        # Cannot demote or deactivate via edit
        self.client.post(reverse('accounts:user_edit', args=[self.superadmin.pk]), {
            'first_name': 'SA',
            'last_name': 'One',
            'email': 'sa1@example.com',
            'phone': '',
            'role': User.Role.ADMIN,
            'is_active': '',
        })
        self.superadmin.refresh_from_db()
        self.assertTrue(self.superadmin.is_active)
        self.assertTrue(self.superadmin.is_super_admin)

        # Cannot delete
        self.client.post(reverse('accounts:user_delete', args=[self.superadmin.pk]))
        self.assertTrue(User.objects.filter(pk=self.superadmin.pk).exists())

    def test_admin_cannot_modify_super_admin(self):
        self.client.force_login(self.admin_a)
        resp = self.client.get(reverse('accounts:user_edit', args=[self.superadmin.pk]))
        self.assertEqual(resp.status_code, 403)

    def test_role_based_access_enforcement(self):
        # Accountant cannot create vehicles
        self.client.force_login(self.acc_a)
        self.assertEqual(self.client.get(reverse('vehicles:create')).status_code, 403)
        self.assertEqual(self.client.get(reverse('finance:invoice_list')).status_code, 200)

        # Transport manager cannot access user management or system settings
        self.client.force_login(self.tm_a)
        self.assertEqual(self.client.get(reverse('accounts:user_list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('accounts:system_settings')).status_code, 403)

        # Driver & Customer cannot access staff dashboards
        self.client.force_login(self.driver_u)
        self.assertEqual(self.client.get(reverse('vehicles:list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('dashboard:driver_portal')).status_code, 200)

        self.client.force_login(self.cust_u)
        self.assertEqual(self.client.get(reverse('bookings:list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('dashboard:customer_portal')).status_code, 200)

    def test_organization_isolation_prevents_cross_org_access(self):
        self.client.force_login(self.admin_a)
        resp = self.client.get(reverse('vehicles:detail', args=[self.veh_b.pk]))
        self.assertEqual(resp.status_code, 404)
        resp_list = self.client.get(reverse('vehicles:list'))
        self.assertNotContains(resp_list, 'MH01BB9999')

    def test_login_blocks_open_redirect(self):
        resp = self.client.post(f"{reverse('accounts:login')}?next=//evil.example.com", {
            'username': 'admin_a',
            'password': 'Password@123',
        })
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp['Location'], reverse('dashboard:home'))

    def test_inactive_user_cannot_log_in_and_gets_deactivated_notice(self):
        inactive = User.objects.create_user(
            username='inactive_a', password='Password@123', role=User.Role.ACCOUNTANT,
            organization=self.org_a, is_active=False,
        )
        resp = self.client.post(reverse('accounts:login'), {
            'username': inactive.username,
            'password': 'Password@123',
        }, follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.wsgi_request.user.is_authenticated)
        self.assertContains(resp, 'deactivated')

    def test_seed_demo_data_idempotent_and_preserves_existing_records(self):
        out1 = io.StringIO()
        call_command(
            'seed_demo_data',
            password='TestDemoPassword@1',
            force_dev=True,
            no_credentials_file=True,
            stdout=out1,
        )
        self.assertIn('Created:', out1.getvalue())
        self.assertTrue(User.objects.filter(username='sa1', is_active=True, is_superuser=True).exists())
        self.assertTrue(Organization.objects.filter(code='ALPHA').exists())
        self.assertTrue(User.objects.filter(username='demo_admin_apex', organization__code='DEMO-APEX').exists())

        out2 = io.StringIO()
        call_command(
            'seed_demo_data',
            password='TestDemoPassword@1',
            force_dev=True,
            no_credentials_file=True,
            stdout=out2,
        )
        self.assertIn('Created: 0 | Reused existing:', out2.getvalue())

        out_sum = io.StringIO()
        call_command('seed_demo_data', summary=True, stdout=out_sum)
        self.assertIn('demo_cust_rel', out_sum.getvalue())


class DeploymentStorageAndMediaSecurityTests(TestCase):
    def setUp(self):
        self.org_a = Organization.objects.create(
            name='Alpha Fleet', code='ALPHAF', phone='9999900011', address='Pune'
        )
        self.org_b = Organization.objects.create(
            name='Beta Fleet', code='BETAF', phone='9999900012', address='Mumbai'
        )
        self.admin_a = User.objects.create_user(
            username='sec_admin_a', password='Password@123', role=User.Role.ADMIN, organization=self.org_a
        )
        self.drv_user_a = User.objects.create_user(
            username='sec_drv_a', password='Password@123', role=User.Role.DRIVER, organization=self.org_a
        )
        self.cust_user_a = User.objects.create_user(
            username='sec_cust_a', password='Password@123', role=User.Role.CUSTOMER, organization=self.org_a
        )
        self.driver_a = Driver.objects.create(
            organization=self.org_a,
            user=self.drv_user_a,
            full_name='Driver Alpha',
            phone='9800000001',
            licence_number='MH12SEC0001',
        )
        self.driver_a.licence_document.save('licence_test.pdf', ContentFile(b'%PDF-1.4 test'), save=True)
        self.veh_b = Vehicle.objects.create(
            organization=self.org_b, registration_number='MH02SEC9999', name='Beta Secure Truck'
        )
        self.veh_b.rc_document.save('rc_beta.pdf', ContentFile(b'%PDF-1.4 beta'), save=True)

    def tearDown(self):
        for ff in (self.driver_a.licence_document, self.veh_b.rc_document):
            if ff and ff.name:
                ff.delete(save=False)

    @override_settings(CLOUDINARY_FOLDER='smart-tms-test')
    def test_cloudinary_public_and_private_classification(self):
        self.assertFalse(is_private_media_path('website/hero/banner.jpg'))
        self.assertFalse(is_private_media_path('vehicles/images/truck.png'))
        self.assertFalse(is_private_media_path('profiles/avatar.webp'))
        self.assertTrue(is_private_media_path('drivers/licences/dl.pdf'))
        self.assertTrue(is_private_media_path('vehicles/docs/rc/rc.pdf'))
        self.assertTrue(is_private_media_path('finance/eway_bills/ewb.pdf'))
        self.assertTrue(is_private_media_path('trips/delivery_proofs/pod.png'))

        pub_id, fmt, rtype, dtype = build_cloudinary_public_id_and_format('website/hero/banner.jpg')
        self.assertEqual((pub_id, fmt, rtype, dtype), ('smart-tms-test/website/hero/banner', 'jpg', 'image', 'upload'))

        priv_id, pfmt, prtype, pdtype = build_cloudinary_public_id_and_format('drivers/licences/dl.pdf')
        self.assertEqual((priv_id, pfmt, prtype, pdtype), ('smart-tms-test/drivers/licences/dl.pdf', '', 'raw', 'authenticated'))

    @override_settings(
        CLOUDINARY_CLOUD_NAME='demo-cloud',
        CLOUDINARY_API_KEY='123456',
        CLOUDINARY_API_SECRET='secret-key-for-test',
        CLOUDINARY_FOLDER='smart-tms-test',
    )
    def test_signed_private_media_url_and_cloudinary_upload_mock(self):
        signed = get_signed_private_media_url('drivers/licences/dl.pdf', expires_seconds=120)
        self.assertIn('https://api.cloudinary.com/v1_1/demo-cloud/raw/download', signed)
        self.assertIn('type=authenticated', signed)
        self.assertIn('signature=', signed)
        self.assertIn('expires_at=', signed)

        storage = SmartTMSCloudinaryStorage()
        # Private path .url() must also use expiring signed download URL, never a direct public URL
        self.assertIn('api.cloudinary.com/v1_1/demo-cloud/raw/download', storage.url('drivers/licences/dl.pdf'))
        self.assertIn('expires_at=', storage.url('drivers/licences/dl.pdf'))
        # Public path .url() uses public CDN upload delivery
        pub_url = storage.url('website/hero/banner.jpg')
        self.assertIn('res.cloudinary.com/demo-cloud/image/upload/', pub_url)
        self.assertNotIn('type=authenticated', pub_url)

        with patch('config.storage.cloudinary.uploader.upload') as mock_upload:
            saved_name = storage._save('vehicles/docs/rc/rc.pdf', ContentFile(b'%PDF-1.4'))
            self.assertEqual(saved_name, 'vehicles/docs/rc/rc.pdf')
            _, kwargs = mock_upload.call_args
            self.assertEqual(kwargs['resource_type'], 'raw')
            self.assertEqual(kwargs['type'], 'authenticated')
            self.assertEqual(kwargs['public_id'], 'smart-tms-test/vehicles/docs/rc/rc.pdf')

    def test_secure_media_access_enforces_rbac_and_org_isolation(self):
        url_drv = reverse('secure_media', args=['driver', self.driver_a.pk, 'licence_document'])
        url_veh_b = reverse('secure_media', args=['vehicle', self.veh_b.pk, 'rc_document'])

        # Anonymous blocked
        self.assertEqual(self.client.get(url_drv).status_code, 302)

        # Cross-org admin blocked (404 IDOR protection)
        self.client.force_login(self.admin_a)
        self.assertEqual(self.client.get(url_veh_b).status_code, 404)
        resp_ok = self.client.get(url_drv)
        self.assertEqual(resp_ok.status_code, 200)

        # Customer denied driver documents
        self.client.force_login(self.cust_user_a)
        self.assertEqual(self.client.get(url_drv).status_code, 403)

        # Driver allowed own licence document, denied vehicle RC, denied other driver's doc
        other_drv_user = User.objects.create_user(
            username='sec_drv_other', password='Password@123', role=User.Role.DRIVER, organization=self.org_a
        )
        self.client.force_login(other_drv_user)
        self.assertEqual(self.client.get(url_drv).status_code, 404)

        self.client.force_login(self.drv_user_a)
        resp_drv = self.client.get(url_drv)
        self.assertEqual(resp_drv.status_code, 200)
        self.assertEqual(self.client.get(url_veh_b).status_code, 403)

        # Trip delivery proof ownership isolation between customers and drivers
        cust_a = Customer.objects.create(
            organization=self.org_a, user=self.cust_user_a, name='Cust A', mobile='9800000010', address='Pune'
        )
        cust_other_u = User.objects.create_user(
            username='sec_cust_other', password='Password@123', role=User.Role.CUSTOMER, organization=self.org_a
        )
        veh_a = Vehicle.objects.create(
            organization=self.org_a, registration_number='MH12SEC1001', name='Alpha Truck'
        )
        booking_a = Booking.objects.create(
            organization=self.org_a, customer=cust_a,
            pickup_address='Pune', delivery_address='Mumbai', material_description='Steel Coils',
        )
        trip_a = Trip.objects.create(
            organization=self.org_a, booking=booking_a, vehicle=veh_a, driver=self.driver_a,
            starting_location='Pune', destination='Mumbai', starting_km=100,
        )
        trip_a.delivery_proof.save('pod_test.png', ContentFile(b'PNGDATA'), save=True)
        self.addCleanup(lambda: trip_a.delivery_proof.delete(save=False))

        url_pod = reverse('secure_media', args=['trip', trip_a.pk, 'delivery_proof'])
        self.client.force_login(self.cust_user_a)
        self.assertEqual(self.client.get(url_pod).status_code, 200)
        self.client.force_login(cust_other_u)
        self.assertEqual(self.client.get(url_pod).status_code, 404)
        self.client.force_login(self.drv_user_a)
        self.assertEqual(self.client.get(url_pod).status_code, 200)
        self.client.force_login(other_drv_user)
        self.assertEqual(self.client.get(url_pod).status_code, 404)

    def test_hosted_demo_seeder_requires_confirmation_and_strong_password(self):
        with self.assertRaises(CommandError):
            call_command('seed_hosted_portfolio_demo', password='StrongDemoPassword@1')
        with self.assertRaises(CommandError):
            call_command('seed_hosted_portfolio_demo', confirm_hosted_demo=True, password='short')

    def test_healthz_endpoint_returns_ok_json(self):
        resp = self.client.get(reverse('healthz'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {'status': 'ok'})


class UserManagementListAndRBACTests(TestCase):
    def setUp(self):
        self.org_a = Organization.objects.create(
            name='Alpha Logistics', code='UALPHA', phone='9999900101', address='Pune'
        )
        self.org_b = Organization.objects.create(
            name='Beta Logistics', code='UBETA', phone='9999900102', address='Mumbai'
        )
        self.superadmin = User.objects.create_superuser(
            username='um_superadmin', email='um_sa@example.com', password='Password@123'
        )
        self.admin_a = User.objects.create_user(
            username='um_admin_a', password='Password@123', role=User.Role.ADMIN, organization=self.org_a
        )
        self.peer_admin_a = User.objects.create_user(
            username='um_peer_admin_a', password='Password@123', role=User.Role.ADMIN, organization=self.org_a
        )
        self.tm_a = User.objects.create_user(
            username='um_tm_a', password='Password@123', role=User.Role.TRANSPORT_MANAGER, organization=self.org_a
        )
        self.cust_a = User.objects.create_user(
            username='um_cust_a', password='Password@123', role=User.Role.CUSTOMER, organization=self.org_a, is_active=False
        )
        self.user_b = User.objects.create_user(
            username='um_user_b', password='Password@123', role=User.Role.CUSTOMER, organization=self.org_b
        )
        self.admin_unassigned = User.objects.create_user(
            username='um_admin_unassigned', password='Password@123', role=User.Role.ADMIN, organization=None
        )
        self.cust_unassigned = User.objects.create_user(
            username='um_cust_unassigned', password='Password@123', role=User.Role.CUSTOMER, organization=None
        )

    def test_super_admin_sees_all_users_with_counts_filters_and_pagination(self):
        # Add extra users to exercise pagination (> 15 per page)
        for i in range(12):
            User.objects.create_user(
                username=f'um_extra_{i:02d}',
                password='Password@123',
                role=User.Role.DRIVER,
                organization=self.org_a,
            )

        self.client.force_login(self.superadmin)
        resp_p1 = self.client.get(reverse('accounts:user_list'))
        self.assertEqual(resp_p1.status_code, 200)
        self.assertEqual(resp_p1.context['total_authorized_users'], 20)
        self.assertEqual(resp_p1.context['page_obj'].paginator.count, 20)
        self.assertEqual(len(resp_p1.context['page_obj']), 15)
        self.assertContains(resp_p1, '20 users')

        resp_p2 = self.client.get(reverse('accounts:user_list'), {'page': 2})
        self.assertEqual(resp_p2.status_code, 200)
        self.assertEqual(len(resp_p2.context['page_obj']), 5)

        # Search + status filter
        resp_inactive = self.client.get(reverse('accounts:user_list'), {'q': 'um_cust', 'status': 'inactive'})
        self.assertEqual(resp_inactive.context['page_obj'].paginator.count, 1)
        self.assertContains(resp_inactive, 'um_cust_a')
        self.assertContains(resp_inactive, '1 of 20 users')

    def test_org_admin_sees_all_org_non_superadmin_users_and_preserves_isolation(self):
        self.client.force_login(self.admin_a)
        resp = self.client.get(reverse('accounts:user_list'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['total_authorized_users'], 4)
        self.assertContains(resp, '4 users')

        # Sees all Org A non-superadmin users (self, peer admin, TM, customer)
        for uname in ('um_admin_a', 'um_peer_admin_a', 'um_tm_a', 'um_cust_a'):
            self.assertContains(resp, uname)

        # Never sees Super Admin, Org B, or unassigned users
        for hidden in ('um_superadmin', 'um_user_b', 'um_admin_unassigned', 'um_cust_unassigned'):
            self.assertNotContains(resp, hidden)

        # Super Admin option excluded from role filter dropdown for normal Admin
        role_keys = {r[0] for r in resp.context['role_choices']}
        self.assertNotIn(User.Role.SUPER_ADMIN, role_keys)

        # Peer Admin row must not render edit/delete URLs and remains protected at backend
        self.assertNotContains(resp, reverse('accounts:user_edit', args=[self.peer_admin_a.pk]))
        self.assertEqual(self.client.get(reverse('accounts:user_edit', args=[self.peer_admin_a.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse('accounts:user_edit', args=[self.superadmin.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('accounts:user_toggle_active', args=[self.superadmin.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('accounts:user_delete', args=[self.superadmin.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse('accounts:user_edit', args=[self.user_b.pk])).status_code, 403)

        # Role + status filters work within Org A scope
        resp_filtered = self.client.get(reverse('accounts:user_list'), {'role': User.Role.CUSTOMER, 'status': 'inactive'})
        self.assertEqual(resp_filtered.context['page_obj'].paginator.count, 1)
        self.assertContains(resp_filtered, 'um_cust_a')
        self.assertContains(resp_filtered, '1 of 4 users')

    def test_unassigned_admin_sees_and_manages_unassigned_users_without_breaching_superadmin_or_orgs(self):
        self.client.force_login(self.admin_unassigned)
        resp = self.client.get(reverse('accounts:user_list'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['total_authorized_users'], 2)
        self.assertContains(resp, 'um_admin_unassigned')
        self.assertContains(resp, 'um_cust_unassigned')
        self.assertNotContains(resp, 'um_superadmin')
        self.assertNotContains(resp, 'um_admin_a')
        self.assertNotContains(resp, 'um_user_b')

        # Unassigned Admin can manage unassigned customer, but still blocked from Super Admin and Org A/B users
        self.assertEqual(self.client.get(reverse('accounts:user_edit', args=[self.cust_unassigned.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('accounts:user_edit', args=[self.superadmin.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('accounts:user_toggle_active', args=[self.superadmin.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('accounts:user_delete', args=[self.superadmin.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse('accounts:user_edit', args=[self.tm_a.pk])).status_code, 403)


class CustomerAccountProvisioningAndPortalTests(TestCase):
    def setUp(self):
        self.org_a = Organization.objects.create(name='Cust Test Org A', code='CUSTORGA')
        self.branch_a = Branch.objects.create(organization=self.org_a, name='Cust Branch A', code='CBA')
        self.org_b = Organization.objects.create(name='Cust Test Org B', code='CUSTORGB')

        self.superadmin = User.objects.create_user(
            username='cp_superadmin',
            email='cp_superadmin@example.com',
            password='StrongPassword!123',
            role=User.Role.SUPER_ADMIN,
        )
        self.admin_a = User.objects.create_user(
            username='cp_admin_a',
            email='cp_admin_a@example.com',
            password='StrongPassword!123',
            role=User.Role.ADMIN,
            organization=self.org_a,
            branch=self.branch_a,
        )
        self.admin_unassigned = User.objects.create_user(
            username='cp_admin_unassigned',
            email='cp_admin_unassigned@example.com',
            password='StrongPassword!123',
            role=User.Role.ADMIN,
        )

        # Existing customer profile relationship to verify existing records continue working
        self.existing_user = User.objects.create_user(
            username='cp_existing_cust',
            email='cp_existing@example.com',
            password='StrongPassword!123',
            role=User.Role.CUSTOMER,
            organization=self.org_a,
            branch=self.branch_a,
            first_name='Existing',
            last_name='Client',
            phone='9876500000',
        )
        self.existing_customer = Customer.objects.create(
            organization=self.org_a,
            branch=self.branch_a,
            user=self.existing_user,
            name='Existing Client',
            contact_person='Existing Client',
            mobile='9876500000',
            email='cp_existing@example.com',
            address='Existing Yard',
            customer_type='Registered',
        )
        self.other_org_user = User.objects.create_user(
            username='cp_other_cust',
            email='cp_other@example.com',
            password='StrongPassword!123',
            role=User.Role.CUSTOMER,
            organization=self.org_b,
        )
        self.other_org_customer = Customer.objects.create(
            organization=self.org_b,
            user=self.other_org_user,
            name='Other Org Client',
            contact_person='Other Org Client',
            mobile='9876511111',
            email='cp_other@example.com',
            address='Other Yard',
            customer_type='Registered',
        )
        self.other_booking = Booking.objects.create(
            organization=self.org_b,
            customer=self.other_org_customer,
            pickup_address='City X',
            delivery_address='City Y',
            material_description='Confidential Freight',
        )

    def _assert_customer_login_and_portal_workflow(self, username, password, expected_org):
        self.client.logout()
        login_resp = self.client.post(
            reverse('accounts:login'),
            {'username': username, 'password': password},
            follow=True,
        )
        self.assertEqual(login_resp.status_code, 200)
        self.assertTrue(login_resp.wsgi_request.user.is_authenticated)
        self.assertEqual(login_resp.wsgi_request.user.username, username)

        user = User.objects.get(username=username)
        self.assertEqual(Customer.objects.filter(user=user).count(), 1)
        customer = Customer.objects.get(user=user)
        self.assertEqual(customer.organization, expected_org)

        portal_resp = self.client.get(reverse('dashboard:customer_portal'))
        self.assertEqual(portal_resp.status_code, 200)
        self.assertNotContains(portal_resp, 'Your account is not linked to a customer profile yet')

        bookings_resp = self.client.get(reverse('dashboard:customer_bookings_list'))
        self.assertEqual(bookings_resp.status_code, 200)

        create_resp = self.client.post(
            reverse('dashboard:customer_booking_create'),
            {
                'pickup_address': 'Warehouse Alpha',
                'delivery_address': 'Port Beta',
                'material_description': f'Shipment by {username}',
                'weight': '12.50',
                'weight_unit': 'Tons',
                'quantity': 4,
            },
            follow=True,
        )
        self.assertEqual(create_resp.status_code, 200)
        booking = Booking.objects.get(customer=customer, material_description=f'Shipment by {username}')
        self.assertEqual(booking.organization, expected_org)

        detail_resp = self.client.get(reverse('dashboard:customer_booking_detail', args=[booking.pk]))
        self.assertEqual(detail_resp.status_code, 200)

        # Isolation checks: cannot view another customer's booking/document or staff booking list
        self.assertEqual(
            self.client.get(reverse('dashboard:customer_booking_detail', args=[self.other_booking.pk])).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse('dashboard:customer_booking_document', args=[self.other_booking.pk])).status_code,
            404,
        )
        self.assertEqual(self.client.get(reverse('bookings:list')).status_code, 403)
        return booking

    def test_superadmin_created_customer_gets_profile_and_portal_access(self):
        self.client.force_login(self.superadmin)
        resp = self.client.post(
            reverse('accounts:user_create'),
            {
                'username': 'sa_created_cust',
                'email': 'sa_created_cust@example.com',
                'first_name': 'Rahul',
                'last_name': 'Patil',
                'phone': '9988776655',
                'role': User.Role.CUSTOMER,
                'password': 'CustPassword!123',
                'organization': self.org_a.pk,
                'branch': self.branch_a.pk,
                'is_active': 'on',
            },
        )
        self.assertEqual(resp.status_code, 302)
        user = User.objects.get(username='sa_created_cust')
        customer = Customer.objects.get(user=user)
        self.assertEqual(customer.organization, self.org_a)
        self.assertEqual(customer.branch, self.branch_a)
        self.assertEqual(customer.name, 'Rahul Patil')

        booking = self._assert_customer_login_and_portal_workflow(
            'sa_created_cust', 'CustPassword!123', self.org_a
        )
        self.assertEqual(booking.branch, self.branch_a)

    def test_normal_admin_created_customer_gets_profile_in_admin_org_and_portal_access(self):
        self.client.force_login(self.admin_a)
        resp = self.client.post(
            reverse('accounts:user_create'),
            {
                'username': 'admin_created_cust',
                'email': 'admin_created_cust@example.com',
                'first_name': 'Sneha',
                'last_name': 'Kulkarni',
                'phone': '',
                'role': User.Role.CUSTOMER,
                'password': 'CustPassword!123',
                'organization': self.org_b.pk,  # Must be overridden to admin_a's organization
                'is_active': 'on',
            },
        )
        self.assertEqual(resp.status_code, 302)
        user = User.objects.get(username='admin_created_cust')
        customer = Customer.objects.get(user=user)
        self.assertEqual(user.organization, self.org_a)
        self.assertEqual(customer.organization, self.org_a)
        self.assertEqual(customer.mobile, 'Pending')

        self._assert_customer_login_and_portal_workflow(
            'admin_created_cust', 'CustPassword!123', self.org_a
        )

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_self_registered_customer_flow_and_isolation(self):
        mail.outbox.clear()
        resp = self.client.post(
            reverse('accounts:register'),
            {
                'username': 'self_reg_cust',
                'email': 'self_reg_cust@example.com',
                'full_name': 'Amit Verma',
                'phone': '9123456789',
                'address': 'Plot 42, Industrial Area',
                'organization': self.org_a.pk,
                'password': 'CustPassword!123',
                'confirm_password': 'CustPassword!123',
            },
        )
        self.assertEqual(resp.status_code, 302)
        user = User.objects.get(username='self_reg_cust')
        self.assertEqual(Customer.objects.filter(user=user).count(), 1)
        customer = Customer.objects.get(user=user)
        self.assertEqual(customer.organization, self.org_a)

        self.assertEqual(len(mail.outbox), 2)
        otp_match = re.search(r'\b(\d{6})\b', mail.outbox[1].body)
        self.assertIsNotNone(otp_match)
        verify_resp = self.client.post(
            reverse('accounts:verify_email'),
            {'otp_code': otp_match.group(1)},
        )
        self.assertEqual(verify_resp.status_code, 302)
        user.refresh_from_db()
        self.assertTrue(user.email_verified)

        self._assert_customer_login_and_portal_workflow(
            'self_reg_cust', 'CustPassword!123', self.org_a
        )

    def test_missing_org_or_profile_failure_leaves_no_orphan_customer_user(self):
        # Unassigned admin has no organization -> cannot create a Customer without an org
        self.client.force_login(self.admin_unassigned)
        resp_missing_org = self.client.post(
            reverse('accounts:user_create'),
            {
                'username': 'orphan_cust_1',
                'email': 'orphan1@example.com',
                'role': User.Role.CUSTOMER,
                'password': 'CustPassword!123',
                'is_active': 'on',
            },
        )
        self.assertEqual(resp_missing_org.status_code, 200)
        self.assertFalse(User.objects.filter(username='orphan_cust_1').exists())

        # Simulated failure inside profile creation must roll back the User record atomically
        self.client.force_login(self.superadmin)
        with patch('accounts.views._ensure_customer_profile_for_user', side_effect=RuntimeError('Profile write failed')):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    reverse('accounts:user_create'),
                    {
                        'username': 'orphan_cust_2',
                        'email': 'orphan2@example.com',
                        'role': User.Role.CUSTOMER,
                        'password': 'CustPassword!123',
                        'organization': self.org_a.pk,
                        'is_active': 'on',
                    },
                )
        self.assertFalse(User.objects.filter(username='orphan_cust_2').exists())

    def test_existing_customer_and_role_edit_prevent_duplicates_and_keep_access(self):
        # Existing customer still logs in and accesses portal without duplicate creation
        existing_booking = self._assert_customer_login_and_portal_workflow(
            'cp_existing_cust', 'StrongPassword!123', self.org_a
        )
        self.assertIsNotNone(existing_booking)

        # Editing existing customer user must NOT create a second Customer profile
        self.client.force_login(self.superadmin)
        edit_resp = self.client.post(
            reverse('accounts:user_edit', args=[self.existing_user.pk]),
            {
                'first_name': 'Existing',
                'last_name': 'Updated',
                'email': 'cp_existing@example.com',
                'phone': '9876500000',
                'role': User.Role.CUSTOMER,
                'organization': self.org_a.pk,
                'branch': self.branch_a.pk,
                'is_active': 'on',
            },
        )
        self.assertEqual(edit_resp.status_code, 302)
        self.assertEqual(Customer.objects.filter(user=self.existing_user).count(), 1)
        self.assertEqual(Customer.objects.get(user=self.existing_user).pk, self.existing_customer.pk)

        # Promoting an unassigned staff user to CUSTOMER without an organization must fail safely
        staff_user = User.objects.create_user(
            username='cp_staff_Promote',
            email='cp_staff@example.com',
            password='StrongPassword!123',
            role=User.Role.TRANSPORT_MANAGER,
        )
        promote_fail_resp = self.client.post(
            reverse('accounts:user_edit', args=[staff_user.pk]),
            {
                'first_name': 'Staff',
                'last_name': 'User',
                'email': 'cp_staff@example.com',
                'phone': '9000000001',
                'role': User.Role.CUSTOMER,
                'is_active': 'on',
            },
        )
        self.assertEqual(promote_fail_resp.status_code, 302)
        self.assertEqual(promote_fail_resp.url, reverse('accounts:user_edit', args=[staff_user.pk]))
        staff_user.refresh_from_db()
        self.assertEqual(staff_user.role, User.Role.TRANSPORT_MANAGER)
        self.assertFalse(Customer.objects.filter(user=staff_user).exists())
