"""Alpha SMS (https://www.alpha.net.bd/SMS/API/) for the first, test-only phase.

Documented contract used here:
  send     POST https://api.sms.net.bd/sendsms  form fields api_key, msg, to [, sender_id]  -> {"error":0,"msg":..,"data":{"request_id":N}}
  report   GET  https://api.sms.net.bd/report/request/{id}/?api_key=...                      -> data.request_status, data.recipients[].status
  balance  GET  https://api.sms.net.bd/user/balance/?api_key=...                            (used only as a connection check)
`error` 0 is success; anything else is a failure (400/403/404/405/409 common, 410-417/420 send errors).

Hard rules, enforced here and not in the screen:
  * the only recipient ever used is the configured test number; no client/owner/driver number is read anywhere;
  * test mode must be on; at most HARD_REQUEST_CAP (6) send attempts are ever made, failed ones included, counted
    atomically *before* the HTTP call so a crash or a restart cannot give a free attempt; no automatic retry;
  * one decision per duty per event (database unique constraint);
  * the API key never reaches a response, a log line or a stored response body.
"""
import base64
import hashlib
import json
import logging
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from django.conf import settings
from django.db import IntegrityError, close_old_connections, transaction
from django.db.models import F
from django.utils import timezone
from ..models import Duty, SmsConfig, SmsLog
from ..models.sms import HARD_REQUEST_CAP

log = logging.getLogger(__name__)
SEND_URL = 'https://api.sms.net.bd/sendsms'
REPORT_URL = 'https://api.sms.net.bd/report/request/{id}/'
BALANCE_URL = 'https://api.sms.net.bd/user/balance/'
TIMEOUT = 10
ERROR_TEXT = {
    400: 'Missing or invalid parameter', 403: 'No permission for this request', 404: 'Resource not found', 405: 'API key missing or not authorised',
    409: 'Unknown error at Alpha', 410: 'Account expired', 411: 'Reseller account expired or suspended', 412: 'Invalid schedule',
    413: 'Invalid Sender ID', 414: 'Message is empty', 415: 'Message is too long', 416: 'No valid number found', 417: 'Insufficient balance', 420: 'Content blocked',
}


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
    """01XXXXXXXXX / 8801XXXXXXXXX / +8801XXXXXXXXX -> 8801XXXXXXXXX, or '' when it is not a Bangladesh mobile number."""
    d = re.sub(r'[\s\-()+]', '', raw or '')
    if d.startswith('00880'):
        d = d[2:]
    if re.fullmatch(r'01[3-9]\d{8}', d):
        d = '88' + d
    return d if re.fullmatch(r'8801[3-9]\d{8}', d) else ''


def get_config(org) -> SmsConfig:
    return SmsConfig.objects.get_or_create(organization=org)[0]


def view(cfg) -> dict:
    _, source = get_api_key(cfg)
    cap = min(cfg.max_requests, HARD_REQUEST_CAP)
    return {
        'provider': 'Alpha SMS', 'keyConfigured': source != 'none', 'keySource': source,
        'testRecipient': cfg.test_recipient, 'testMode': cfg.test_mode,
        'maxRequests': cap, 'requestsUsed': cfg.requests_used, 'remaining': max(cap - cfg.requests_used, 0),
        'connection': {'status': 'not_checked' if cfg.last_check_ok is None else ('connected' if cfg.last_check_ok else 'failed'),
                       'checkedAt': cfg.last_check_at.isoformat() if cfg.last_check_at else None, 'message': cfg.last_check_msg},
    }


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


def _failure(data, status, terr=''):
    """Error text for a transport failure or an Alpha error response, '' on success."""
    if terr:
        return terr
    e = _api_error(data, status)
    return e[1] if e else ''


def _api_error(data, status):
    """(code, text) when the response is a failure, else None."""
    if not isinstance(data, dict):
        return (status or 0, f'Unreadable response from Alpha (HTTP {status})')
    code = data.get('error')
    try:
        code = int(code)
    except (TypeError, ValueError):
        code = -1
    if code == 0:
        return None
    return code, f'{ERROR_TEXT.get(code, "Alpha rejected the request")} (error {code}): {data.get("msg", "")}'.strip()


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
    cfg.save(update_fields=['last_check_at', 'last_check_ok', 'last_check_msg'])
    return view(cfg)


# ── sending ──────────────────────────────────────────────────────────────────
def _preconditions(cfg):
    if not cfg.test_mode:
        raise SmsBlocked('live_mode_off', 'Test Mode is off. This phase only sends to the test recipient with Test Mode on.')
    to = normalize_number(cfg.test_recipient)
    if not to:
        raise SmsBlocked('no_recipient', 'Save a valid Test Recipient mobile number first.')
    key, _ = get_api_key(cfg)
    if not key:
        raise SmsBlocked('no_key', 'No API key is configured.')
    if cfg.requests_used >= min(cfg.max_requests, HARD_REQUEST_CAP):
        raise SmsBlocked('limit_reached', f'The {min(cfg.max_requests, HARD_REQUEST_CAP)}-request test limit has been used. No more SMS will be sent.')
    return to, key


def _submit(log_row, cfg, to, key):
    """Count the attempt, make exactly one API call, record the outcome. Never retries."""
    cap = min(cfg.max_requests, HARD_REQUEST_CAP)
    reserved = SmsConfig.objects.filter(pk=cfg.pk, requests_used__lt=cap).update(requests_used=F('requests_used') + 1) == 1
    if not reserved:
        log_row.state, log_row.error = SmsLog.State.SKIPPED, f'Request limit ({cap}) reached; nothing was sent.'
        log_row.save(update_fields=['state', 'error'])
        return log_row
    log_row.counted = True
    log_row.save(update_fields=['counted'])
    fields = {'api_key': key, 'msg': log_row.message, 'to': to}   # no sender_id: none is configured and none is invented
    status, data, raw, terr = _post(SEND_URL, fields, key)
    log_row.http_status, log_row.api_response = status, raw
    err = _failure(data, status, terr)
    if isinstance(data, dict):
        log_row.api_msg = str(data.get('msg', ''))[:300]
        try:
            log_row.api_error_code = int(data.get('error'))
        except (TypeError, ValueError):
            pass
    if err:
        log_row.state, log_row.error = SmsLog.State.REJECTED, err
    else:
        rid = (data.get('data') or {}).get('request_id') if isinstance(data.get('data'), dict) else None
        log_row.state, log_row.request_id = SmsLog.State.SUBMITTED, str(rid or '')
    log_row.save()
    return log_row


def send_test(org, user=None) -> SmsLog:
    cfg = get_config(org)
    to, key = _preconditions(cfg)
    row = SmsLog.objects.create(organization=org, event='test', recipient=to, state=SmsLog.State.QUEUED,
                                message='TASIN ENTERPRISE: Test SMS. If you can read this, the Alpha SMS connection works.')
    return _submit(row, cfg, to, key)


def duty_message(duty) -> str:
    return (f'TASIN ENTERPRISE: New car rental confirmed. Vehicle: {duty.vehicle_reg or "N/A"}. '
            f'Driver: {duty.driver_name or "N/A"}. Booking Date: {duty.date.isoformat()}.')


def on_duty_created(duty_pk: int) -> SmsLog | None:
    """Called once, after a duty is created. Records exactly one decision for the duty; sends at most one SMS, to the test number."""
    duty = Duty.objects.filter(pk=duty_pk).first()
    if not duty:
        return None
    cfg = get_config(duty.organization)
    try:
        with transaction.atomic():
            row = SmsLog.objects.create(organization=duty.organization, event='duty_created', duty=duty, duty_code=duty.duty_id,
                                        message=duty_message(duty), state=SmsLog.State.QUEUED)
    except IntegrityError:
        return None   # this duty already has its one decision
    try:
        to, key = _preconditions(cfg)
    except SmsBlocked as b:
        row.state, row.error = SmsLog.State.SKIPPED, b.message
        row.save(update_fields=['state', 'error'])
        return row
    row.recipient = to
    row.save(update_fields=['recipient'])
    return _submit(row, cfg, to, key)


def schedule_duty_sms(duty_pk: int):
    """Run after the duty's transaction commits, off the request thread (inline under tests). Failures never reach the duty workflow."""
    def run():
        try:
            on_duty_created(duty_pk)
        except Exception:
            log.exception('SMS for duty %s failed unexpectedly', duty_pk)   # message holds no key: it is never put in an exception
        finally:
            if settings.NOTICE_DELIVERY == 'thread':
                close_old_connections()
    if settings.NOTICE_DELIVERY == 'thread':
        transaction.on_commit(lambda: threading.Thread(target=run, daemon=True).start())
    else:
        transaction.on_commit(run)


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


def history(org, limit=100):
    out = []
    for r in SmsLog.objects.filter(organization=org)[:limit]:
        out.append({
            'id': r.pk, 'createdAt': r.created_at.isoformat(), 'event': r.event, 'dutyId': r.duty_code, 'recipient': r.recipient, 'message': r.message,
            'state': r.state, 'counted': r.counted, 'requestId': r.request_id, 'apiMsg': r.api_msg, 'apiErrorCode': r.api_error_code,
            'httpStatus': r.http_status, 'apiResponse': r.api_response, 'error': r.error,
            'deliveryState': r.delivery_state, 'deliveryRaw': r.delivery_raw,
            'deliveryCheckedAt': r.delivery_checked_at.isoformat() if r.delivery_checked_at else None,
        })
    return out
