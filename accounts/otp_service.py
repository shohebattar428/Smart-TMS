import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction
from django.utils import timezone

from notifications.models import Notification
from notifications.services import send_email_reliable, send_sms_reliable
from .models import OTPVerification

PURPOSE_LABELS = {
    OTPVerification.Purpose.EMAIL_VERIFICATION: 'Email Address Verification',
    OTPVerification.Purpose.PASSWORD_RESET: 'Password Reset Verification',
    OTPVerification.Purpose.LOGIN_2FA: 'Two-Step Login Verification',
    OTPVerification.Purpose.SENSITIVE_ACTION: 'Account Security Verification',
}


def generate_otp_code(length=6):
    """Generate a cryptographically random numeric OTP string."""
    digits = '0123456789'
    return ''.join(secrets.choice(digits) for _ in range(length))


def get_resend_wait_seconds(destination, purpose):
    """Return remaining cooldown seconds before another OTP may be sent to destination."""
    clean_dest = (destination or '').strip().lower()
    if not clean_dest:
        return 0
    cooldown = int(getattr(settings, 'OTP_RESEND_COOLDOWN_SECONDS', 60))
    latest = OTPVerification.objects.filter(destination=clean_dest, purpose=purpose).order_by('-created_at').first()
    if not latest:
        return 0
    elapsed = (timezone.now() - latest.created_at).total_seconds()
    return max(0, int(cooldown - elapsed))


def invalidate_otps(destination, purpose):
    """Invalidate all prior active OTPs for the given destination and purpose."""
    clean_dest = (destination or '').strip().lower()
    if not clean_dest:
        return 0
    return OTPVerification.objects.filter(
        destination=clean_dest,
        purpose=purpose,
        is_used=False,
        is_invalidated=False,
    ).update(is_invalidated=True)


def issue_otp(
    *,
    destination,
    purpose,
    user=None,
    channel=OTPVerification.Channel.EMAIL,
    bypass_cooldown=False,
):
    """
    Create and dispatch a single-use hashed OTP.
    Returns (success, message, otp_obj_or_None). Never logs or returns plaintext OTP.
    """
    clean_dest = (destination or '').strip().lower()
    if not clean_dest:
        return False, 'A valid destination address is required.', None

    now = timezone.now()
    cooldown = int(getattr(settings, 'OTP_RESEND_COOLDOWN_SECONDS', 60))
    hourly_limit = int(getattr(settings, 'OTP_RATE_LIMIT_PER_HOUR', 8))
    expiry_minutes = int(getattr(settings, 'OTP_EXPIRY_MINUTES', 5))
    max_attempts = int(getattr(settings, 'OTP_MAX_ATTEMPTS', 5))

    if not bypass_cooldown:
        wait_secs = get_resend_wait_seconds(clean_dest, purpose)
        if wait_secs > 0:
            return False, f'Please wait {wait_secs} second(s) before requesting a new OTP.', None

    recent_count = OTPVerification.objects.filter(
        destination=clean_dest,
        purpose=purpose,
        created_at__gte=now - timedelta(hours=1),
    ).count()
    if recent_count >= hourly_limit:
        return False, 'Too many OTP requests in the last hour. Please try again later.', None

    code = generate_otp_code(6)
    otp_hash = make_password(code)

    with transaction.atomic():
        invalidate_otps(clean_dest, purpose)
        otp_obj = OTPVerification.objects.create(
            user=user,
            destination=clean_dest,
            channel=channel,
            purpose=purpose,
            otp_hash=otp_hash,
            max_attempts=max_attempts,
            expires_at=now + timedelta(minutes=expiry_minutes),
        )

    purpose_label = PURPOSE_LABELS.get(purpose, 'Account Verification')
    recipient_name = (user.get_full_name() or user.username) if user else 'User'
    org = getattr(user, 'organization', None) if user else None

    if channel == OTPVerification.Channel.SMS:
        ok, err = send_sms_reliable(
            to_phone=clean_dest,
            message_text=f"Smart-TMS {purpose_label} OTP: {code}. Valid for {expiry_minutes} min. Do not share.",
            recipient=user,
            organization=org,
            category=Notification.Category.SYSTEM,
            is_critical=True,
        )
    else:
        ok, err = send_email_reliable(
            to_email=clean_dest,
            subject=f"Smart-TMS {purpose_label} OTP",
            template_name='otp_email',
            context={
                'headline': purpose_label,
                'recipient_name': recipient_name,
                'purpose_label': purpose_label.lower(),
                'otp_code': code,
                'expiry_minutes': expiry_minutes,
                'badge_text': 'One-Time Passcode',
                'organization_name': org.name if org else 'Smart-TMS Transport Management',
            },
            recipient=user,
            organization=org,
            category=Notification.Category.SYSTEM,
            is_critical=True,
        )

    if not ok:
        otp_obj.is_invalidated = True
        otp_obj.save(update_fields=['is_invalidated'])
        return False, err or 'Unable to deliver verification code right now.', None

    return True, f'A 6-digit verification code was sent (valid for {expiry_minutes} minutes).', otp_obj


def verify_otp(*, destination, purpose, code):
    """
    Validate a submitted 6-digit OTP atomically using salted hash check.
    Returns (is_valid, message, otp_obj_or_None).
    """
    clean_dest = (destination or '').strip().lower()
    clean_code = ''.join(ch for ch in (code or '').strip() if ch.isdigit())
    if not clean_dest or len(clean_code) != 6:
        return False, 'Please enter a valid 6-digit numeric OTP.', None

    now = timezone.now()
    with transaction.atomic():
        otp_obj = (
            OTPVerification.objects.select_for_update()
            .filter(destination=clean_dest, purpose=purpose, is_used=False, is_invalidated=False)
            .order_by('-created_at')
            .first()
        )
        if not otp_obj:
            return False, 'No active verification code found. Please request a new OTP.', None

        if otp_obj.expires_at <= now:
            otp_obj.is_invalidated = True
            otp_obj.save(update_fields=['is_invalidated'])
            return False, 'This verification code has expired. Please request a new OTP.', None

        if otp_obj.attempts >= otp_obj.max_attempts:
            otp_obj.is_invalidated = True
            otp_obj.save(update_fields=['is_invalidated'])
            return False, 'Maximum verification attempts exceeded. Please request a new OTP.', None

        if not check_password(clean_code, otp_obj.otp_hash):
            otp_obj.attempts += 1
            fields = ['attempts']
            if otp_obj.attempts >= otp_obj.max_attempts:
                otp_obj.is_invalidated = True
                fields.append('is_invalidated')
            otp_obj.save(update_fields=fields)
            remaining = max(0, otp_obj.max_attempts - otp_obj.attempts)
            if remaining == 0:
                return False, 'Incorrect OTP. Maximum attempts reached; please request a new code.', None
            return False, f'Invalid OTP code. {remaining} attempt(s) remaining.', None

        otp_obj.is_used = True
        otp_obj.used_at = now
        otp_obj.save(update_fields=['is_used', 'used_at'])
        return True, 'Verification successful.', otp_obj
