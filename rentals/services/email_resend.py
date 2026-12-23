"""Financial and legacy email transport. No message bodies or credentials in logs."""
import base64
import email.errors
import http.client
import threading
import time
import urllib.parse
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from django.conf import settings


RESEND_URL = 'https://api.resend.com/emails'

@dataclass
class EmailResult:
    sent: bool
    provider: str
    message_id: str = ''
    error: str = ''
    temporary: bool = False
    uncertain: bool = False
    code: str = ''


def provider_name():
    return 'Gmail API' if settings.EMAIL_FROM_ADDRESS.lower().endswith('@gmail.com') else 'Resend'


def gmail_configured():
    return bool(settings.GMAIL_CLIENT_ID and settings.GMAIL_CLIENT_SECRET and settings.GMAIL_REFRESH_TOKEN)


def configured(org=None):
    if settings.NOTIFY_ORG_ID and str(getattr(org, 'pk', '')) != settings.NOTIFY_ORG_ID:
        return False
    return gmail_configured() if provider_name() == 'Gmail API' else resend_configured()


_TOKEN_URL = 'https://oauth2.googleapis.com/token'
_SEND_URL = 'https://gmail.googleapis.com/gmail/v1/users/me/messages/send'
_token_lock = threading.Lock()
_access_token = ''
_expires = 0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # Never forward OAuth credentials or bearer tokens.


_google = urllib.request.build_opener(_NoRedirect)
_NETWORK_ERRORS = (OSError, http.client.HTTPException, ValueError)


def _google_post(url, data, headers):
    request = urllib.request.Request(url, data=data, headers=headers)
    with _google.open(request, timeout=settings.EMAIL_TIMEOUT) as response:
        result = json.load(response)
        if not isinstance(result, dict):
            raise ValueError('Invalid response')
        return result


def _access(rejected=None):
    global _access_token, _expires
    with _token_lock:
        if _access_token and _access_token != rejected and time.monotonic() < _expires:
            return _access_token
        _access_token = ''
        body = urllib.parse.urlencode({
            'client_id': settings.GMAIL_CLIENT_ID, 'client_secret': settings.GMAIL_CLIENT_SECRET,
            'grant_type': 'refresh_token', 'refresh_token': settings.GMAIL_REFRESH_TOKEN,
        }).encode()
        data = _google_post(_TOKEN_URL, body, {'Content-Type': 'application/x-www-form-urlencoded'})
        token = data.get('access_token')
        if not isinstance(token, str) or not token:
            raise ValueError('Missing access token')
        _expires = time.monotonic() + int(data.get('expires_in') or 0) - 60
        _access_token = token
        return token


def _gmail(to, subject, text, html, reply_to, sender):
    try:
        mail = EmailMessage()
        mail['From'] = formataddr((sender, settings.EMAIL_FROM_ADDRESS))
        mail['To'], mail['Subject'], mail['Message-ID'] = to, subject, make_msgid()
        if len(mail['To'].addresses) != 1 or mail['To'].addresses[0].addr_spec != to.strip():
            return EmailResult(False, 'gmail', error='Invalid recipient address.')
        if reply_to:
            mail['Reply-To'] = reply_to
        mail.set_content(text)
        if html:
            mail.add_alternative(html, subtype='html')
        payload = json.dumps({'raw': base64.urlsafe_b64encode(mail.as_bytes()).decode('ascii')}).encode()
    except (ValueError, IndexError, email.errors.MessageError):
        return EmailResult(False, 'gmail', error='Invalid email headers.')

    rejected = None
    while True:
        try:
            token = _access(rejected)
        except urllib.error.HTTPError as exc:
            exc.close()
            temporary = exc.code in (408, 429) or exc.code >= 500
            return EmailResult(False, 'gmail', code=str(exc.code), temporary=temporary,
                               error='Google token service unavailable.' if temporary else
                               'Gmail authorization failed. Check OAuth credentials and renew consent.')
        except _NETWORK_ERRORS:
            return EmailResult(False, 'gmail', error='Gmail token refresh failed.', temporary=True)

        try:
            result = _google_post(_SEND_URL, payload, {'Content-Type': 'application/json',
                                                        'Authorization': 'Bearer ' + token})
        except urllib.error.HTTPError as exc:
            with exc:
                if exc.code == 401 and rejected is None:
                    rejected = token  # Explicit rejection. Refresh and retry exactly once.
                    continue
                limited = exc.code == 429
                if exc.code == 403:
                    try:
                        errors = json.load(exc)['error']['errors']
                        limited = any(e['reason'] in ('rateLimitExceeded', 'userRateLimitExceeded') for e in errors)
                    except (KeyError, TypeError, *_NETWORK_ERRORS):
                        pass
                return EmailResult(False, 'gmail', code=str(exc.code), temporary=limited,
                                   uncertain=exc.code >= 500 or exc.code == 408,
                                   error=f'Gmail API returned HTTP {exc.code}.')
        except _NETWORK_ERRORS:
            return EmailResult(False, 'gmail', error='Gmail API acceptance could not be confirmed.', uncertain=True)
        message_id = result.get('id')
        if not isinstance(message_id, str) or not message_id.strip():
            return EmailResult(False, 'gmail', error='Missing Gmail acceptance reference.', uncertain=True)
        return EmailResult(True, 'gmail', message_id, code='200')


def resend_configured() -> bool:
    return bool(settings.RESEND_API_KEY and settings.EMAIL_FROM_ADDRESS)

def send_email(to: str, subject: str, text: str, html: str = '', reply_to: str = '', from_name: str = '') -> EmailResult:
    """Send one email. Never raises on a provider failure: the caller records `error` and keeps the notice retryable."""
    if not to:
        return EmailResult(False, 'none', error='No recipient address.')
    if not (gmail_configured() if provider_name() == 'Gmail API' else resend_configured()):
        return EmailResult(False, 'none', error='Email provider not configured.')
    sender = re.sub(r'[<>\r\n"]', '', from_name or settings.EMAIL_FROM_NAME)   # no header injection through the display name
    if provider_name() == 'Gmail API':
        return _gmail(to, subject, text, html, reply_to, sender)
    body = {'from': f'{sender} <{settings.EMAIL_FROM_ADDRESS}>', 'to': [to], 'subject': subject, 'text': text}
    if html: body['html'] = html
    if reply_to: body['reply_to'] = reply_to
    req = urllib.request.Request(RESEND_URL, data=json.dumps(body).encode(), method='POST',
        headers={'Authorization': f'Bearer {settings.RESEND_API_KEY}', 'Content-Type': 'application/json',
                 'User-Agent': 'rentflow/1.0'})   # Resend's firewall rejects urllib's default User-Agent
    try:
        with urllib.request.urlopen(req, timeout=settings.EMAIL_TIMEOUT) as resp:
            data = json.loads(resp.read() or b'{}')
        if not isinstance(data, dict) or not data.get('id'):
            return EmailResult(False, 'resend', error='Missing acceptance reference.', uncertain=True)
        return EmailResult(True, 'resend', message_id=str(data['id']), code=str(getattr(resp, 'status', 200)))
    except urllib.error.HTTPError as e:
        return EmailResult(False, 'resend', error=f'Resend rejected the email (HTTP {e.code}).',
                           temporary=e.code == 429, uncertain=e.code >= 500 or e.code == 408, code=str(e.code))
    except (ValueError, urllib.error.URLError, TimeoutError, OSError):
        return EmailResult(False, 'resend', error='Could not reach Resend or verify its response.', uncertain=True)
