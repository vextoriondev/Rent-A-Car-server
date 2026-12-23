"""Alpha SMS (https://www.alpha.net.bd/SMS/API/): transport, key handling, test-mode request budget and delivery reports.

Documented contract used here:
  send     POST https://api.sms.net.bd/sendsms  form fields api_key, msg, to [, sender_id, content_id] -> {"error":0,"data":{"request_id":N}}
  report   GET  https://api.sms.net.bd/report/request/{id}/?api_key=...  -> data.request_status, data.recipients[].status
  balance  GET  https://api.sms.net.bd/user/balance/?api_key=...        (connection check; sends nothing)
Business messaging lives in services/finnotify.py. Booking and driver-assignment SMS were removed at the client's request:
nothing here reacts to duties. The API key never reaches a response, a log line or a stored body.
"""
import base64
import hashlib
import json
import logging
import math
import re
import urllib.error
import urllib.parse
import urllib.request
from django.conf import settings
from django.db.models import F, Q
from django.utils import timezone
from ..models import SmsConfig, SmsLog
from . import sms_usage
from ..models.sms import HARD_REQUEST_CAP

log = logging.getLogger(__name__)
SEND_URL = 'https://api.sms.net.bd/sendsms'
REPORT_URL = 'https://api.sms.net.bd/report/request/{id}/'
BALANCE_URL = 'https://api.sms.net.bd/user/balance/'
TIMEOUT = 10
LIVE_PHRASE = 'ENABLE LIVE SMS'
EVENT_TEST = 'test'
ERROR_TEXT = {
    400: 'Missing or invalid parameter', 403: 'No permission for this request', 404: 'Resource not found', 405: 'API key missing or not authorised',
    409: 'Unknown error at Alpha', 410: 'Account expired', 411: 'Reseller account expired or suspended', 412: 'Invalid schedule',
    413: 'Invalid Sender ID', 414: 'Message is empty', 415: 'Message is too long', 416: 'No valid number found', 417: 'Insufficient balance', 420: 'Content blocked',
}

# ── templates ────────────────────────────────────────────────────────────────
# {placeholder} is replaced from real data. [ ... ] marks an optional part, dropped completely when any value inside it is empty.
_PH = re.compile(r'\{(\w+)\}')
_OPT = re.compile(r'\[([^\[\]]*)\]')
MAX_CHARS = 800   # Alpha: long SMS up to 800 characters

_GSM7 = set("@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà")
_GSM7_EXT = set('^{}\\[~]|€')


def render(template: str, values: dict) -> str:
    """Fill a template. Optional [parts] vanish when any of their values is empty; any other empty value becomes 'N/A', never null/undefined."""
    def optional(m):
        names = _PH.findall(m.group(1))
        return '' if any(not str(values.get(n) or '').strip() for n in names) else _PH.sub(lambda x: str(values[x.group(1)]), m.group(1))
    out = _OPT.sub(optional, template)
    out = _PH.sub(lambda m: str(values.get(m.group(1)) or '').strip() or 'N/A', out)
    out = re.sub(r'[ \t]+', ' ', out)
    out = re.sub(r' +([.,])', r'\1', out)
    return out.strip()


def sms_stats(text: str) -> dict:
    """Characters, encoding and the number of SMS segments Alpha will bill (GSM-7: 160/153, Unicode e.g. Bangla: 70/67)."""
    gsm = all(c in _GSM7 or c in _GSM7_EXT for c in text)
    units = sum(2 if c in _GSM7_EXT else 1 for c in text) if gsm else len(text)
    single, multi = (160, 153) if gsm else (70, 67)
    segments = 0 if units == 0 else 1 if units <= single else math.ceil(units / multi)
    return {'chars': len(text), 'encoding': 'GSM-7' if gsm else 'Unicode', 'segments': segments, 'tooLong': len(text) > MAX_CHARS}


class SmsBlocked(Exception):
    """The request was refused before any API call; no attempt was counted."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


# ── key handling ─────────────────────────────────────────────────────────────
def _fernet():
    from cryptography.fernet import Fernet
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(('sms-key:' + settings.SECRET_KEY).encode()).digest()))


def encrypt_key(plain: str) -> str:
    return _fernet().encrypt(plain.encode()).decode()


def get_api_key(cfg) -> tuple[str, str]:
    """(key, source) with source 'environment' | 'database' | 'none'. The environment wins."""
    env = (getattr(settings, 'ALPHA_SMS_API_KEY', '') or '').strip()
    if env and (not settings.NOTIFY_ORG_ID or str(cfg.organization_id) == settings.NOTIFY_ORG_ID):
        return env, 'environment'
    if cfg.api_key_enc:
        try:
            return _fernet().decrypt(cfg.api_key_enc.encode()).decode(), 'database'
        except Exception:
            log.error('Stored SMS key could not be decrypted (SECRET_KEY changed?)')
    return '', 'none'


def _scrub(text, key):
    text = str(text or '')
    return text.replace(key, '***') if key else text


# ── numbers ──────────────────────────────────────────────────────────────────
def normalize_number(raw: str) -> str:
    """01XXXXXXXXX / 8801XXXXXXXXX / +8801XXXXXXXXX / 008801... -> 8801XXXXXXXXX, or '' when it is not a Bangladesh mobile number."""
    d = re.sub(r'[\s\-().]', '', (raw or '').translate(str.maketrans('০১২৩৪৫৬৭৮৯', '0123456789')))
    d = d[1:] if d.startswith('+') else d
    if d.startswith('00880'):
        d = d[2:]
    if re.fullmatch(r'01[3-9]\d{8}', d):
        d = '88' + d
    return d if re.fullmatch(r'8801[3-9]\d{8}', d) else ''


def local_number(norm: str) -> str:
    return '0' + norm[3:] if norm.startswith('880') else norm   # 8801711000002 -> 01711000002


def get_config(org) -> SmsConfig:
    return SmsConfig.objects.get_or_create(organization=org)[0]


def live_allowed() -> bool:
    return bool(getattr(settings, 'SMS_LIVE_ALLOWED', False))


def view(cfg) -> dict:
    _, source = get_api_key(cfg)
    cap = min(cfg.max_requests, HARD_REQUEST_CAP)
    return {
        'provider': 'Alpha SMS', 'keyConfigured': source != 'none', 'keySource': source, 'senderId': cfg.sender_id,
        'enabled': cfg.enabled, 'mode': cfg.mode, 'effectiveMode': effective_mode_for_notify(cfg),
        'testRecipient': cfg.test_recipient, 'testMode': cfg.mode == SmsConfig.Mode.TEST,
        'testRouting': cfg.test_routing, 'approvedNumbers': list(cfg.approved_numbers or []),
        'liveAllowedByServer': live_allowed(), 'liveConfirmedAt': cfg.live_confirmed_at.isoformat() if cfg.live_confirmed_at else None,
        'livePhrase': LIVE_PHRASE,
        'maxRequests': cap, 'requestsUsed': cfg.requests_used, 'remaining': max(cap - cfg.requests_used, 0), 'balance': cfg.last_balance,
        'connection': {'status': 'not_checked' if cfg.last_check_ok is None else ('connected' if cfg.last_check_ok else 'failed'),
                       'checkedAt': cfg.last_check_at.isoformat() if cfg.last_check_at else None, 'message': cfg.last_check_msg},
    }


def effective_mode_for_notify(cfg) -> str:
    """The sending mode that really applies to every channel: 'disabled' unless Test, or Live with every live guard satisfied.
    (`enabled` is the separate SMS master switch; email has its own switch.)"""
    if cfg.mode == SmsConfig.Mode.LIVE:
        return 'live' if (live_allowed() and cfg.live_confirmed_at) else 'disabled'
    return 'test' if cfg.mode == SmsConfig.Mode.TEST else 'disabled'


# ── HTTP ─────────────────────────────────────────────────────────────────────
def _call(req, key):
    """(http_status, parsed_json_or_None, raw_text, transport_error). Never raises; the key is scrubbed from everything returned."""
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            status, raw = resp.status, resp.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read().decode('utf-8', 'replace')
    except (urllib.error.URLError, TimeoutError, OSError):
        return None, None, '', 'Could not reach Alpha SMS. Check the connection.'
    raw = _scrub(raw, key)
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    return status, data, raw[:2000], ''


def _post(url, fields, key):
    body = urllib.parse.urlencode(fields).encode()
    return _call(urllib.request.Request(url, data=body, method='POST', headers={'Content-Type': 'application/x-www-form-urlencoded', 'User-Agent': 'tasin-rentflow/1.0'}), key)


def _get(url, key):
    return _call(urllib.request.Request(f'{url}?{urllib.parse.urlencode({"api_key": key})}', method='GET', headers={'User-Agent': 'tasin-rentflow/1.0'}), key)


def _api_error(data, status):
    """(code, text) when the response is a failure, else None."""
    if not isinstance(data, dict):
        return (status or 0, f'Unreadable response from Alpha (HTTP {status})')
    try:
        code = int(data.get('error'))
    except (TypeError, ValueError):
        code = -1
    if code == 0 and status and 200 <= status < 300:
        return None
    return code, f'{ERROR_TEXT.get(code, "Alpha rejected the request")} (error {code}, HTTP {status}).'


def _failure(data, status, terr=''):
    """Error text for a transport failure or an Alpha error response, '' on success."""
    if terr:
        return terr
    e = _api_error(data, status)
    return e[1] if e else ''


# ── connection check (no SMS is sent, nothing is counted) ───────────────────
def check_connection(org, user=None) -> dict:
    cfg = get_config(org)
    key, _ = get_api_key(cfg)
    if not key:
        raise SmsBlocked('no_key', 'No API key is configured.')
    status, data, _raw, terr = _get(BALANCE_URL, key)
    err = _failure(data, status, terr)
    cfg.last_check_at, cfg.last_check_ok = timezone.now(), not err
    cfg.last_check_msg = (err or 'Alpha SMS reachable and the API key was accepted.')[:300]
    if not err and isinstance(data, dict) and isinstance(data.get('data'), dict):
        cfg.last_balance = str(data['data'].get('balance', ''))[:30]
    cfg.save(update_fields=['last_check_at', 'last_check_ok', 'last_check_msg', 'last_balance'])
    sms_usage.verified_check(cfg, key)
    return view(cfg)


# ── sending ──────────────────────────────────────────────────────────────────
def _submit(row, cfg, to, key, capped):
    """Count the attempt, make exactly one API call, record the outcome. Never retries."""
    if capped:
        cap = min(cfg.max_requests, HARD_REQUEST_CAP)
        reserved = SmsConfig.objects.filter(pk=cfg.pk, requests_used__lt=cap).update(requests_used=F('requests_used') + 1) == 1
        if not reserved:
            row.state, row.error = SmsLog.State.SKIPPED, f'Request limit ({cap}) reached; nothing was sent.'
            row.save(update_fields=['state', 'error'])
            return row

    row.counted, row.recipient = True, to
    row.save(update_fields=['counted', 'recipient'])
    fields = {'api_key': key, 'msg': row.message, 'to': to}
    if cfg.sender_id:
        fields['sender_id'] = cfg.sender_id      # only an approved Sender ID the admin entered; never invented
    status, data, raw, terr = _post(SEND_URL, fields, key)
    row.http_status, row.api_response = status, raw
    err = _failure(data, status, terr)
    if isinstance(data, dict):
        row.api_msg = str(data.get('msg', ''))[:300]
        try:
            row.api_error_code = int(data.get('error'))
        except (TypeError, ValueError):
            pass
    if not err and not (isinstance(data.get('data'), dict) and data['data'].get('request_id')):
        err = 'Outcome uncertain. Alpha did not return a request ID.'
    if terr:
        err = f'Outcome uncertain, not retried (the SMS may still have been submitted): {terr}'
    if err:
        row.state, row.error = SmsLog.State.REJECTED, err
    else:
        rid = (data.get('data') or {}).get('request_id') if isinstance(data.get('data'), dict) else None
        row.state, row.request_id = SmsLog.State.SUBMITTED, str(rid or '')
    row.save()
    if row.state == SmsLog.State.SUBMITTED:
        sms_usage.record(cfg, row.request_id, timezone.now(), row.message)
    return row


def _skip(row, reason):
    row.state, row.error = SmsLog.State.SKIPPED, reason
    row.save(update_fields=['state', 'error'])
    return row


def send_test(org, user=None) -> SmsLog:
    """Manual 'Send Test SMS': only in Test mode, only to the test number, counts against the limit."""
    cfg = get_config(org)
    if not cfg.enabled or cfg.mode != SmsConfig.Mode.TEST:
        raise SmsBlocked('not_test_mode', 'Switch SMS on and choose Test Mode to send a test SMS.')
    to = normalize_number(cfg.test_recipient)
    if not to:
        raise SmsBlocked('no_recipient', 'Save a valid Test Recipient mobile number first.')
    key, _ = get_api_key(cfg)
    if not key:
        raise SmsBlocked('no_key', 'No API key is configured.')
    if cfg.requests_used >= min(cfg.max_requests, HARD_REQUEST_CAP):
        raise SmsBlocked('limit_reached', f'The {min(cfg.max_requests, HARD_REQUEST_CAP)}-request test limit has been used. No more SMS will be sent.')
    row = SmsLog.objects.create(organization=org, event=EVENT_TEST, recipient_type='test', recipient_name='Test recipient', intended_number=to, mode='test',
                                message='TASIN ENTERPRISE: Test SMS. If you can read this, the Alpha SMS connection works.')
    from .finnotify import get_settings
    ns = get_settings(org)
    if (ns.masking_required and not cfg.sender_id) or (cfg.sender_id and not ns.sender_id_approved):
        return _skip(row, 'Confirm an approved Sender ID in notification settings.')
    return _submit(row, cfg, to, key, capped=True)


# ── one provider call, used by the financial notification engine ────────────
def transmit(key, to, message, sender_id='', content_id='') -> dict:
    """Exactly one documented send request -> {error, ambiguous, request_id, raw}. Never retries."""
    fields = {'api_key': key, 'msg': message, 'to': to}
    if sender_id:
        fields['sender_id'] = sender_id      # only an approved Sender ID the admin entered; never invented
    if content_id:
        fields['content_id'] = content_id
    status, data, raw, terr = _post(SEND_URL, fields, key)
    err = _failure(data, status, terr)
    # no readable answer (timeout, dropped connection, garbage) means the provider may still have accepted the SMS
    ambiguous = bool(terr) or (bool(err) and not isinstance(data, dict))
    rid = ''
    if isinstance(data, dict) and isinstance(data.get('data'), dict):
        rid = str(data['data'].get('request_id') or '')
    code = str(data.get('error', ''))[:12] if isinstance(data, dict) else ''
    if not err and not rid:
        err = 'Alpha did not return a request ID.'
        ambiguous = True
    limited = status == 429 and not rid and not terr
    if limited:
        err = 'Alpha rate limit reached.'
    return {'error': err, 'ambiguous': not limited and (ambiguous or bool(err and (rid or not code.isdigit() or code == '0' or (status or 0) >= 500))),
            'temporary': limited, 'code': f'HTTP {status or 0} / {code}', 'request_id': rid, 'raw': raw}


def _report_state(raw_status: str) -> str:
    low = raw_status.strip().lower()
    if low in ('delivered', 'delivered to handset'):
        return 'delivered'
    if any(w in low for w in ('fail', 'reject', 'undeliver', 'not delivered', 'error', 'expired', 'block')):
        return 'failed'
    if low in ('sent', 'complete', 'completed', 'pending', 'queued', 'processing'):
        return 'sent'    # handed to the carrier; the report does not say it reached the handset
    return 'unknown'


def _recipient_status(data, request_id, destination):
    """Only a matching recipient report can confirm delivery or permit a retry."""
    if str(data.get('request_id')) != str(request_id):
        return 'unknown', '', 'The provider report does not match this request.'
    numbers = data.get('recipients') or []
    destination = normalize_number(destination)
    matches = [item for item in numbers if isinstance(item, dict) and destination
               and normalize_number(str(item.get('number') or '')) == destination]
    if len(matches) != 1:
        return 'unknown', '', 'Awaiting a report for this destination.'
    raw = str(matches[0].get('status') or '')[:60]
    return _report_state(raw), raw, ''


def delivery_report(org, request_id, destination):
    """(state, raw_status, error) from Alpha's Report API. Read-only; not counted as an SMS request."""
    key, _ = get_api_key(get_config(org))
    if not key:
        raise SmsBlocked('no_key', 'No API key is configured.')
    status, data, _raw, terr = _get(REPORT_URL.format(id=urllib.parse.quote(str(request_id))), key)
    err = _failure(data, status, terr)
    if err:
        return 'unknown', '', err
    state, raw, reason = _recipient_status(data.get('data') or {}, request_id, destination)
    if not reason:
        sms_usage.reported(org, request_id, data['data'], state)
    return state, raw, reason


# ── delivery report (read-only, not counted as an SMS request) ──────────────
def refresh_delivery(row: SmsLog) -> SmsLog:
    cfg = get_config(row.organization)
    key, _ = get_api_key(cfg)
    if not key:
        raise SmsBlocked('no_key', 'No API key is configured.')
    if not row.request_id:
        raise SmsBlocked('no_request', 'This SMS has no Alpha request id to look up.')
    status, data, raw, terr = _get(REPORT_URL.format(id=urllib.parse.quote(row.request_id)), key)
    err = _failure(data, status, terr)
    row.delivery_checked_at = timezone.now()
    if err:
        row.error = (row.error + ' | ' if row.error else '') + f'Report: {err}'[:300]
        row.save(update_fields=['delivery_checked_at', 'error'])
        return row
    state, raw_status, reason = _recipient_status(data.get('data') or {}, row.request_id, row.recipient)
    if reason:
        row.delivery_checked_at = timezone.now()
        row.save(update_fields=['delivery_checked_at'])
        return row
    sms_usage.reported(row.organization, row.request_id, data['data'], state)
    row.delivery_state, row.delivery_raw = state, raw_status
    row.save(update_fields=['delivery_state', 'delivery_raw', 'delivery_checked_at'])
    return row


def status_of(r) -> str:
    """One word for filters and badges: skipped | failed | delivered | unknown (submitted, delivery not confirmed) | submitted (handed to carrier)."""
    if r.state == 'skipped':
        return 'skipped'
    if r.state == 'rejected' or r.delivery_state == 'failed':
        return 'failed'
    if r.state == 'queued':
        return 'unknown'
    if r.delivery_state == 'delivered':
        return 'delivered'
    return 'submitted' if r.delivery_state == 'sent' else 'unknown'


def row_dict(r) -> dict:
    return {
        'id': r.pk, 'createdAt': r.created_at.isoformat(), 'event': r.event, 'dutyId': r.duty_code,
        'recipientType': r.recipient_type, 'recipientName': r.recipient_name, 'intendedNumber': r.intended_number, 'recipient': r.recipient, 'mode': r.mode,
        'message': r.message, 'state': r.state, 'status': status_of(r), 'counted': r.counted, 'requestId': r.request_id, 'apiMsg': r.api_msg,
        'apiErrorCode': r.api_error_code, 'httpStatus': r.http_status, 'apiResponse': r.api_response, 'error': r.error,
        'deliveryState': r.delivery_state, 'deliveryRaw': r.delivery_raw,
        'deliveryCheckedAt': r.delivery_checked_at.isoformat() if r.delivery_checked_at else None,
    }


def history(org, *, recipient_type='', event='', status='', booking='', date_from=None, date_to=None, q='', limit=200):
    qs = SmsLog.objects.filter(organization=org)
    if recipient_type:
        qs = qs.filter(recipient_type=recipient_type)
    if event:
        qs = qs.filter(event=event)
    if booking:
        qs = qs.filter(duty_code__icontains=booking.strip())
    if date_from:
        qs = qs.filter(created_at__date__gte=date_from)
    if date_to:
        qs = qs.filter(created_at__date__lte=date_to)
    if q:
        qs = qs.filter(Q(recipient_name__icontains=q) | Q(message__icontains=q) | Q(intended_number__icontains=q) | Q(recipient__icontains=q) | Q(request_id__icontains=q))
    rows = [row_dict(r) for r in qs[:1000]]
    if status:
        rows = [r for r in rows if r['status'] == status]
    return rows[:limit]
