"""
HTTPS transactional email backend for Smart-TMS (Brevo v3 API over port 443).

Used on hosting environments such as Render Free where outbound SMTP ports
(25, 465, 587) are blocked. Local development continues using Django's SMTP
or console email backend configured via `.env`.
"""

import base64
from email.utils import getaddresses, parseaddr
import json
import logging
import urllib.error
import urllib.request

from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend

logger = logging.getLogger(__name__)


def _format_address(raw_addr):
    name, email_addr = parseaddr((raw_addr or '').strip())
    if not email_addr:
        return None
    entry = {'email': email_addr}
    if name:
        entry['name'] = name
    return entry


def _format_address_list(raw_list):
    results = []
    for name, email_addr in getaddresses(raw_list or []):
        clean_email = (email_addr or '').strip()
        if not clean_email:
            continue
        entry = {'email': clean_email}
        if name:
            entry['name'] = name.strip()
        results.append(entry)
    return results


class BrevoAPIEmailBackend(BaseEmailBackend):
    """Django EmailBackend dispatching messages via Brevo's HTTPS API (port 443)."""

    def __init__(self, fail_silently=False, **kwargs):
        super().__init__(fail_silently=fail_silently, **kwargs)
        self.api_key = (getattr(settings, 'BREVO_API_KEY', '') or '').strip()
        self.api_url = (
            getattr(settings, 'BREVO_API_URL', '') or 'https://api.brevo.com/v3/smtp/email'
        ).strip()
        self.timeout = int(getattr(settings, 'EMAIL_TIMEOUT', 10) or 10)

    def _build_payload(self, message):
        sender = _format_address(message.from_email or getattr(settings, 'DEFAULT_FROM_EMAIL', ''))
        if not sender:
            raise ValueError('A valid sender email (DEFAULT_FROM_EMAIL) is required for Brevo API.')

        to_list = _format_address_list(message.to)
        if not to_list:
            raise ValueError('At least one recipient email address is required.')

        payload = {
            'sender': sender,
            'to': to_list,
            'subject': str(message.subject or ''),
        }
        if message.body:
            payload['textContent'] = str(message.body)

        html_content = ''
        for content, mimetype in getattr(message, 'alternatives', ()) or ():
            if mimetype == 'text/html' and content:
                html_content = str(content)
                break
        if html_content:
            payload['htmlContent'] = html_content
        elif not payload.get('textContent'):
            payload['textContent'] = ' '

        cc_list = _format_address_list(getattr(message, 'cc', ()))
        if cc_list:
            payload['cc'] = cc_list

        bcc_list = _format_address_list(getattr(message, 'bcc', ()))
        if bcc_list:
            payload['bcc'] = bcc_list

        reply_to_list = _format_address_list(getattr(message, 'reply_to', ()))
        if reply_to_list:
            payload['replyTo'] = reply_to_list[0]

        attachments = []
        for item in getattr(message, 'attachments', ()) or ():
            if isinstance(item, tuple) and len(item) >= 2:
                filename, raw_content = item[0], item[1]
                content_bytes = (
                    raw_content.encode('utf-8')
                    if isinstance(raw_content, str)
                    else bytes(raw_content)
                )
                attachments.append({
                    'name': str(filename or 'attachment'),
                    'content': base64.b64encode(content_bytes).decode('ascii'),
                })
        if attachments:
            payload['attachment'] = attachments

        return payload

    def _sanitize_error(self, text):
        msg = str(text or '')
        if self.api_key and self.api_key in msg:
            msg = msg.replace(self.api_key, '***')
        return msg[:500]

    def send_messages(self, email_messages):
        if not email_messages:
            return 0
        if not self.api_key:
            err = RuntimeError('Brevo API key (BREVO_API_KEY) is not configured.')
            if not self.fail_silently:
                raise err
            logger.warning('%s', err)
            return 0

        sent_count = 0
        for message in email_messages:
            try:
                payload = self._build_payload(message)
                data = json.dumps(payload).encode('utf-8')
                req = urllib.request.Request(
                    self.api_url,
                    data=data,
                    headers={
                        'api-key': self.api_key,
                        'Content-Type': 'application/json',
                        'Accept': 'application/json',
                        'User-Agent': 'Smart-TMS/1.0',
                    },
                    method='POST',
                )
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    if 200 <= resp.status < 300:
                        sent_count += 1
                    else:
                        raise RuntimeError(f'Brevo API returned unexpected HTTP {resp.status}.')
            except urllib.error.HTTPError as exc:
                detail = ''
                try:
                    raw_err = exc.read().decode('utf-8', errors='replace')
                    parsed = json.loads(raw_err)
                    detail = parsed.get('message') or parsed.get('code') or raw_err
                except Exception:
                    detail = str(exc.reason or exc.code)
                safe_err = self._sanitize_error(f'Brevo API HTTP {exc.code}: {detail}')
                if not self.fail_silently:
                    raise RuntimeError(safe_err) from exc
                logger.warning('%s', safe_err)
            except Exception as exc:
                safe_err = self._sanitize_error(f'Brevo API delivery error: {exc}')
                if not self.fail_silently:
                    raise RuntimeError(safe_err) from exc
                logger.warning('%s', safe_err)

        return sent_count
