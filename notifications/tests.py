import io
import json
import re
import urllib.error
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import ActivityLog, OTPVerification, User
from accounts.otp_service import issue_otp, verify_otp
from customers.models import Customer
from notifications.models import Notification, NotificationDeliveryLog, NotificationPreference
from notifications.services import (
    is_smtp_configured,
    notify_user,
    send_email_reliable,
    send_sms_reliable,
    send_whatsapp_reliable,
)
from organizations.models import Branch, Organization


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    OTP_RESEND_COOLDOWN_SECONDS=60,
    OTP_RATE_LIMIT_PER_HOUR=5,
    OTP_MAX_ATTEMPTS=3,
    OTP_EXPIRY_MINUTES=5,
    SMS_PROVIDER='',
    WHATSAPP_API_URL='',
)
class OTPAndCommunicationTests(TestCase):
    def setUp(self):
        self.org_a = Organization.objects.create(name='Alpha Logistics', code='ALP_N', email='alpha@example.com')
        self.org_b = Organization.objects.create(name='Beta Freight', code='BET_N', email='beta@example.com')

        self.super_admin = User.objects.create_user(
            username='su_notif',
            email='su_notif@example.com',
            password='Password@123',
            role=User.Role.SUPER_ADMIN,
            organization=self.org_a,
        )
        self.admin_a = User.objects.create_user(
            username='adm_a_notif',
            email='adm_a@example.com',
            password='Password@123',
            role=User.Role.ADMIN,
            organization=self.org_a,
        )
        self.admin_b = User.objects.create_user(
            username='adm_b_notif',
            email='adm_b@example.com',
            password='Password@123',
            role=User.Role.ADMIN,
            organization=self.org_b,
        )
        self.cust_user = User.objects.create_user(
            username='cust_notif',
            email='cust_notif@example.com',
            phone='+919876543210',
            password='Password@123',
            role=User.Role.CUSTOMER,
            organization=self.org_a,
        )
        self.customer = Customer.objects.create(
            organization=self.org_a,
            user=self.cust_user,
            name='Notif Customer',
            mobile='+919876543210',
            email='cust_notif@example.com',
        )

    def _extract_last_otp(self):
        self.assertTrue(len(mail.outbox) > 0)
        body = mail.outbox[-1].body
        match = re.search(r'\b(\d{6})\b', body)
        self.assertIsNotNone(match, f'Expected 6-digit OTP in email body: {body}')
        return match.group(1)

    def test_otp_hashed_storage_single_use_and_reuse_rejected(self):
        mail.outbox.clear()
        ok, _, otp_obj = issue_otp(
            destination=self.cust_user.email,
            purpose=OTPVerification.Purpose.EMAIL_VERIFICATION,
            user=self.cust_user,
        )
        self.assertTrue(ok)
        code = self._extract_last_otp()

        # Plaintext OTP must never be stored in otp_hash or NotificationDeliveryLog
        self.assertNotEqual(otp_obj.otp_hash, code)
        self.assertNotIn(code, otp_obj.otp_hash)
        log = NotificationDeliveryLog.objects.filter(recipient=self.cust_user).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.status, NotificationDeliveryLog.DeliveryStatus.SENT)
        self.assertNotIn(code, log.subject)

        # Valid verification succeeds
        ok_v, _, _ = verify_otp(
            destination=self.cust_user.email,
            purpose=OTPVerification.Purpose.EMAIL_VERIFICATION,
            code=code,
        )
        self.assertTrue(ok_v)

        # Reusing the same OTP must fail
        ok_reuse, msg_reuse, _ = verify_otp(
            destination=self.cust_user.email,
            purpose=OTPVerification.Purpose.EMAIL_VERIFICATION,
            code=code,
        )
        self.assertFalse(ok_reuse)
        self.assertIn('no active', msg_reuse.lower())

    def test_otp_expiry_attempt_lockout_and_cooldown(self):
        mail.outbox.clear()
        ok, _, otp_obj = issue_otp(
            destination=self.cust_user.email,
            purpose=OTPVerification.Purpose.PASSWORD_RESET,
            user=self.cust_user,
        )
        self.assertTrue(ok)

        # Cooldown blocks immediate second OTP unless bypassed
        ok_cd, msg_cd, _ = issue_otp(
            destination=self.cust_user.email,
            purpose=OTPVerification.Purpose.PASSWORD_RESET,
            user=self.cust_user,
        )
        self.assertFalse(ok_cd)
        self.assertIn('wait', msg_cd.lower())

        # Exhaust attempts (max_attempts = 3)
        for _ in range(3):
            ok_bad, _, _ = verify_otp(
                destination=self.cust_user.email,
                purpose=OTPVerification.Purpose.PASSWORD_RESET,
                code='000000',
            )
            self.assertFalse(ok_bad)

        otp_obj.refresh_from_db()
        self.assertTrue(otp_obj.is_invalidated)

        # Issue fresh OTP bypassing cooldown -> invalidates previous and tests expiry
        ok2, _, otp_obj2 = issue_otp(
            destination=self.cust_user.email,
            purpose=OTPVerification.Purpose.PASSWORD_RESET,
            user=self.cust_user,
            bypass_cooldown=True,
        )
        self.assertTrue(ok2)
        code2 = self._extract_last_otp()

        otp_obj2.expires_at = timezone.now() - timedelta(minutes=1)
        otp_obj2.save(update_fields=['expires_at'])
        ok_exp, msg_exp, _ = verify_otp(
            destination=self.cust_user.email,
            purpose=OTPVerification.Purpose.PASSWORD_RESET,
            code=code2,
        )
        self.assertFalse(ok_exp)
        self.assertIn('expired', msg_exp.lower())

    def test_hourly_rate_limit(self):
        for i in range(5):
            ok, _, _ = issue_otp(
                destination=self.cust_user.email,
                purpose=OTPVerification.Purpose.SENSITIVE_ACTION,
                user=self.cust_user,
                bypass_cooldown=True,
            )
            self.assertTrue(ok)
        ok_over, msg_over, _ = issue_otp(
            destination=self.cust_user.email,
            purpose=OTPVerification.Purpose.SENSITIVE_ACTION,
            user=self.cust_user,
            bypass_cooldown=True,
        )
        self.assertFalse(ok_over)
        self.assertIn('too many', msg_over.lower())

    def test_registration_sends_welcome_and_verifies_email_via_otp(self):
        mail.outbox.clear()
        resp = self.client.post(reverse('accounts:register'), {
            'username': 'new_verified_cust',
            'full_name': 'New Verified Customer',
            'email': 'newverified@example.com',
            'phone': '+919988776655',
            'password': 'StrongPassword@99',
            'confirm_password': 'StrongPassword@99',
            'organization': self.org_a.pk,
        })
        self.assertRedirects(resp, reverse('accounts:login'))
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn('Welcome to Smart-TMS', mail.outbox[0].subject)
        self.assertIn('Email Address Verification OTP', mail.outbox[1].subject)
        code = self._extract_last_otp()

        user = User.objects.get(username='new_verified_cust')
        self.assertFalse(user.email_verified)

        v_resp = self.client.post(reverse('accounts:verify_email'), {
            'action': 'verify',
            'email': 'newverified@example.com',
            'otp_code': code,
        })
        self.assertRedirects(v_resp, reverse('accounts:login'))
        user.refresh_from_db()
        self.assertTrue(user.email_verified)

    def test_forgot_password_otp_recovery_and_anti_enumeration(self):
        mail.outbox.clear()
        # Unknown email gives same redirect & sends zero mail (no user enumeration)
        r_unknown = self.client.post(reverse('accounts:password_reset'), {'email': 'nobody@example.com'})
        self.assertRedirects(r_unknown, reverse('accounts:password_reset_verify'))
        self.assertEqual(len(mail.outbox), 0)

        # Known email triggers reset OTP
        r_req = self.client.post(reverse('accounts:password_reset'), {'email': self.cust_user.email})
        self.assertRedirects(r_req, reverse('accounts:password_reset_verify'))
        self.assertEqual(len(mail.outbox), 1)
        code = self._extract_last_otp()

        r_ver = self.client.post(reverse('accounts:password_reset_verify'), {'otp_code': code})
        self.assertRedirects(r_ver, reverse('accounts:password_reset_set_new'))

        r_set = self.client.post(reverse('accounts:password_reset_set_new'), {
            'new_password1': 'NewSecurePass@2026',
            'new_password2': 'NewSecurePass@2026',
        })
        self.assertRedirects(r_set, reverse('accounts:login'))

        # Confirmation email sent
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn('Password Reset Completed', mail.outbox[-1].subject)

        # New password authenticates cleanly
        self.cust_user.refresh_from_db()
        self.assertTrue(self.cust_user.check_password('NewSecurePass@2026'))

    def test_two_factor_login_otp_flow(self):
        # Unverified email cannot enable 2FA via profile
        self.client.force_login(self.cust_user)
        self.client.post(reverse('accounts:profile'), {
            'first_name': 'Notif',
            'last_name': 'Customer',
            'email': self.cust_user.email,
            'phone': self.cust_user.phone,
            'two_factor_enabled': 'on',
        })
        self.cust_user.refresh_from_db()
        self.assertFalse(self.cust_user.two_factor_enabled)

        # Once email is verified, user can enable 2FA and sign in with OTP
        self.cust_user.email_verified = True
        self.cust_user.save(update_fields=['email_verified'])
        self.client.post(reverse('accounts:profile'), {
            'first_name': 'Notif',
            'last_name': 'Customer',
            'email': self.cust_user.email,
            'phone': self.cust_user.phone,
            'two_factor_enabled': 'on',
        })
        self.cust_user.refresh_from_db()
        self.assertTrue(self.cust_user.two_factor_enabled)

        self.client.logout()
        mail.outbox.clear()

        resp = self.client.post(reverse('accounts:login'), {
            'username': self.cust_user.username,
            'password': 'Password@123',
        })
        self.assertRedirects(resp, reverse('accounts:login_otp'))
        self.assertEqual(len(mail.outbox), 1)
        code = self._extract_last_otp()

        resp2 = self.client.post(reverse('accounts:login_otp'), {'otp_code': code})
        self.assertRedirects(resp2, reverse('dashboard:customer_portal'))

        # Changing email resets email_verified and disables 2FA until re-verified
        self.client.post(reverse('accounts:profile'), {
            'first_name': 'Notif',
            'last_name': 'Customer',
            'email': 'changed_cust@example.com',
            'phone': self.cust_user.phone,
            'two_factor_enabled': 'on',
        })
        self.cust_user.refresh_from_db()
        self.assertFalse(self.cust_user.email_verified)
        self.assertFalse(self.cust_user.two_factor_enabled)

    def test_notification_preferences_and_critical_security_bypass(self):
        NotificationPreference.objects.create(
            user=self.cust_user,
            email_enabled=False,
            booking_updates=False,
        )
        mail.outbox.clear()
        # Non-critical booking email is skipped by preference
        notify_user(
            self.cust_user,
            'Booking Promo',
            'Your booking summary.',
            category=Notification.Category.BOOKING,
            organization=self.org_a,
            send_email=True,
            is_critical=False,
        )
        self.assertEqual(len(mail.outbox), 0)
        skipped_log = NotificationDeliveryLog.objects.filter(
            recipient=self.cust_user,
            status=NotificationDeliveryLog.DeliveryStatus.SKIPPED,
        ).first()
        self.assertIsNotNone(skipped_log)

        # Critical security email bypasses opt-out
        ok, _ = send_email_reliable(
            to_email=self.cust_user.email,
            subject='Critical Security Alert',
            template_name='password_changed',
            context={'recipient_name': self.cust_user.username},
            recipient=self.cust_user,
            organization=self.org_a,
            is_critical=True,
        )
        self.assertTrue(ok)
        self.assertEqual(len(mail.outbox), 1)

    def test_smtp_failure_never_crashes_workflow_and_logs_error(self):
        with patch('notifications.services.get_connection', side_effect=OSError('SMTP connection refused')):
            notif = notify_user(
                self.cust_user,
                'Booking Created: BK-TEST',
                'Your booking is recorded.',
                category=Notification.Category.BOOKING,
                organization=self.org_a,
                send_email=True,
            )
        self.assertIsNotNone(notif)
        self.assertEqual(notif.dispatch_status, 'failed')
        self.assertIsNone(notif.delivered_at)
        self.assertIn('SMTP connection refused', notif.error_message)
        fail_log = NotificationDeliveryLog.objects.filter(
            notification=notif,
            status=NotificationDeliveryLog.DeliveryStatus.FAILED,
        ).first()
        self.assertIsNotNone(fail_log)

    def test_sms_and_whatsapp_never_pretend_sent_when_unconfigured(self):
        ok_sms, msg_sms = send_sms_reliable(to_phone='+919876543210', message_text='Test SMS', recipient=self.cust_user)
        ok_wa, msg_wa = send_whatsapp_reliable(to_phone='+919876543210', message_text='Test WA', recipient=self.cust_user)
        self.assertFalse(ok_sms)
        self.assertFalse(ok_wa)
        self.assertIn('disabled', msg_sms.lower())
        self.assertIn('disabled', msg_wa.lower())
        self.assertEqual(
            NotificationDeliveryLog.objects.filter(status=NotificationDeliveryLog.DeliveryStatus.DISABLED).count(),
            2,
        )

    def test_in_app_notifications_and_admin_monitor_rbac_isolation(self):
        n = notify_user(self.cust_user, 'Invoice Ready', 'Invoice ready to review.', category=Notification.Category.PAYMENT, organization=self.org_a)
        log_b = NotificationDeliveryLog.objects.create(
            organization=self.org_b,
            recipient=self.admin_b,
            recipient_address=self.admin_b.email,
            channel=Notification.Channel.EMAIL,
            subject='Beta Confidential Delivery',
            status=NotificationDeliveryLog.DeliveryStatus.SENT,
        )
        log_a = NotificationDeliveryLog.objects.create(
            organization=self.org_a,
            recipient=self.admin_a,
            recipient_address=self.admin_a.email,
            channel=Notification.Channel.EMAIL,
            subject='Alpha Delivery Notice',
            status=NotificationDeliveryLog.DeliveryStatus.SENT,
        )

        # Customer marks own notification read & deletes it, but cannot access admin monitor
        self.client.force_login(self.cust_user)
        r_mon = self.client.get(reverse('notifications:admin_monitor'))
        self.assertEqual(r_mon.status_code, 403)

        r_read = self.client.post(reverse('notifications:mark_read', args=[n.pk]), HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r_read.status_code, 200)
        n.refresh_from_db()
        self.assertTrue(n.is_read)
        self.assertIsNotNone(n.read_at)

        r_del = self.client.post(reverse('notifications:delete', args=[n.pk]))
        self.assertRedirects(r_del, reverse('notifications:list'))
        self.assertFalse(Notification.objects.filter(pk=n.pk).exists())

        # Admin A cannot see Org B's delivery log
        self.client.force_login(self.admin_a)
        r_adm = self.client.get(reverse('notifications:admin_monitor'))
        self.assertEqual(r_adm.status_code, 200)
        self.assertContains(r_adm, log_a.subject)
        self.assertNotContains(r_adm, log_b.subject)

    def test_unverified_self_registered_user_blocked_until_otp_verified(self):
        mail.outbox.clear()
        self.client.post(reverse('accounts:register'), {
            'username': 'unverified_portal',
            'full_name': 'Unverified Portal User',
            'email': 'unverified_portal@example.com',
            'phone': '+919111222333',
            'password': 'StrongPassword@99',
            'confirm_password': 'StrongPassword@99',
            'organization': self.org_a.pk,
        })
        code = self._extract_last_otp()

        # Login before email verification redirects cleanly to OTP verify page and leaves user anonymous
        r_login = self.client.post(reverse('accounts:login'), {
            'username': 'unverified_portal',
            'password': 'StrongPassword@99',
        })
        self.assertRedirects(r_login, reverse('accounts:verify_email'))
        self.assertNotIn('_auth_user_id', self.client.session)

        # Even if session is force-logged, sensitive booking/checkout endpoints block unverified self-registered customer
        user = User.objects.get(username='unverified_portal')
        self.client.force_login(user)
        r_bk = self.client.post(reverse('dashboard:customer_booking_create'), {
            'pickup_address': 'Mumbai',
            'delivery_address': 'Pune',
            'material_description': 'Steel',
        })
        self.assertRedirects(r_bk, reverse('accounts:verify_email'))
        r_rzp = self.client.post(reverse('finance:razorpay_create_order'), {'target_type': 'booking', 'target_id': '1'})
        self.assertEqual(r_rzp.status_code, 403)

        # Verify OTP -> now user can log in and reach customer portal
        self.client.logout()
        self.client.post(reverse('accounts:verify_email'), {
            'action': 'verify',
            'email': 'unverified_portal@example.com',
            'otp_code': code,
        })
        r_login_ok = self.client.post(reverse('accounts:login'), {
            'username': 'unverified_portal',
            'password': 'StrongPassword@99',
        })
        self.assertRedirects(r_login_ok, reverse('dashboard:customer_portal'))

    def test_password_reset_cannot_bypass_otp_and_session_is_single_use(self):
        # Directly hitting set-new without OTP redirects back to password_reset
        r_direct = self.client.get(reverse('accounts:password_reset_set_new'))
        self.assertRedirects(r_direct, reverse('accounts:password_reset'))

        # Forged session without valid used OTP record is rejected
        sess = self.client.session
        sess['reset_otp_verified_user_id'] = self.cust_user.pk
        sess['reset_otp_verified_id'] = 999999
        sess['reset_otp_verified_at'] = timezone.now().timestamp()
        sess.save()
        r_forged = self.client.post(reverse('accounts:password_reset_set_new'), {
            'new_password1': 'HackedPass@2026',
            'new_password2': 'HackedPass@2026',
        })
        self.assertRedirects(r_forged, reverse('accounts:password_reset'))
        self.cust_user.refresh_from_db()
        self.assertFalse(self.cust_user.check_password('HackedPass@2026'))

    def test_cross_user_notification_privacy_and_branch_monitor_isolation(self):
        branch_1 = Branch.objects.create(organization=self.org_a, name='Mumbai Branch', code='MUM-N')
        branch_2 = Branch.objects.create(organization=self.org_a, name='Pune Branch', code='PUN-N')
        branch_admin = User.objects.create_user(
            username='adm_branch1',
            email='adm_b1@example.com',
            password='Password@123',
            role=User.Role.ADMIN,
            organization=self.org_a,
            branch=branch_1,
        )
        other_user = User.objects.create_user(
            username='other_cust',
            email='other@example.com',
            password='Password@123',
            role=User.Role.CUSTOMER,
            organization=self.org_a,
        )

        # User B cannot see, mark read, or dismiss User A's notification
        notif_a = notify_user(self.cust_user, 'Private Alert A', 'Only for cust A', organization=self.org_a)
        self.client.force_login(other_user)
        self.assertNotContains(self.client.get(reverse('notifications:list')), 'Private Alert A')
        self.assertEqual(self.client.post(reverse('notifications:mark_read', args=[notif_a.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('notifications:delete', args=[notif_a.pk])).status_code, 404)
        self.assertTrue(Notification.objects.filter(pk=notif_a.pk).exists())

        # Branch-scoped admin sees Branch 1 logs only, never Branch 2 logs or Org B logs
        log_b1 = NotificationDeliveryLog.objects.create(
            organization=self.org_a,
            branch=branch_1,
            recipient=branch_admin,
            recipient_address='b1@example.com',
            channel=Notification.Channel.EMAIL,
            subject='Branch 1 Dispatch Alert',
            status=NotificationDeliveryLog.DeliveryStatus.SENT,
        )
        log_b2 = NotificationDeliveryLog.objects.create(
            organization=self.org_a,
            branch=branch_2,
            recipient=self.admin_a,
            recipient_address='b2@example.com',
            channel=Notification.Channel.EMAIL,
            subject='Branch 2 Confidential Alert',
            status=NotificationDeliveryLog.DeliveryStatus.SENT,
        )
        self.client.force_login(branch_admin)
        r_mon = self.client.get(reverse('notifications:admin_monitor'))
        self.assertEqual(r_mon.status_code, 200)
        self.assertContains(r_mon, log_b1.subject)
        self.assertNotContains(r_mon, log_b2.subject)

    def test_all_roles_login_optional_2fa_and_password_recovery(self):
        role_specs = [
            (User.Role.SUPER_ADMIN, reverse('dashboard:home')),
            (User.Role.ADMIN, reverse('dashboard:home')),
            (User.Role.TRANSPORT_MANAGER, reverse('dashboard:home')),
            (User.Role.ACCOUNTANT, reverse('dashboard:home')),
            (User.Role.DRIVER, reverse('dashboard:driver_portal')),
            (User.Role.CUSTOMER, reverse('dashboard:customer_portal')),
        ]
        for idx, (role_code, expected_url) in enumerate(role_specs, start=1):
            uname = f'role_test_{role_code}'
            uemail = f'{uname}@example.com'
            u = User.objects.create_user(
                username=uname,
                email=uemail,
                password='RolePass@123',
                role=role_code,
                organization=self.org_a,
                email_verified=True,
                two_factor_enabled=True,
            )
            # 1. Login with 2FA OTP enabled
            mail.outbox.clear()
            r_in = self.client.post(reverse('accounts:login'), {'username': uname, 'password': 'RolePass@123'})
            self.assertRedirects(r_in, reverse('accounts:login_otp'))
            otp_login = self._extract_last_otp()
            r_2fa = self.client.post(reverse('accounts:login_otp'), {'otp_code': otp_login})
            self.assertRedirects(r_2fa, expected_url)
            self.client.logout()

            # 2. OTP Password Recovery
            mail.outbox.clear()
            self.client.post(reverse('accounts:password_reset'), {'email': uemail})
            otp_reset = self._extract_last_otp()
            r_ver = self.client.post(reverse('accounts:password_reset_verify'), {'otp_code': otp_reset})
            self.assertRedirects(r_ver, reverse('accounts:password_reset_set_new'))
            new_pw = f'FleetSecure!2026#{idx}'
            r_set = self.client.post(reverse('accounts:password_reset_set_new'), {
                'new_password1': new_pw,
                'new_password2': new_pw,
            })
            self.assertRedirects(r_set, reverse('accounts:login'))
            u.refresh_from_db()
            self.assertTrue(u.check_password(new_pw))

    @override_settings(EMAIL_HOST_PASSWORD='secret_test_smtp_password', RAZORPAY_KEY_SECRET='secret_rzp_key')
    def test_no_plaintext_otp_or_secrets_in_logs_and_templates(self):
        mail.outbox.clear()
        ok, _, otp_obj = issue_otp(
            destination=self.cust_user.email,
            purpose=OTPVerification.Purpose.EMAIL_VERIFICATION,
            user=self.cust_user,
            bypass_cooldown=True,
        )
        self.assertTrue(ok)
        code = self._extract_last_otp()

        # Check database tables never persist plaintext OTP
        self.assertNotIn(code, otp_obj.otp_hash)
        for log in NotificationDeliveryLog.objects.all():
            self.assertNotIn(code, log.subject)
            self.assertNotIn(code, log.error_message)
        for act in ActivityLog.objects.all():
            self.assertNotIn(code, act.description)

        # Super Admin settings & delivery monitor never expose EMAIL_HOST_PASSWORD or RAZORPAY_KEY_SECRET
        self.client.force_login(self.super_admin)
        for url_name in ('accounts:system_settings', 'notifications:admin_monitor'):
            resp = self.client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 200)
            self.assertNotContains(resp, 'secret_test_smtp_password')
            self.assertNotContains(resp, 'secret_rzp_key')
            self.assertNotContains(resp, code)


class BrevoAPIEmailBackendTests(TestCase):
    def setUp(self):
        self.super_admin = User.objects.create_superuser(
            username='sa_brevo', email='sa_brevo@example.com', password='Password@123'
        )

    @override_settings(
        EMAIL_BACKEND='notifications.email_backends.BrevoAPIEmailBackend',
        BREVO_API_KEY='xkeysib-test-secret-do-not-leak',
        BREVO_API_URL='https://api.brevo.com/v3/smtp/email',
        DEFAULT_FROM_EMAIL='Smart-TMS <sender@example.com>',
        EMAIL_TIMEOUT=10,
    )
    def test_brevo_backend_dispatches_password_reset_otp_over_https(self):
        mock_resp = MagicMock()
        mock_resp.status = 201
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False

        captured = {}

        def _fake_urlopen(req, timeout=None):
            captured['url'] = req.full_url
            captured['headers'] = dict(req.header_items())
            captured['timeout'] = timeout
            captured['body'] = json.loads(req.data.decode('utf-8'))
            return mock_resp

        with patch('notifications.email_backends.urllib.request.urlopen', side_effect=_fake_urlopen):
            resp = self.client.post(reverse('accounts:password_reset'), {'email': 'sa_brevo@example.com'})

        self.assertRedirects(resp, reverse('accounts:password_reset_verify'))
        self.assertEqual(captured['url'], 'https://api.brevo.com/v3/smtp/email')
        self.assertEqual(captured['timeout'], 10)
        self.assertEqual(captured['headers'].get('Api-key'), 'xkeysib-test-secret-do-not-leak')
        self.assertEqual(captured['body']['sender'], {'email': 'sender@example.com', 'name': 'Smart-TMS'})
        self.assertEqual(captured['body']['to'], [{'email': 'sa_brevo@example.com'}])
        self.assertIn('htmlContent', captured['body'])
        self.assertIn('textContent', captured['body'])

        otp_match = re.search(r'\b(\d{6})\b', captured['body']['textContent'])
        self.assertIsNotNone(otp_match)
        otp_code = otp_match.group(1)

        # Complete OTP verification & password reset flow
        r_verify = self.client.post(reverse('accounts:password_reset_verify'), {'otp_code': otp_code})
        self.assertRedirects(r_verify, reverse('accounts:password_reset_set_new'))
        r_set = self.client.post(reverse('accounts:password_reset_set_new'), {
            'new_password1': 'NewSecurePass!2026',
            'new_password2': 'NewSecurePass!2026',
        })
        self.assertRedirects(r_set, reverse('accounts:login'))
        self.super_admin.refresh_from_db()
        self.assertTrue(self.super_admin.check_password('NewSecurePass!2026'))

        # Ensure API key is never exposed in status helpers or UI
        info = is_smtp_configured()
        self.assertTrue(info['smtp_ready'])
        self.assertTrue(info['is_brevo_api'])
        self.assertEqual(info['port'], 443)
        self.client.force_login(self.super_admin)
        for url_name in ('accounts:system_settings', 'notifications:admin_monitor'):
            page = self.client.get(reverse(url_name))
            self.assertEqual(page.status_code, 200)
            self.assertNotContains(page, 'xkeysib-test-secret-do-not-leak')

    @override_settings(
        EMAIL_BACKEND='notifications.email_backends.BrevoAPIEmailBackend',
        BREVO_API_KEY='xkeysib-secret-never-echo',
        DEFAULT_FROM_EMAIL='Smart-TMS <sender@example.com>',
    )
    def test_brevo_http_error_handled_gracefully_without_leaking_api_key(self):
        err_body = io.BytesIO(b'{"message": "Invalid key xkeysib-secret-never-echo", "code": "unauthorized"}')
        http_err = urllib.error.HTTPError(
            'https://api.brevo.com/v3/smtp/email',
            401,
            'Unauthorized',
            {},
            err_body,
        )
        with patch('notifications.email_backends.urllib.request.urlopen', side_effect=http_err):
            ok, err = send_email_reliable(
                to_email='sa_brevo@example.com',
                subject='OTP Test',
                template_name='otp_email',
                context={'otp_code': '123456', 'purpose_label': 'Test', 'expiry_minutes': 5},
                recipient=self.super_admin,
                is_critical=True,
                max_attempts=1,
            )
        self.assertFalse(ok)
        self.assertIn('401', err)
        self.assertNotIn('xkeysib-secret-never-echo', err)
        log = NotificationDeliveryLog.objects.filter(status=NotificationDeliveryLog.DeliveryStatus.FAILED).first()
        self.assertIsNotNone(log)
        self.assertNotIn('xkeysib-secret-never-echo', log.error_message)

    @override_settings(
        EMAIL_BACKEND='notifications.email_backends.BrevoAPIEmailBackend',
        BREVO_API_KEY='',
        DEFAULT_FROM_EMAIL='Smart-TMS <sender@example.com>',
    )
    def test_brevo_missing_api_key_reports_unready_and_fails_safely(self):
        self.assertFalse(is_smtp_configured()['smtp_ready'])
        ok, err = send_email_reliable(
            to_email='sa_brevo@example.com',
            subject='Missing Key Test',
            template_name='otp_email',
            context={'otp_code': '123456', 'purpose_label': 'Test', 'expiry_minutes': 5},
            recipient=self.super_admin,
            is_critical=True,
            max_attempts=1,
        )
        self.assertFalse(ok)
        self.assertIn('BREVO_API_KEY', err)
