import base64
import ipaddress
import logging
import os
import uuid
from decimal import Decimal, InvalidOperation
from django.core.files.base import ContentFile
from django.utils.dateparse import parse_date
from accounts.models import ActivityLog

logger = logging.getLogger(__name__)


ALLOWED_IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}
ALLOWED_DOCUMENT_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.pdf'}
MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB


def validate_uploaded_file(uploaded_file, allowed_extensions=ALLOWED_DOCUMENT_EXTENSIONS, max_bytes=MAX_UPLOAD_BYTES):
    """Validate uploaded file extension and size. Returns (is_valid, error_message)."""
    if not uploaded_file:
        return True, ''
    ext = os.path.splitext(uploaded_file.name)[1].lower()
    if ext not in allowed_extensions:
        allowed_str = ', '.join(sorted(allowed_extensions))
        return False, f'Invalid file type "{ext}". Allowed formats: {allowed_str}.'
    if uploaded_file.size > max_bytes:
        return False, f'File size exceeds {max_bytes // (1024 * 1024)} MB limit.'
    return True, ''


def decode_base64_image(data_url, prefix='signature'):
    """Convert a data:image/png;base64,... string into a Django ContentFile."""
    if not data_url or ',' not in data_url:
        return None
    header, encoded = data_url.split(',', 1)
    if 'image/' not in header:
        return None
    ext = 'png'
    if 'jpeg' in header or 'jpg' in header:
        ext = 'jpg'
    try:
        decoded = base64.b64decode(encoded)
    except Exception:
        return None
    if len(decoded) > MAX_UPLOAD_BYTES:
        return None
    filename = f"{prefix}_{uuid.uuid4().hex[:12]}.{ext}"
    return ContentFile(decoded, name=filename)


def parse_decimal(value, default='0.00'):
    """Safely parse decimal input without floating-point arithmetic."""
    if value is None or str(value).strip() == '':
        return Decimal(default)
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None


def parse_int(value, default=None):
    if value is None or str(value).strip() == '':
        return default
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return None


def parse_date_safe(value, default=None):
    """Parse YYYY-MM-DD date string safely; returns default on blank or invalid input."""
    if value is None:
        return default
    s = str(value).strip()
    if not s:
        return default
    parsed = parse_date(s)
    return parsed if parsed is not None else default


def safe_get_by_pk(queryset, raw_id, **extra):
    """Look up a row by integer PK safely, returning None for blank or non-numeric IDs."""
    pk = parse_int(raw_id)
    if pk is None or pk <= 0:
        return None
    return (queryset.filter(pk=pk, **extra) if extra else queryset.filter(pk=pk)).first()


def get_client_ip(request):
    if not request:
        return None
    xff = request.META.get('HTTP_X_FORWARDED_FOR')
    raw_ip = xff.split(',')[0].strip() if xff else request.META.get('REMOTE_ADDR')
    if not raw_ip:
        return None
    try:
        return str(ipaddress.ip_address(raw_ip.strip()))
    except ValueError:
        return None


def log_activity(request, action, module, description='', obj=None, organization=None, user=None):
    """Record an entry in ActivityLog without breaking the caller on logging errors."""
    actor = user
    if actor is None and request is not None and getattr(request, 'user', None) is not None:
        if request.user.is_authenticated:
            actor = request.user
    org = organization
    if org is None and obj is not None and hasattr(obj, 'organization'):
        org = obj.organization
    if org is None and actor is not None and getattr(actor, 'organization_id', None):
        org = actor.organization

    try:
        ActivityLog.objects.create(
            user=actor,
            organization=org,
            action=action,
            module=module,
            object_id=str(getattr(obj, 'pk', '') or ''),
            object_repr=str(obj)[:255] if obj is not None else '',
            description=description,
            ip_address=get_client_ip(request),
        )
    except Exception as exc:
        logger.warning('Failed to write ActivityLog for module %s: %s', module, exc)
