import io
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from accounts.models import ActivityLog, User
from organizations.models import Branch, Organization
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
