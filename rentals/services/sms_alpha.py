"""Alpha SMS (https://www.alpha.net.bd/SMS/API/) notifications for clients and drivers.

Documented contract used here:
  send     POST https://api.sms.net.bd/sendsms  form fields api_key, msg, to [, sender_id]  -> {"error":0,"msg":..,"data":{"request_id":N}}
  report   GET  https://api.sms.net.bd/report/request/{id}/?api_key=...                      -> data.request_status, data.recipients[].status
  balance  GET  https://api.sms.net.bd/user/balance/?api_key=...                            (connection check + balance; sends nothing)
`error` 0 is success; anything else is a failure (400/403/404/405/409 common, 410-417/420 send errors).

Business events (separate on purpose):
  client_booking      a new duty/booking is created and confirmed (status Scheduled or Running)         -> the client
  driver_assignment   a driver is newly set on a confirmed duty: at creation, or later replacing/adding   -> that driver
Nothing else sends: views, refreshes, other edits and re-saving the same driver never reach this module.

Hard rules, enforced here and not in the screen:
  * Disabled mode (or the master switch off) sends nothing; Test mode sends every message to the configured test number only;
    Live mode needs the server flag SMS_LIVE_ALLOWED, an explicit admin confirmation, and is never the default;
  * a missing/invalid registered number skips that one SMS with a recorded reason; no fallback to any other number;
  * test mode: at most HARD_REQUEST_CAP (6) send attempts ever, failed ones included, counted atomically *before* the HTTP call
    (a crash or restart cannot give a free attempt). No automatic retry, ever (a timeout may still have submitted the SMS);
  * one decision per business event (unique `dedupe_key`), claimed before anything is sent;
  * the API key never reaches a response, a log line or a stored response body.
"""
import base64
import hashlib
import json
import logging
import math
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from django.conf import settings
from django.db import IntegrityError, close_old_connections, transaction
from django.db.models import F, Q
from django.utils import timezone
from ..models import Duty, SmsConfig, SmsLog
from ..models.sms import HARD_REQUEST_CAP

log = logging.getLogger(__name__)
SEND_URL = 'https://api.sms.net.bd/sendsms'
REPORT_URL = 'https://api.sms.net.bd/report/request/{id}/'
BALANCE_URL = 'https://api.sms.net.bd/user/balance/'
TIMEOUT = 10
LIVE_PHRASE = 'ENABLE LIVE SMS'
EVENT_CLIENT, EVENT_DRIVER, EVENT_TEST = 'client_booking', 'driver_assignment', 'test'
CONFIRMED = ('Scheduled', 'Running')      # a duty in any other status is not a confirmed booking
ERROR_TEXT = {
    400: 'Missing or invalid parameter', 403: 'No permission for this request', 404: 'Resource not found', 405: 'API key missing or not authorised',
    409: 'Unknown error at Alpha', 410: 'Account expired', 411: 'Reseller account expired or suspended', 412: 'Invalid schedule',
    413: 'Invalid Sender ID', 414: 'Message is empty', 415: 'Message is too long', 416: 'No valid number found', 417: 'Insufficient balance', 420: 'Content blocked',
}

# ── templates ────────────────────────────────────────────────────────────────
# {placeholder} is replaced from the database. [ ... ] marks an optional part: it is dropped completely when any placeholder
# inside it is empty, so a missing driver/time/location never leaves "None", "undefined" or a dangling label.
DEFAULT_TEMPLATES = {
    'client': ('TASIN ENTERPRISE: Dear {client_name}, your booking {booking_reference} is confirmed. Vehicle: {vehicle_registration}'
               '[. Driver: {driver_name}][, {driver_phone}]. Date: {booking_date}[, Time: {pickup_time}]. Thank you.'),
    'driver': ('TASIN ENTERPRISE: Dear {driver_name}, new duty {duty_reference} assigned.[ Client: {client_name}.] Vehicle: {vehicle_registration}.'
               ' Date: {duty_date}[, Time: {pickup_time}].[ Pickup: {pickup_location}.][ Destination: {destination}.]'),
}
PLACEHOLDERS = ('client_name', 'booking_reference', 'duty_reference', 'vehicle_registration', 'driver_name', 'driver_phone',
                'booking_date', 'duty_date', 'pickup_time', 'pickup_location', 'destination')
DEMO_VALUES = {
    'client_name': 'Rahim Uddin', 'booking_reference': 'DTY-101', 'duty_reference': 'DTY-101', 'vehicle_registration': 'DHAKA METRO GA 11-2233',
    'driver_name': 'Karim Mia', 'driver_phone': '01711000002', 'booking_date': '25 Dec 2026', 'duty_date': '25 Dec 2026',
    'pickup_time': '09:30', 'pickup_location': 'Gulshan 2, Dhaka', 'destination': 'Hazrat Shahjalal Airport',
}
_PH = re.compile(r'\{(\w+)\}')
_OPT = re.compile(r'\[([^\[\]]*)\]')
MAX_CHARS = 800   # Alpha: long SMS up to 800 characters

_GSM7 = set("@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà")
_GSM7_EXT = set('^{}\\[~]|€')


def unknown_placeholders(template: str) -> list[str]:
    return sorted({n for n in _PH.findall(template or '') if n not in PLACEHOLDERS})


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


def effective_template(cfg, kind: str) -> str:
    return ((cfg.client_template if kind == 'client' else cfg.driver_template) or '').strip() or DEFAULT_TEMPLATES[kind]


def preview(template: str, kind: str) -> dict:
    tpl = (template or '').strip() or DEFAULT_TEMPLATES[kind]
    text = render(tpl, DEMO_VALUES)
    out = {'text': text, 'unknown': unknown_placeholders(tpl), **sms_stats(text)}
    if kind == 'client':   # what a client sees when no driver is assigned yet
        out['textNoDriver'] = render(tpl, {**DEMO_VALUES, 'driver_name': '', 'driver_phone': ''})
    return out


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
    if env:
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
    d = re.sub(r'[\s\-().]', '', raw or '')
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
        'enabled': cfg.enabled, 'mode': cfg.mode, 'effectiveMode': effective_mode(cfg),
        'testRecipient': cfg.test_recipient, 'testMode': cfg.mode == SmsConfig.Mode.TEST,
        'notifyClientBooking': cfg.notify_client_booking, 'notifyDriverAssignment': cfg.notify_driver_assignment,
        'liveAllowedByServer': live_allowed(), 'liveConfirmedAt': cfg.live_confirmed_at.isoformat() if cfg.live_confirmed_at else None,
        'livePhrase': LIVE_PHRASE,
        'clientTemplate': (cfg.client_template or '').strip() or DEFAULT_TEMPLATES['client'], 'driverTemplate': (cfg.driver_template or '').strip() or DEFAULT_TEMPLATES['driver'],
        'defaultTemplates': DEFAULT_TEMPLATES, 'placeholders': list(PLACEHOLDERS),
        'maxRequests': cap, 'requestsUsed': cfg.requests_used, 'remaining': max(cap - cfg.requests_used, 0), 'balance': cfg.last_balance,
        'connection': {'status': 'not_checked' if cfg.last_check_ok is None else ('connected' if cfg.last_check_ok else 'failed'),
                       'checkedAt': cfg.last_check_at.isoformat() if cfg.last_check_at else None, 'message': cfg.last_check_msg},
    }


def effective_mode(cfg) -> str:
    """What will really happen: 'disabled' unless the master switch is on and the mode is test, or live with every live guard satisfied."""
    if not cfg.enabled or cfg.mode == SmsConfig.Mode.DISABLED:
        return 'disabled'
    if cfg.mode == SmsConfig.Mode.LIVE:
        return 'live' if (live_allowed() and cfg.live_confirmed_at) else 'disabled'
    return 'test'


# ── HTTP ─────────────────────────────────────────────────────────────────────
def _call(req, key):
    """(http_status, parsed_json_or_None, raw_text, transport_error). Never raises; the key is scrubbed from everything returned."""
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            status, raw = resp.status, resp.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read().decode('utf-8', 'replace')
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return None, None, '', _scrub(f'Could not reach Alpha SMS: {getattr(e, "reason", e)}', key)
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
    if code == 0:
        return None
    return code, f'{ERROR_TEXT.get(code, "Alpha rejected the request")} (error {code}): {data.get("msg", "")}'.strip()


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
    else:
        SmsConfig.objects.filter(pk=cfg.pk).update(requests_used=F('requests_used') + 1)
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
    if terr:
        err = f'Outcome uncertain, not retried (the SMS may still have been submitted): {terr}'
    if err:
        row.state, row.error = SmsLog.State.REJECTED, err
    else:
        rid = (data.get('data') or {}).get('request_id') if isinstance(data.get('data'), dict) else None
        row.state, row.request_id = SmsLog.State.SUBMITTED, str(rid or '')
    row.save()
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
    return _submit(row, cfg, to, key, capped=True)


# ── events ───────────────────────────────────────────────────────────────────
def _values(duty, client, driver) -> dict:
    return {
        'client_name': (client.name if client else duty.client_name) or '', 'booking_reference': duty.duty_id, 'duty_reference': duty.duty_id,
        'vehicle_registration': duty.vehicle.registration if duty.vehicle_id else duty.vehicle_reg,
        'driver_name': driver.name if driver else '', 'driver_phone': local_number(normalize_number(driver.phone)) if driver else '',
        'booking_date': duty.date.strftime('%d %b %Y'), 'duty_date': duty.date.strftime('%d %b %Y'),
        'pickup_time': duty.start_time, 'pickup_location': duty.pickup_location, 'destination': duty.destination,
    }


def _resolve_party(duty, kind):
    """(party, reason). The registered client/driver of this duty, inside the duty's own organization. No fallback to anyone else."""
    party = duty.client if kind == 'client' else duty.driver
    want = 'customer' if kind == 'client' else 'driver'
    if not party:
        return None, ('No registered client is linked to this booking.' if kind == 'client' else 'No registered driver is assigned to this duty.')
    if party.organization_id != duty.organization_id or party.kind != want:
        return None, f'The linked {kind} record does not belong to this organization or is not a {kind}.'
    return party, ''


def _event(duty, kind, driver_pk=None):
    """Record one decision for (duty, kind) and send at most one SMS. Returns the SmsLog row, or None for a duplicate."""
    cfg = get_config(duty.organization)
    party, reason = _resolve_party(duty, kind)
    event = EVENT_CLIENT if kind == 'client' else EVENT_DRIVER
    key = f'{event}:{duty.pk}' if kind == 'client' else f'{event}:{duty.pk}:{party.pk if party else driver_pk or 0}'
    client = duty.client if (duty.client_id and duty.client.organization_id == duty.organization_id) else None
    driver = party if kind == 'driver' else (duty.driver if (duty.driver_id and duty.driver.organization_id == duty.organization_id and duty.driver.kind == 'driver') else None)
    message = render(effective_template(cfg, kind), _values(duty, client, driver))
    raw_phone = party.phone if party else ''
    try:
        with transaction.atomic():
            row = SmsLog.objects.create(
                organization=duty.organization, event=event, duty=duty, duty_code=duty.duty_id, dedupe_key=key, message=message,
                recipient_type=kind, recipient_name=(party.name if party else (duty.client_name if kind == 'client' else duty.driver_name)) or '',
                intended_number=(raw_phone or '')[:32], state=SmsLog.State.QUEUED)
    except IntegrityError:
        return None   # this event already has its one decision
    mode = effective_mode(cfg)
    row.mode = mode if mode != 'disabled' else (cfg.mode if cfg.mode != 'disabled' else '')
    row.save(update_fields=['mode'])
    if not cfg.enabled or cfg.mode == SmsConfig.Mode.DISABLED:
        return _skip(row, 'SMS notifications are switched off (Disabled mode).')
    if (kind == 'client' and not cfg.notify_client_booking) or (kind == 'driver' and not cfg.notify_driver_assignment):
        return _skip(row, f'The {"Client Booking Confirmation" if kind == "client" else "Driver Duty Assignment"} notification is switched off.')
    if cfg.mode == SmsConfig.Mode.LIVE and mode != 'live':
        return _skip(row, 'Live Recipient Mode is not active: it is locked on this server or has not been confirmed by an admin.')
    if not party:
        return _skip(row, reason)
    intended = normalize_number(party.phone)
    if not party.phone.strip():
        return _skip(row, f'The {kind} has no mobile number on record.')
    if not intended:
        return _skip(row, f'The registered number "{party.phone[:20]}" is not a valid Bangladesh mobile number.')
    row.intended_number = intended
    if mode == 'test':
        to = normalize_number(cfg.test_recipient)    # every message goes to the test number; the real number is never used
        if not to:
            return _skip(row, 'No valid Test Recipient number is saved.')
    else:
        to = intended
    key_, _src = get_api_key(cfg)
    if not key_:
        return _skip(row, 'No API key is configured.')
    row.save(update_fields=['intended_number'])
    return _submit(row, cfg, to, key_, capped=(mode == 'test'))


def on_duty_created(duty_pk: int) -> list:
    """New confirmed booking: one client SMS, plus one driver SMS when a driver is already assigned. Two events, never more."""
    duty = Duty.objects.select_related('organization', 'client', 'driver', 'vehicle').filter(pk=duty_pk).first()
    if not duty or duty.status not in CONFIRMED:
        return []
    out = [_event(duty, 'client')]
    if duty.driver_id:
        out.append(_event(duty, 'driver', duty.driver_id))
    return out


def on_driver_assigned(duty_pk: int, driver_pk: int) -> list:
    """A driver was newly set on an existing confirmed duty. Only that driver is told."""
    duty = Duty.objects.select_related('organization', 'client', 'driver', 'vehicle').filter(pk=duty_pk).first()
    if not duty or duty.status not in CONFIRMED or duty.driver_id != driver_pk:
        return []
    return [_event(duty, 'driver', driver_pk)]


def _run_after_commit(fn, label):
    def run():
        try:
            fn()
        except Exception:
            log.exception('SMS %s failed unexpectedly', label)   # messages carry no key, and the duty is already saved
        finally:
            if settings.NOTICE_DELIVERY == 'thread':
                close_old_connections()
    if settings.NOTICE_DELIVERY == 'thread':
        transaction.on_commit(lambda: threading.Thread(target=run, daemon=True).start())
    else:
        transaction.on_commit(run)


def schedule_duty_created(duty_pk: int):
    _run_after_commit(lambda: on_duty_created(duty_pk), f'for new duty {duty_pk}')


def schedule_driver_assigned(duty_pk: int, driver_pk: int):
    _run_after_commit(lambda: on_driver_assigned(duty_pk, driver_pk), f'for driver {driver_pk} on duty {duty_pk}')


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
    d = data.get('data') or {}
    recips = d.get('recipients') or []
    raw_status = str((recips[0].get('status') if recips else '') or d.get('request_status') or '')[:60]
    low = raw_status.lower()
    if 'deliver' in low and 'undeliver' not in low:
        state = 'delivered'
    elif any(w in low for w in ('fail', 'reject', 'undeliver', 'error', 'expired', 'block')):
        state = 'failed'
    elif low in ('sent', 'complete', 'completed', 'pending', 'queued', 'processing'):
        state = 'sent'    # handed to the carrier; the report does not say it reached the handset
    else:
        state = 'unknown'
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
