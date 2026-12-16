import json
import logging
import urllib.error
import urllib.parse
import urllib.request
import base64
from datetime import timedelta

from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from django.template.loader import render_to_string
from django.utils import timezone

from accounts.models import User
from .models import Notification, NotificationDeliveryLog, NotificationPreference

logger = logging.getLogger(__name__)


def _sanitize_gateway_error(raw_error):
    """Strip configured provider tokens/SIDs/URLs before persisting delivery errors."""
    text = str(raw_error or '')
    for attr in ('TWILIO_ACCOUNT_SID', 'TWILIO_AUTH_TOKEN', 'MSG91_AUTH_KEY', 'WHATSAPP_ACCESS_TOKEN', 'BREVO_API_KEY'):
        val = getattr(settings, attr, '')
        if val:
            text = text.replace(str(val), '***')
    return text[:500]


def get_or_create_preference(user):
    """Return or initialize NotificationPreference for a given user."""
    if not user or not getattr(user, 'pk', None):
        return None
    pref, _ = NotificationPreference.objects.get_or_create(user=user)
    return pref


def _mask_email_addr(addr):
    clean = (addr or '').strip()
    if '<' in clean and '>' in clean:
        clean = clean.split('<', 1)[1].split('>', 1)[0].strip()
    if clean and '@' in clean:
        local, dom = clean.split('@', 1)
        return f"{local[:2]}***@{dom}" if len(local) > 2 else f"***@{dom}"
    if clean:
        return f"{clean[:2]}***"
    return ''


def is_smtp_configured():
    """Return status dict describing current Django email backend without revealing credentials."""
    backend = getattr(settings, 'EMAIL_BACKEND', 'django.core.mail.backends.console.EmailBackend')
    from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@smart-tms.local')
    is_brevo_api = backend.endswith('BrevoAPIEmailBackend')
    if is_brevo_api:
        brevo_ready = bool(getattr(settings, 'BREVO_API_KEY', ''))
        return {
            'backend': backend,
            'is_console_fallback': False,
            'is_brevo_api': True,
            'smtp_ready': brevo_ready,
            'host': 'api.brevo.com',
            'port': 443,
            'use_tls': True,
            'use_ssl': False,
            'masked_user': _mask_email_addr(from_email),
            'from_email': from_email,
        }

    host = getattr(settings, 'EMAIL_HOST', '')
    host_user = getattr(settings, 'EMAIL_HOST_USER', '')
    host_pass = getattr(settings, 'EMAIL_HOST_PASSWORD', '')
    is_console = backend.endswith('console.EmailBackend') or backend.endswith('locmem.EmailBackend') or backend.endswith('dummy.EmailBackend')
    smtp_ready = (not is_console) and bool(host and host_user and host_pass)
    return {
        'backend': backend,
        'is_console_fallback': is_console,
        'is_brevo_api': False,
        'smtp_ready': smtp_ready,
        'host': host,
        'port': getattr(settings, 'EMAIL_PORT', 587),
        'use_tls': getattr(settings, 'EMAIL_USE_TLS', True),
        'use_ssl': getattr(settings, 'EMAIL_USE_SSL', False),
        'masked_user': _mask_email_addr(host_user),
        'from_email': from_email,
    }


def is_sms_configured():
    """Return safe configuration status for optional SMS providers (Twilio / MSG91)."""
    provider = (getattr(settings, 'SMS_PROVIDER', '') or '').strip().lower()
    if provider == 'twilio':
        configured = bool(
            getattr(settings, 'TWILIO_ACCOUNT_SID', '')
            and getattr(settings, 'TWILIO_AUTH_TOKEN', '')
            and getattr(settings, 'TWILIO_FROM_NUMBER', '')
        )
        return {'enabled': configured, 'provider': 'Twilio' if configured else 'Twilio (Incomplete)'}
    if provider == 'msg91':
        configured = bool(
            getattr(settings, 'MSG91_AUTH_KEY', '')
            and getattr(settings, 'MSG91_SENDER_ID', '')
        )
        return {'enabled': configured, 'provider': 'MSG91' if configured else 'MSG91 (Incomplete)'}
    return {'enabled': False, 'provider': 'Disabled'}


def is_whatsapp_configured():
    """Return safe configuration status for Official WhatsApp Business Cloud API."""
    configured = bool(
        getattr(settings, 'WHATSAPP_API_URL', '')
        and getattr(settings, 'WHATSAPP_ACCESS_TOKEN', '')
        and getattr(settings, 'WHATSAPP_PHONE_NUMBER_ID', '')
    )
    return {
        'enabled': configured,
        'provider': 'WhatsApp Business Cloud API' if configured else 'Disabled',
    }


def render_branded_email(template_name, context):
    """Render both HTML and plain-text Smart-TMS email templates."""
    ctx = dict(context or {})
    if 'organization_name' not in ctx:
        ctx['organization_name'] = 'Smart-TMS Transport Management'
    html_body = render_to_string(f'emails/{template_name}.html', ctx)
    try:
        text_body = render_to_string(f'emails/{template_name}.txt', ctx)
    except Exception:
        text_body = ctx.get('message', '') or ctx.get('headline', 'Smart-TMS Notification')
    return html_body, text_body


def _log_delivery(
    *,
    channel,
    status,
    recipient=None,
    recipient_address='',
    organization=None,
    branch=None,
    notification=None,
    category=Notification.Category.SYSTEM,
    subject='',
    provider_name='',
    error_message='',
    attempts_count=1,
):
    """Persist an auditable delivery attempt without storing OTP codes or secrets."""
    try:
        return NotificationDeliveryLog.objects.create(
            organization=organization or getattr(recipient, 'organization', None),
            branch=branch or getattr(recipient, 'branch', None),
            notification=notification,
            recipient=recipient,
            recipient_address=(recipient_address or '')[:160],
            channel=channel,
            category=category,
            subject=(subject or '')[:200],
            provider_name=(provider_name or '')[:60],
            status=status,
            error_message=(error_message or '')[:1000],
            attempts_count=max(1, int(attempts_count or 1)),
        )
    except Exception as exc:
        logger.warning('Unable to write NotificationDeliveryLog: %s', exc)
        return None


def send_email_reliable(
    *,
    to_email,
    subject,
    template_name='transactional_notification',
    context=None,
    recipient=None,
    organization=None,
    notification=None,
    category=Notification.Category.SYSTEM,
    is_critical=False,
    max_attempts=2,
):
    """Send a branded HTML + plain-text email safely with preference checks and retry handling."""
    clean_email = (to_email or '').strip()
    if not clean_email:
        _log_delivery(
            channel=Notification.Channel.EMAIL,
            status=NotificationDeliveryLog.DeliveryStatus.SKIPPED,
            recipient=recipient,
            recipient_address='',
            organization=organization,
            notification=notification,
            category=category,
            subject=subject,
            provider_name='Django Email',
            error_message='No destination email address.',
        )
        return False, 'No destination email address.'

    if recipient is not None and not is_critical:
        pref = get_or_create_preference(recipient)
        if pref and (not pref.allows_channel(Notification.Channel.EMAIL, is_critical=False) or not pref.allows_category(category, is_critical=False)):
            _log_delivery(
                channel=Notification.Channel.EMAIL,
                status=NotificationDeliveryLog.DeliveryStatus.SKIPPED,
                recipient=recipient,
                recipient_address=clean_email,
                organization=organization,
                notification=notification,
                category=category,
                subject=subject,
                provider_name='Preference Policy',
                error_message='Opted out by user notification preference.',
            )
            return False, 'Skipped by user preference.'

    ctx = dict(context or {})
    ctx.setdefault('subject', subject)
    if organization and 'organization_name' not in ctx:
        ctx['organization_name'] = organization.name
    elif recipient and getattr(recipient, 'organization', None) and 'organization_name' not in ctx:
        ctx['organization_name'] = recipient.organization.name

    try:
        html_body, text_body = render_branded_email(template_name, ctx)
    except Exception as exc:
        err = f'Template render failure: {exc}'
        logger.warning('Email template render failed for %s: %s', clean_email, exc)
        _log_delivery(
            channel=Notification.Channel.EMAIL,
            status=NotificationDeliveryLog.DeliveryStatus.FAILED,
            recipient=recipient,
            recipient_address=clean_email,
            organization=organization,
            notification=notification,
            category=category,
            subject=subject,
            provider_name=getattr(settings, 'EMAIL_BACKEND', 'Django Email').split('.')[-1],
            error_message=err,
        )
        return False, err

    from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@smart-tms.local')
    provider_label = getattr(settings, 'EMAIL_BACKEND', 'Django Email').split('.')[-1]
    last_error = ''
    attempts = 0

    for attempt in range(1, max(1, int(max_attempts)) + 1):
        attempts = attempt
        try:
            connection = get_connection(fail_silently=False)
            msg = EmailMultiAlternatives(
                subject=subject,
                body=text_body,
                from_email=from_email,
                to=[clean_email],
                connection=connection,
            )
            msg.attach_alternative(html_body, 'text/html')
            sent_count = msg.send(fail_silently=False)
            if sent_count:
                _log_delivery(
                    channel=Notification.Channel.EMAIL,
                    status=NotificationDeliveryLog.DeliveryStatus.SENT,
                    recipient=recipient,
                    recipient_address=clean_email,
                    organization=organization,
                    notification=notification,
                    category=category,
                    subject=subject,
                    provider_name=provider_label,
                    attempts_count=attempts,
                )
                return True, ''
            last_error = 'Mail backend returned 0 sent messages.'
        except Exception as exc:
            last_error = str(exc)
            logger.warning('Email attempt %s/%s failed for %s: %s', attempt, max_attempts, clean_email, exc)

    _log_delivery(
        channel=Notification.Channel.EMAIL,
        status=NotificationDeliveryLog.DeliveryStatus.FAILED,
        recipient=recipient,
        recipient_address=clean_email,
        organization=organization,
        notification=notification,
        category=category,
        subject=subject,
        provider_name=provider_label,
        error_message=last_error,
        attempts_count=attempts,
    )
    return False, last_error


def send_sms_reliable(
    *,
    to_phone,
    message_text,
    recipient=None,
    organization=None,
    notification=None,
    category=Notification.Category.SYSTEM,
    is_critical=False,
):
    """Send SMS via configured Twilio or MSG91 provider; never report sent when unconfigured."""
    phone = (to_phone or '').strip()
    sms_status = is_sms_configured()
    if not sms_status['enabled']:
        _log_delivery(
            channel=Notification.Channel.SMS,
            status=NotificationDeliveryLog.DeliveryStatus.DISABLED,
            recipient=recipient,
            recipient_address=phone,
            organization=organization,
            notification=notification,
            category=category,
            subject='SMS Notification',
            provider_name=sms_status['provider'],
            error_message='SMS provider credentials are not configured.',
        )
        return False, 'SMS integration is disabled (no provider credentials configured).'

    if not phone:
        _log_delivery(
            channel=Notification.Channel.SMS,
            status=NotificationDeliveryLog.DeliveryStatus.SKIPPED,
            recipient=recipient,
            recipient_address='',
            organization=organization,
            notification=notification,
            category=category,
            subject='SMS Notification',
            provider_name=sms_status['provider'],
            error_message='Recipient has no phone number.',
        )
        return False, 'No recipient phone number.'

    if recipient is not None and not is_critical:
        pref = get_or_create_preference(recipient)
        if pref and (not pref.allows_channel(Notification.Channel.SMS, is_critical=False) or not pref.allows_category(category, is_critical=False)):
            _log_delivery(
                channel=Notification.Channel.SMS,
                status=NotificationDeliveryLog.DeliveryStatus.SKIPPED,
                recipient=recipient,
                recipient_address=phone,
                organization=organization,
                notification=notification,
                category=category,
                subject='SMS Notification',
                provider_name='Preference Policy',
                error_message='Opted out by user notification preference.',
            )
            return False, 'Skipped by user preference.'

    provider = (getattr(settings, 'SMS_PROVIDER', '') or '').strip().lower()
    try:
        if provider == 'twilio':
            sid = settings.TWILIO_ACCOUNT_SID
            token = settings.TWILIO_AUTH_TOKEN
            from_num = settings.TWILIO_FROM_NUMBER
            url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
            payload = urllib.parse.urlencode({'To': phone, 'From': from_num, 'Body': message_text[:160]}).encode('utf-8')
            auth_b64 = base64.b64encode(f"{sid}:{token}".encode('utf-8')).decode('ascii')
            req = urllib.request.Request(url, data=payload, method='POST')
            req.add_header('Authorization', f'Basic {auth_b64}')
            req.add_header('Content-Type', 'application/x-www-form-urlencoded')
            with urllib.request.urlopen(req, timeout=8) as resp:
                if 200 <= resp.status < 300:
                    _log_delivery(
                        channel=Notification.Channel.SMS,
                        status=NotificationDeliveryLog.DeliveryStatus.SENT,
                        recipient=recipient,
                        recipient_address=phone,
                        organization=organization,
                        notification=notification,
                        category=category,
                        subject='SMS Notification',
                        provider_name='Twilio',
                    )
                    return True, ''
                raise RuntimeError(f'HTTP {resp.status}')
        elif provider == 'msg91':
            url = 'https://control.msg91.com/api/v5/flow/'
            body = json.dumps({
                'template_id': getattr(settings, 'MSG91_TEMPLATE_ID', ''),
                'sender': settings.MSG91_SENDER_ID,
                'short_url': '0',
                'recipients': [{'mobiles': phone.lstrip('+'), 'message': message_text[:160]}],
            }).encode('utf-8')
            req = urllib.request.Request(url, data=body, method='POST')
            req.add_header('authkey', settings.MSG91_AUTH_KEY)
            req.add_header('Content-Type', 'application/json')
            with urllib.request.urlopen(req, timeout=8) as resp:
                if 200 <= resp.status < 300:
                    _log_delivery(
                        channel=Notification.Channel.SMS,
                        status=NotificationDeliveryLog.DeliveryStatus.SENT,
                        recipient=recipient,
                        recipient_address=phone,
                        organization=organization,
                        notification=notification,
                        category=category,
                        subject='SMS Notification',
                        provider_name='MSG91',
                    )
                    return True, ''
                raise RuntimeError(f'HTTP {resp.status}')
    except Exception as exc:
        safe_err = _sanitize_gateway_error(exc)
        _log_delivery(
            channel=Notification.Channel.SMS,
            status=NotificationDeliveryLog.DeliveryStatus.FAILED,
            recipient=recipient,
            recipient_address=phone,
            organization=organization,
            notification=notification,
            category=category,
            subject='SMS Notification',
            provider_name=sms_status['provider'],
            error_message=safe_err,
        )
        return False, safe_err

    return False, 'Unsupported SMS provider.'


def send_whatsapp_reliable(
    *,
    to_phone,
    message_text,
    recipient=None,
    organization=None,
    notification=None,
    category=Notification.Category.SYSTEM,
    is_critical=False,
):
    """Send WhatsApp message via Official WhatsApp Business Cloud API when configured."""
    phone = (to_phone or '').strip()
    wa_status = is_whatsapp_configured()
    if not wa_status['enabled']:
        _log_delivery(
            channel=Notification.Channel.WHATSAPP,
            status=NotificationDeliveryLog.DeliveryStatus.DISABLED,
            recipient=recipient,
            recipient_address=phone,
            organization=organization,
            notification=notification,
            category=category,
            subject='WhatsApp Notification',
            provider_name=wa_status['provider'],
            error_message='WhatsApp Business Cloud API is not configured.',
        )
        return False, 'WhatsApp integration is disabled.'

    if not phone:
        _log_delivery(
            channel=Notification.Channel.WHATSAPP,
            status=NotificationDeliveryLog.DeliveryStatus.SKIPPED,
            recipient=recipient,
            recipient_address='',
            organization=organization,
            notification=notification,
            category=category,
            subject='WhatsApp Notification',
            provider_name=wa_status['provider'],
            error_message='Recipient has no phone number.',
        )
        return False, 'No recipient phone number.'

    if recipient is not None and not is_critical:
        pref = get_or_create_preference(recipient)
        if pref and (not pref.allows_channel(Notification.Channel.WHATSAPP, is_critical=False) or not pref.allows_category(category, is_critical=False)):
            _log_delivery(
                channel=Notification.Channel.WHATSAPP,
                status=NotificationDeliveryLog.DeliveryStatus.SKIPPED,
                recipient=recipient,
                recipient_address=phone,
                organization=organization,
                notification=notification,
                category=category,
                subject='WhatsApp Notification',
                provider_name='Preference Policy',
                error_message='Opted out by user notification preference.',
            )
            return False, 'Skipped by user preference.'

    try:
        base_url = settings.WHATSAPP_API_URL.rstrip('/')
        phone_id = settings.WHATSAPP_PHONE_NUMBER_ID
        url = f"{base_url}/{phone_id}/messages"
        payload = json.dumps({
            'messaging_product': 'whatsapp',
            'to': phone.lstrip('+'),
            'type': 'text',
            'text': {'body': message_text[:1024]},
        }).encode('utf-8')
        req = urllib.request.Request(url, data=payload, method='POST')
        req.add_header('Authorization', f"Bearer {settings.WHATSAPP_ACCESS_TOKEN}")
        req.add_header('Content-Type', 'application/json')
        with urllib.request.urlopen(req, timeout=8) as resp:
            if 200 <= resp.status < 300:
                _log_delivery(
                    channel=Notification.Channel.WHATSAPP,
                    status=NotificationDeliveryLog.DeliveryStatus.SENT,
                    recipient=recipient,
                    recipient_address=phone,
                    organization=organization,
                    notification=notification,
                    category=category,
                    subject='WhatsApp Notification',
                    provider_name='WhatsApp Business Cloud API',
                )
                return True, ''
            raise RuntimeError(f'HTTP {resp.status}')
    except Exception as exc:
        safe_err = _sanitize_gateway_error(exc)
        _log_delivery(
            channel=Notification.Channel.WHATSAPP,
            status=NotificationDeliveryLog.DeliveryStatus.FAILED,
            recipient=recipient,
            recipient_address=phone,
            organization=organization,
            notification=notification,
            category=category,
            subject='WhatsApp Notification',
            provider_name=wa_status['provider'],
            error_message=safe_err,
        )
        return False, safe_err


def notify_user(
    recipient,
    title,
    message,
    category=Notification.Category.SYSTEM,
    link='',
    organization=None,
    unique_key='',
    send_email=False,
    is_critical=False,
    email_template='transactional_notification',
    email_context=None,
    send_sms=False,
    send_whatsapp=False,
):
    """Create an in-app Notification (deduplicated via unique_key) and dispatch optional Email/SMS/WhatsApp safely."""
    if not recipient or not recipient.is_active:
        return None
    if unique_key and Notification.objects.filter(recipient=recipient, unique_key=unique_key).exists():
        return None

    org = organization or getattr(recipient, 'organization', None)
    expects_email = bool(send_email and recipient.email)
    notif = Notification.objects.create(
        organization=org,
        recipient=recipient,
        category=category,
        title=title[:200],
        message=message,
        link=link[:255],
        unique_key=unique_key[:150],
        delivered_at=None if expects_email else timezone.now(),
        dispatch_status='pending' if expects_email else 'delivered',
    )

    if expects_email:
        ctx = dict(email_context or {})
        ctx.setdefault('recipient_name', recipient.get_full_name() or recipient.username)
        ctx.setdefault('title', title)
        ctx.setdefault('message', message)
        ctx.setdefault('badge_text', notif.get_category_display())
        ctx.setdefault('organization_name', org.name if org else 'Smart-TMS')
        ok, err = send_email_reliable(
            to_email=recipient.email,
            subject=f"Smart-TMS: {title}",
            template_name=email_template,
            context=ctx,
            recipient=recipient,
            organization=org,
            notification=notif,
            category=category,
            is_critical=is_critical,
        )
        if ok:
            notif.dispatch_status = 'delivered'
            notif.delivered_at = timezone.now()
            notif.save(update_fields=['dispatch_status', 'delivered_at'])
        elif err == 'Skipped by user preference.':
            notif.dispatch_status = 'email_skipped'
            notif.delivered_at = timezone.now()
            notif.error_message = err[:500]
            notif.save(update_fields=['dispatch_status', 'delivered_at', 'error_message'])
        else:
            notif.dispatch_status = 'failed'
            notif.delivered_at = None
            notif.error_message = (err or 'Email delivery failed')[:500]
            notif.save(update_fields=['dispatch_status', 'delivered_at', 'error_message'])

    if send_sms and getattr(recipient, 'phone', ''):
        send_sms_reliable(
            to_phone=recipient.phone,
            message_text=f"{title}: {message}",
            recipient=recipient,
            organization=org,
            notification=notif,
            category=category,
            is_critical=is_critical,
        )

    if send_whatsapp and getattr(recipient, 'phone', ''):
        send_whatsapp_reliable(
            to_phone=recipient.phone,
            message_text=f"{title}\n{message}",
            recipient=recipient,
            organization=org,
            notification=notif,
            category=category,
            is_critical=is_critical,
        )

    return notif


def notify_org_staff(
    organization,
    title,
    message,
    category=Notification.Category.SYSTEM,
    link='',
    roles=None,
    unique_key_prefix='',
    send_email=False,
    is_critical=False,
    email_context=None,
):
    """Send a notification (and optional branded email) to active staff roles inside an organization."""
    if not organization:
        return []
    target_roles = roles or [User.Role.ADMIN, User.Role.TRANSPORT_MANAGER, User.Role.ACCOUNTANT]
    users = User.objects.filter(organization=organization, is_active=True, role__in=target_roles)
    created_list = []
    for u in users:
        ukey = f"{unique_key_prefix}:{u.pk}" if unique_key_prefix else ''
        notif = notify_user(
            u,
            title,
            message,
            category=category,
            link=link,
            organization=organization,
            unique_key=ukey,
            send_email=send_email,
            is_critical=is_critical,
            email_context=email_context,
        )
        if notif:
            created_list.append(notif)
    return created_list


def generate_system_reminders(organization=None):
    """Scan vehicles, drivers, maintenance logs, and invoices to generate non-duplicate alerts & reminders."""
    from django.db.models import F
    from vehicles.models import Vehicle
    from drivers.models import Driver
    from maintenance.models import MaintenanceRecord
    from finance.models import Invoice

    today = timezone.localdate()
    soon = today + timedelta(days=30)
    created = 0

    vehicles_qs = Vehicle.objects.exclude(status=Vehicle.Status.INACTIVE)
    drivers_qs = Driver.objects.exclude(status=Driver.Status.INACTIVE)
    maint_qs = MaintenanceRecord.objects.filter(next_service_date__isnull=False)
    maint_odo_qs = MaintenanceRecord.objects.filter(
        next_service_km__isnull=False,
        next_service_km__gt=0,
    )
    invoice_qs = Invoice.objects.filter(
        due_date__isnull=False,
        status__in=[Invoice.Status.UNPAID, Invoice.Status.PARTIALLY_PAID],
    )
    if organization is not None:
        vehicles_qs = vehicles_qs.filter(organization=organization)
        drivers_qs = drivers_qs.filter(organization=organization)
        maint_qs = maint_qs.filter(organization=organization)
        maint_odo_qs = maint_odo_qs.filter(organization=organization)
        invoice_qs = invoice_qs.filter(organization=organization)

    # 1. Vehicle Document Expiries
    doc_fields = [
        ('insurance_expiry', 'Insurance'),
        ('fitness_expiry', 'Fitness Certificate'),
        ('permit_expiry', 'Permit'),
        ('puc_expiry', 'PUC Certificate'),
    ]
    for v in vehicles_qs.select_related('organization'):
        for field_name, label in doc_fields:
            exp_date = getattr(v, field_name)
            if exp_date and exp_date <= soon:
                status_word = 'EXPIRED' if exp_date < today else f'expires {exp_date}'
                created += len(notify_org_staff(
                    v.organization,
                    f"{label} Alert: {v.registration_number}",
                    f"Vehicle {v.registration_number} {label} {status_word}.",
                    category=Notification.Category.EXPIRY,
                    link=f"/vehicles/{v.pk}/",
                    roles=[User.Role.ADMIN, User.Role.TRANSPORT_MANAGER],
                    unique_key_prefix=f"veh:{v.pk}:{field_name}:{exp_date}",
                    send_email=(exp_date <= today + timedelta(days=7)),
                ))

    # 2. Driver Licence Expiries (also notify driver directly via email & in-app)
    for d in drivers_qs.select_related('organization', 'user'):
        if d.licence_expiry and d.licence_expiry <= soon:
            status_word = 'EXPIRED' if d.licence_expiry < today else f'expires {d.licence_expiry}'
            created += len(notify_org_staff(
                d.organization,
                f"Driver Licence Alert: {d.full_name}",
                f"Licence {d.licence_number} {status_word}.",
                category=Notification.Category.EXPIRY,
                link=f"/drivers/{d.pk}/",
                roles=[User.Role.ADMIN, User.Role.TRANSPORT_MANAGER],
                unique_key_prefix=f"drv:{d.pk}:lic:{d.licence_expiry}",
                send_email=(d.licence_expiry <= today + timedelta(days=7)),
            ))
            if d.user_id and d.user.email:
                if notify_user(
                    d.user,
                    'Driving Licence Expiry Reminder',
                    f"Your licence {d.licence_number} {status_word}. Please renew and share updated documents.",
                    category=Notification.Category.EXPIRY,
                    link='/driver-portal/',
                    organization=d.organization,
                    unique_key=f"drvself:{d.pk}:lic:{d.licence_expiry}",
                    send_email=True,
                ):
                    created += 1

    # 3. Vehicle Maintenance Due by Date
    for m in maint_qs.filter(next_service_date__lte=today + timedelta(days=15)).select_related('vehicle', 'organization'):
        created += len(notify_org_staff(
            m.organization,
            f"Service Due: {m.vehicle.registration_number}",
            f"Scheduled service ({m.get_maintenance_type_display()}) due on {m.next_service_date}.",
            category=Notification.Category.MAINTENANCE,
            link=f"/maintenance/{m.pk}/",
            roles=[User.Role.ADMIN, User.Role.TRANSPORT_MANAGER],
            unique_key_prefix=f"maint:{m.pk}:{m.next_service_date}",
            send_email=(m.next_service_date <= today + timedelta(days=3)),
        ))

    # 3b. Vehicle Maintenance Due by Odometer
    for m in maint_odo_qs.filter(vehicle__current_odometer__gte=F('next_service_km')).select_related('vehicle', 'organization'):
        created += len(notify_org_staff(
            m.organization,
            f"Odometer Service Due: {m.vehicle.registration_number}",
            f"Odometer ({m.vehicle.current_odometer} km) reached service threshold ({m.next_service_km} km).",
            category=Notification.Category.MAINTENANCE,
            link=f"/vehicles/{m.vehicle_id}/",
            roles=[User.Role.ADMIN, User.Role.TRANSPORT_MANAGER],
            unique_key_prefix=f"vehkm:{m.vehicle_id}:{m.next_service_km}",
            send_email=True,
        ))

    # 4. Overdue Invoices
    for inv in invoice_qs.filter(due_date__lt=today).select_related('customer', 'customer__user', 'organization'):
        created += len(notify_org_staff(
            inv.organization,
            f"Overdue Invoice: {inv.invoice_number}",
            f"Invoice {inv.invoice_number} for {inv.customer.name} was due on {inv.due_date}. Balance: Rs.{inv.pending_amount}.",
            category=Notification.Category.PAYMENT,
            link=f"/finance/invoices/{inv.pk}/",
            roles=[User.Role.ADMIN, User.Role.ACCOUNTANT],
            unique_key_prefix=f"inv:{inv.pk}:overdue:{inv.due_date}",
            send_email=True,
        ))
        if inv.customer.user_id and inv.customer.user.email:
            if notify_user(
                inv.customer.user,
                f"Payment Reminder: Invoice {inv.invoice_number}",
                f"Invoice {inv.invoice_number} was due on {inv.due_date}. Outstanding balance: Rs.{inv.pending_amount}.",
                category=Notification.Category.PAYMENT,
                link=f"/customer-portal/invoices/{inv.pk}/",
                organization=inv.organization,
                unique_key=f"invcust:{inv.pk}:overdue:{inv.due_date}",
                send_email=True,
            ):
                created += 1

    # 5. Smart Rule-Based Vehicle Maintenance Predictions
    try:
        from maintenance.predictor import run_maintenance_prediction_alerts
        orgs = [organization] if organization is not None else list(
            vehicles_qs.values_list('organization_id', flat=True).distinct()
        )
        from organizations.models import Organization
        for o in orgs:
            org_obj = o if hasattr(o, 'pk') else Organization.objects.filter(pk=o).first()
            if org_obj:
                created += run_maintenance_prediction_alerts(organization=org_obj)
    except Exception as exc:
        logger.warning('Failed to generate maintenance prediction reminders: %s', exc)

    return created
