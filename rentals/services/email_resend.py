"""Financial and legacy email transport. No message bodies or credentials in logs."""
import logging
import socket
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from django.conf import settings

log = logging.getLogger(__name__)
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
    if settings.EMAIL_FROM_ADDRESS.lower().endswith('@gmail.com'):
        return 'Gmail SMTP'
    return 'Resend'


def configured(org=None):
    if settings.NOTIFY_ORG_ID and str(getattr(org, 'pk', '')) != settings.NOTIFY_ORG_ID:
        return False
    if provider_name() == 'Gmail SMTP':
        return bool(settings.GMAIL_APP_PASSWORD)
    return resend_configured()


def _connect_gmail(port, context):
    """Require verified TLS on both Gmail submission ports, before authentication."""
    if port == 465:
        return smtplib.SMTP_SSL('smtp.gmail.com', port, timeout=settings.EMAIL_TIMEOUT, context=context)
    smtp = smtplib.SMTP('smtp.gmail.com', port, timeout=settings.EMAIL_TIMEOUT)
    try:
        smtp.ehlo()
        smtp.starttls(context=context)
        return smtp
    except Exception:
        smtp.close()
        raise


def _connection_error(exc, stage, port, *, fallback=False):
    # Raw exceptions and SMTP replies can contain addresses or credentials.
    code = type(exc).__name__
    log.warning('Gmail SMTP stage=%s port=%s timeout=%s error=%s errno=%s fallback=%s',
                stage, port, settings.EMAIL_TIMEOUT, code, getattr(exc, 'errno', None), fallback)
    if stage == 'submission':
        return EmailResult(False, 'gmail', error='Gmail connection lost during submission. Acceptance unknown.',
                           uncertain=True, code=code)
    if isinstance(exc, ssl.SSLCertVerificationError):
        return EmailResult(False, 'gmail', error='Gmail TLS certificate verification failed.', code=code)
    if isinstance(exc, socket.gaierror):
        reason = 'Gmail hostname lookup failed.'
    elif isinstance(exc, TimeoutError):
        reason = f'Gmail {stage} timed out on port {port}.'
    elif isinstance(exc, ConnectionRefusedError):
        reason = f'Gmail connection refused on port {port}.'
    elif isinstance(exc, smtplib.SMTPNotSupportedError):
        return EmailResult(False, 'gmail', error=f'Gmail does not support the required {stage} on port {port}.',
                           code=code)
    else:
        reason = f'Gmail connection interrupted during {stage} on port {port}.'
    return EmailResult(False, 'gmail', error=reason, temporary=True, code=code)


def _gmail(to, subject, text, html, reply_to, sender):
    smtp = None
    port = settings.GMAIL_SMTP_PORT
    stage = 'connection'
    try:
        mail = EmailMessage()
        mail['From'] = formataddr((sender, settings.EMAIL_FROM_ADDRESS))
        mail['To'], mail['Subject'], mail['Message-ID'] = to, subject, make_msgid()
        if reply_to:
            mail['Reply-To'] = reply_to
        mail.set_content(text)
        if html:
            mail.add_alternative(html, subtype='html')
        context = ssl.create_default_context()
        if port not in (465, 587):
            return EmailResult(False, 'gmail', error='Gmail requires port 465 or 587.')
        try:
            smtp = _connect_gmail(port, context)
        except (smtplib.SMTPNotSupportedError, smtplib.SMTPResponseException):
            raise
        except OSError as exc:
            # No login or submission yet. The alternate must independently pass
            # TLS hostname and certificate validation with the same trust policy.
            _connection_error(exc, stage, port, fallback=True)
            port = 587 if port == 465 else 465
            smtp = _connect_gmail(port, context)
        stage = 'authentication'
        smtp.login(settings.EMAIL_FROM_ADDRESS, settings.GMAIL_APP_PASSWORD)
        stage = 'submission'
        smtp.send_message(mail, from_addr=settings.EMAIL_FROM_ADDRESS, to_addrs=[to])
        return EmailResult(True, 'gmail', str(mail['Message-ID']), code='250')
    except smtplib.SMTPAuthenticationError as exc:
        return EmailResult(False, 'gmail', error='Gmail authentication failed. Check the app password.', code=str(exc.smtp_code))
    except (smtplib.SMTPRecipientsRefused, smtplib.SMTPResponseException) as exc:
        code = next(iter(exc.recipients.values()))[0] if isinstance(exc, smtplib.SMTPRecipientsRefused) else exc.smtp_code
        return EmailResult(False, 'gmail', error=f'Gmail declined the message (SMTP {code}).', temporary=400 <= code < 500, code=str(code))
    except OSError as exc:
        return _connection_error(exc, stage, port)
    except ValueError:
        return EmailResult(False, 'gmail', error='Invalid email headers.')
    finally:
        if smtp:
            try:
                smtp.close()
            except OSError:
                pass


def resend_configured() -> bool:
    return bool(settings.RESEND_API_KEY and settings.EMAIL_FROM_ADDRESS)

def send_email(to: str, subject: str, text: str, html: str = '', reply_to: str = '', from_name: str = '') -> EmailResult:
    """Send one email. Never raises on a provider failure: the caller records `error` and keeps the notice retryable."""
    if not to:
        return EmailResult(False, 'none', error='No recipient address.')
    if not (settings.GMAIL_APP_PASSWORD if provider_name() == 'Gmail SMTP' else resend_configured()):
        return EmailResult(False, 'none', error='Email provider not configured.')
    sender = re.sub(r'[<>\r\n"]', '', from_name or settings.EMAIL_FROM_NAME)   # no header injection through the display name
    if provider_name() == 'Gmail SMTP':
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
