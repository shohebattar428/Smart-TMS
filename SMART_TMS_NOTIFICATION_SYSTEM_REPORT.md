# Smart-TMS Email, SMTP, OTP, SMS, WhatsApp & Notification System Report

## 1. Summary
Implemented a unified, security-hardened communication and notification architecture across Smart-TMS, including live Gmail SMTP email delivery, cryptographically generated single-use 6-digit OTP verification, OTP-based password recovery, optional two-step email login (2FA), transactional HTML + plain-text emails across key operational modules, user notification preferences, an admin communication monitor, and optional SMS/WhatsApp provider adapters.

## 2. SMTP & Environment Configuration
- **Settings (`config/settings.py`) & Template (`.env.example`)**:
  - Configured environment-backed `EMAIL_BACKEND`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_USE_TLS`, `EMAIL_USE_SSL`, `EMAIL_TIMEOUT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, and `DEFAULT_FROM_EMAIL` via `python-decouple`.
  - Configured OTP controls (`OTP_EXPIRY_MINUTES`, `OTP_RESEND_COOLDOWN_SECONDS`, `OTP_MAX_ATTEMPTS`, `OTP_RATE_LIMIT_PER_HOUR`).
  - Prepared optional SMS (`SMS_PROVIDER`, Twilio & MSG91 variables) and Official WhatsApp Business Cloud API (`WHATSAPP_API_URL`, `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`) settings.
  - Updated local `.env` cleanly while preserving all existing environment variables and keeping `.env` ignored by Git via `.gitignore` (`.gitignore:13`). Never exposes secrets or passwords in source code, templates, logs, or reports.
- **Live SMTP Connectivity**:
  - Verified live Gmail SMTP connectivity (`smtp.gmail.com:587`, TLS) via Django `EmailMultiAlternatives.send(fail_silently=False)` (`SMTP_TEST_SENT_COUNT: 1`).
  - Automatic fallback to console/local backend when SMTP settings are omitted; email failures log cleanly in `NotificationDeliveryLog` without crashing business workflows.

## 3. OTP Security & Password Recovery (`accounts/otp_service.py`, `accounts/models.py`, `accounts/views.py`, `accounts/urls.py`)
- Added `email_verified` and `two_factor_enabled` on `accounts.User` and introduced `OTPVerification` (`accounts.0003_user_email_verified_user_two_factor_enabled_and_more`).
- **Cryptographic Security**:
  - 6-digit numeric OTPs generated using Python `secrets.choice`.
  - Stored exclusively as salted hashes (`make_password` / `check_password`); plaintext OTPs are never logged or persisted in the database.
  - Atomic single-use validation using `transaction.atomic()` + `select_for_update()`.
  - Enforces expiry window, max verification attempts lockout (`OTP_MAX_ATTEMPTS`), resend cooldown (`OTP_RESEND_COOLDOWN_SECONDS`), hourly per-destination rate limits (`OTP_RATE_LIMIT_PER_HOUR`), and automatic invalidation of prior unused OTPs.
- **Auth Workflows**:
  - **Customer Registration & Profile Verification**: Sends Welcome email + Email Verification OTP (`/accounts/verify-email/`), plus optional resend (`/accounts/resend-otp/`).
  - **Forgot-Password OTP Flow**: Anti-enumeration request at `/accounts/password-reset/` -> 6-digit OTP verification (`/accounts/password-reset/verify/`) -> password reset confirmation (`/accounts/password-reset/set-new/`) -> invalidates remaining reset OTPs and dispatches a Password Reset Completed confirmation email.
  - **Optional Login Two-Step Verification (2FA)**: Users with a registered email can toggle `two_factor_enabled` in `/accounts/profile/`, requiring a 6-digit email OTP (`/accounts/login-otp/`) after password verification.
  - **Password Change & Account Status**: Sends critical confirmation emails when a user changes their password or an administrator activates/deactivates an account.

## 4. Transactional Emails & Branded Templates (`templates/emails/`, `notifications/services.py`)
- Built responsive HTML and plain-text templates inheriting from `templates/emails/base_email.html` and `base_email.txt`:
  - `otp_email`, `welcome_email`, `password_changed`, `account_status`, and `transactional_notification`.
- Unified notification hub (`notifications/services.py`) adds `send_email_reliable`, `send_sms_reliable`, `send_whatsapp_reliable`, preference policy checks, and `NotificationDeliveryLog` auditing (`sent`, `failed`, `disabled`, `skipped`).
- Enabled email delivery across key events in `bookings/views.py`, `trips/services.py`, `trips/views.py`, `finance/views.py`, `finance/razorpay_service.py`, `maintenance/predictor.py`, and `notifications/services.py` reminders (without double-counting or altering transaction atomicity).
- Preserved backwards-compatible `list` return value from `notify_org_staff` for maintenance and payment reminder callers.

## 5. In-App Notifications, Preferences, Admin Monitor & Optional SMS/WhatsApp (`notifications/`)
- Applied migration `notifications.0002_notification_delivered_at_notification_error_message_and_more` adding `read_at`, `error_message`, `delivered_at`, `NotificationPreference`, and `NotificationDeliveryLog`.
- **In-App Center & Navbar**: Added relative timestamps (`timesince`), AJAX & form mark-as-read with `read_at`, notification dismiss/delete (`/notifications/<pk>/delete/`), and preferences shortcuts in the navbar bell dropdown and `/notifications/`.
- **User Notification Preferences (`/notifications/preferences/`)**: Independent toggles for Email, SMS, WhatsApp, Booking Updates, Trip & Delivery Updates, Invoices & Payments, Maintenance & Expiries, and General Announcements. Essential security & OTP alerts bypass opt-out (`is_critical=True`).
- **Admin & Super Admin Communication Monitor (`/notifications/admin-monitor/`)**: Displays organization-isolated delivery logs with search/channel/status filters, KPI summary counts, gateway readiness indicators (SMTP, SMS Twilio/MSG91, Official WhatsApp Business Cloud API), and a verified test-email trigger.
- **Optional SMS & WhatsApp**: Disabled safely by default when provider keys are unset; never reports fake delivery (`NotificationDeliveryLog.DeliveryStatus.DISABLED`).

## 6. Verification Results
- **Django Checks & Diff Hygiene**:
  - `python manage.py check`: `System check identified no issues (0 silenced).`
  - `python manage.py makemigrations --check --dry-run`: `No changes detected`
  - `python manage.py collectstatic --noinput`: `0 static files copied..., 138 unmodified.`
  - `git diff --check`: Exited with code `0` (clean).
- **Automated Test Suite (`python manage.py test --verbosity=2`)**:
  - **45 / 45 tests passed** (`Ran 45 tests in 122.749s — OK`), including 15 end-to-end tests in `notifications/tests.py` covering OTP hashing, single-use, expiry, attempt lockout, cooldown, rate limiting, registration email verification enforcement, forgot-password OTP recovery + anti-enumeration + session replay protection, optional 2FA across all 6 roles, preference opt-out + critical bypass, SMTP failure status accuracy (`dispatch_status='failed'`, `delivered_at=None`), unconfigured SMS/WhatsApp safety, cross-user notification isolation, and org/branch monitor RBAC isolation.
- **Live Browser Verification (Chromium on `http://127.0.0.1:8000`)**:
  - Verified `/accounts/login/`, `/accounts/verify-email/`, `/accounts/password-reset/` -> `/accounts/password-reset/verify/`, Admin sign-in, navbar bell dropdown, `/notifications/`, `/notifications/preferences/`, `/notifications/admin-monitor/`, and `/accounts/profile/` with HTTP `200`, zero console errors, and zero HTTP `4xx/5xx` errors.

## 7. Final Security & Functional Audit Findings & Fixes
1. **Unverified Email Policy Enforcement (`accounts/permissions.py`, `accounts/views.py`, `dashboard/views.py`, `finance/views.py`, `templates/accounts/profile.html`)**:
   - **Finding**: Users could previously enable email-based 2FA in `/accounts/profile/` before verifying their email, and newly self-registered customers were not blocked from signing in or initiating customer portal bookings/checkouts before completing OTP verification. Furthermore, an authenticated user posting to `/accounts/verify-email/` could submit a different `email` parameter.
   - **Fix**: Added `requires_email_verification(user)` for self-registered unverified accounts (`login_view`, `customer_booking_create`, and `razorpay_create_order` now block access and redirect to `/accounts/verify-email/` or return HTTP `403` for JSON checkout until OTP-verified, while keeping pre-existing/seeded accounts unaffected). Disallowed enabling `two_factor_enabled` without `email_verified=True`, reset both `email_verified` and `two_factor_enabled` whenever an email changes (`profile_view` and `user_edit`), and locked authenticated `/accounts/verify-email/` POST requests strictly to `request.user.email`.
2. **OTP Security & Password Reset Hardening (`accounts/otp_service.py`, `accounts/views.py`)**:
   - Verified 6-digit OTP expiry, atomic single-use (`select_for_update()`), max-attempt invalidation, resend cooldowns, and hourly per-destination rate limits.
   - Added `reset_otp_verified_id` DB cross-check in `password_reset_otp_confirm` verifying a real `is_used=True, is_invalidated=False` `OTPVerification` record before allowing password reset, then consuming it and clearing all reset session keys.
3. **Notification Privacy & Organization/Branch Monitor Isolation (`notifications/models.py`, `notifications/services.py`, `notifications/views.py`, `templates/notifications/admin_monitor.html`)**:
   - **Finding**: `NotificationDeliveryLog` lacked a `branch` foreign key and branch-level scoping in `admin_notification_monitor`; `mark_read` did not explicitly check same-host URL safety on `notif.link`.
   - **Fix**: Added additive nullable `branch` FK on `NotificationDeliveryLog` (`notifications.0003_notificationdeliverylog_branch`), populated from `recipient.branch`, enforced strict organization + branch scoping in `admin_notification_monitor` for branch-assigned admins and added branch filter UI for org-wide admins/super admins, and validated `notif.link` with `url_has_allowed_host_and_scheme` on redirect.
4. **Accurate Failed Email Reporting (`notifications/services.py`, `templates/notifications/list.html`)**:
   - **Finding**: `notify_user` initialized `dispatch_status='delivered'` and `delivered_at=timezone.now()` before attempting SMTP email delivery, leaving failed email dispatches marked `'delivered'`.
   - **Fix**: Updated `notify_user` so email-backed notifications start `'pending'` (`delivered_at=None`) and transition accurately to `'delivered'`, `'email_skipped'`, or `'failed'` (`delivered_at=None`, `error_message` saved), plus surfaced an `Email Failed` badge on failed notification rows.
5. **Credential Hygiene & Migration Integrity**:
   - Verified zero plaintext OTPs, SMTP passwords, or Razorpay secrets in logs, templates, database audit rows, or reports (`test_no_plaintext_otp_or_secrets_in_logs_and_templates`).
   - Verified live database preservation after applying all migrations (`TOTAL_USERS: 20`, `ACTIVE_SUPERADMINS: 2`, `EXISTING_NOTIFICATIONS: 5`).
