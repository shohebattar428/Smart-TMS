"""
Cloudinary media storage backend for Smart-TMS.

Routes public marketing/avatar/fleet images through normal Cloudinary delivery
(type="upload") and sensitive operational/compliance documents through
Cloudinary authenticated delivery (type="authenticated"), while supporting
both images and raw documents (PDFs) without altering Django model schemas.
"""

import mimetypes
import os
import time
import urllib.request
import uuid

import cloudinary
import cloudinary.api
import cloudinary.exceptions
import cloudinary.uploader
import cloudinary.utils
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.utils.deconstruct import deconstructible


PUBLIC_MEDIA_PREFIXES = (
    'website/',
    'organizations/logos/',
    'vehicles/images/',
    'profiles/',
    'drivers/photos/',
)

IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp', '.ico', '.svg'}


def is_cloudinary_configured():
    """Return True when all required Cloudinary credentials are set."""
    return bool(
        getattr(settings, 'CLOUDINARY_CLOUD_NAME', '')
        and getattr(settings, 'CLOUDINARY_API_KEY', '')
        and getattr(settings, 'CLOUDINARY_API_SECRET', '')
    )


def configure_cloudinary():
    """Configure the Cloudinary SDK from Django settings without exposing secrets."""
    cloudinary.config(
        cloud_name=settings.CLOUDINARY_CLOUD_NAME,
        api_key=settings.CLOUDINARY_API_KEY,
        api_secret=settings.CLOUDINARY_API_SECRET,
        secure=True,
    )


def normalize_media_name(name):
    return str(name or '').replace('\\', '/').lstrip('/')


def is_private_media_path(name):
    """Fail-closed classification: anything outside explicit public prefixes is private."""
    clean = normalize_media_name(name)
    return not any(clean.startswith(prefix) for prefix in PUBLIC_MEDIA_PREFIXES)


def get_cloudinary_resource_type(name):
    ext = os.path.splitext(normalize_media_name(name))[1].lower()
    return 'image' if ext in IMAGE_EXTENSIONS else 'raw'


def _folder_prefix():
    return (getattr(settings, 'CLOUDINARY_FOLDER', '') or '').strip().strip('/')


def build_cloudinary_public_id_and_format(name):
    """
    Return (public_id, format_str, resource_type, delivery_type) for a stored name.

    - Image assets: public_id omits the file extension; format_str holds the lowercase ext.
    - Raw assets (e.g., PDFs): public_id retains the file extension; format_str is ''.
    """
    clean = normalize_media_name(name)
    folder = _folder_prefix()
    full_path = f'{folder}/{clean}' if folder else clean
    resource_type = get_cloudinary_resource_type(clean)
    delivery_type = 'authenticated' if is_private_media_path(clean) else 'upload'

    if resource_type == 'image':
        stem, ext = os.path.splitext(full_path)
        return stem, ext.lstrip('.').lower(), resource_type, delivery_type
    return full_path, '', resource_type, delivery_type


def get_signed_private_media_url(name, *, expires_seconds=120, download=False):
    """Generate a short-lived signed Cloudinary URL for an authenticated asset."""
    configure_cloudinary()
    public_id, fmt, resource_type, delivery_type = build_cloudinary_public_id_and_format(name)
    expires_at = int(time.time()) + max(30, int(expires_seconds))
    return cloudinary.utils.private_download_url(
        public_id,
        fmt,
        resource_type=resource_type,
        type=delivery_type,
        attachment=bool(download),
        expires_at=expires_at,
    )


@deconstructible
class SmartTMSCloudinaryStorage(Storage):
    """Django 5.2-compatible Cloudinary storage with public/authenticated separation."""

    def get_available_name(self, name, max_length=None):
        clean = normalize_media_name(name)
        if not self.exists(clean):
            return clean
        directory, filename = os.path.split(clean)
        stem, ext = os.path.splitext(filename)
        candidate = f'{stem}_{uuid.uuid4().hex[:8]}{ext}'
        return f'{directory}/{candidate}' if directory else candidate

    def _open(self, name, mode='rb'):
        if 'w' in mode or '+' in mode or 'a' in mode:
            raise NotImplementedError('SmartTMSCloudinaryStorage does not support write mode in open().')
        target_url = (
            get_signed_private_media_url(name, expires_seconds=120, download=False)
            if is_private_media_path(name)
            else self.url(name)
        )
        req = urllib.request.Request(target_url, headers={'User-Agent': 'Smart-TMS/1.0'})
        with urllib.request.urlopen(req, timeout=15) as resp:
            return ContentFile(resp.read(), name=normalize_media_name(name))

    def _save(self, name, content):
        configure_cloudinary()
        clean = normalize_media_name(name)
        public_id, fmt, resource_type, delivery_type = build_cloudinary_public_id_and_format(clean)
        if hasattr(content, 'seek'):
            content.seek(0)
        upload_kwargs = {
            'public_id': public_id,
            'resource_type': resource_type,
            'type': delivery_type,
            'overwrite': False,
            'unique_filename': False,
            'invalidate': True,
        }
        if resource_type == 'image' and fmt:
            upload_kwargs['format'] = fmt
        cloudinary.uploader.upload(content, **upload_kwargs)
        return clean

    def delete(self, name):
        if not name:
            return
        configure_cloudinary()
        public_id, _, resource_type, delivery_type = build_cloudinary_public_id_and_format(name)
        try:
            cloudinary.uploader.destroy(
                public_id,
                resource_type=resource_type,
                type=delivery_type,
                invalidate=True,
            )
        except Exception:
            pass

    def exists(self, name):
        if not name:
            return False
        configure_cloudinary()
        public_id, _, resource_type, delivery_type = build_cloudinary_public_id_and_format(name)
        try:
            cloudinary.api.resource(
                public_id,
                resource_type=resource_type,
                type=delivery_type,
            )
            return True
        except cloudinary.exceptions.NotFound:
            return False
        except Exception:
            return False

    def size(self, name):
        configure_cloudinary()
        public_id, _, resource_type, delivery_type = build_cloudinary_public_id_and_format(name)
        res = cloudinary.api.resource(
            public_id,
            resource_type=resource_type,
            type=delivery_type,
        )
        return int(res.get('bytes') or 0)

    def url(self, name):
        if not name:
            return ''
        configure_cloudinary()
        clean = normalize_media_name(name)
        if is_private_media_path(clean):
            return get_signed_private_media_url(clean, expires_seconds=120, download=False)
        public_id, fmt, resource_type, delivery_type = build_cloudinary_public_id_and_format(clean)
        source = f'{public_id}.{fmt}' if (resource_type == 'image' and fmt) else public_id
        url, _ = cloudinary.utils.cloudinary_url(
            source,
            resource_type=resource_type,
            type=delivery_type,
            sign_url=False,
            secure=True,
        )
        return url

    def content_type(self, name):
        guessed, _ = mimetypes.guess_type(normalize_media_name(name))
        return guessed or 'application/octet-stream'
