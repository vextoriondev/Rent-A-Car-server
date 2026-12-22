"""Financial notification API: settings, templates, history, overview, per-payment status and the combined payment.
Everything under tasin-settings/notify needs the `settings` module; the three small routes used by payment screens check
membership plus the module of the money they concern, and expose no contact details."""
import re
from datetime import date
from decimal import Decimal
from typing import List, Literal, Optional
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone
from ninja import Header, Router, Schema
from ninja.errors import HttpError
from ..models import (FinancialEvent, FinancialNotification as N, Garage, IdempotencyRecord, Organization, Party, SmsConfig, Vehicle)
from ..services import fin_templates as T
from ..services import finance as fin
from ..services import finnotify, sms_alpha
from ..services.audit import audit
from ..services.email_resend import configured, provider_name, send_email
from ..services.helpers import fingerprint
from .tasin_auth import authorize_org, tasin_auth, notification_admin

router = Router(auth=tasin_auth)
BASE = '/orgs/{org_id}/tasin-settings/notify'
ROLE_MODULE = {'driver': 'drivers', 'owner': 'owners', 'client': 'clients', 'vendor': 'maintenance'}
CHANNEL_ROLES = ('driver', 'owner', 'client', 'vendor', 'employee', 'admin')


def _org(org_id):
    org = Organization.objects.filter(pk=org_id).first()
    if not org:
        raise HttpError(404, 'Organization not found')
    return org


# ── settings ────────────────────────────────────────────────────────────────
class NotifySettingsIn(Schema):
    email_enabled: Optional[bool] = None
    email_sender_name: Optional[str] = None
    email_reply_to: Optional[str] = None
    test_email: Optional[str] = None
    admin_phone: Optional[str] = None
    admin_email: Optional[str] = None
    driver_contact: Optional[str] = None
    owner_contact: Optional[str] = None
    client_contact: Optional[str] = None
    vendor_contact: Optional[str] = None
    channels: Optional[dict] = None
    categories: Optional[dict] = None
    masking_required: Optional[bool] = None
    sender_id_approved: Optional[bool] = None
    content_id: Optional[str] = None
    live_daily_limit: Optional[int] = None
    live_monthly_limit: Optional[int] = None


FIELDS = ('email_enabled', 'email_sender_name', 'email_reply_to', 'test_email', 'admin_phone', 'admin_email', 'driver_contact', 'owner_contact',
          'client_contact', 'vendor_contact', 'masking_required', 'sender_id_approved', 'content_id', 'live_daily_limit', 'live_monthly_limit')


def _camel(name):
    a, *rest = name.split('_')
    return a + ''.join(x.title() for x in rest)


def _view(org):
    ns, cfg = finnotify.get_settings(org), sms_alpha.get_config(org)
    out = {_camel(f): getattr(ns, f) for f in FIELDS}
    out['channels'] = {r: {c: finnotify.channel_on(ns, r, c) for c in ('sms', 'email')} for r in CHANNEL_ROLES}
    out['categories'] = {k: finnotify.category_on(ns, k) for k in finnotify.CATEGORY_DEFAULTS}
    out['emailProvider'] = {'name': provider_name(), 'configured': configured(org),
                            'lastTestAt': ns.last_email_test_at.isoformat() if ns.last_email_test_at else None,
                            'lastTestOk': ns.last_email_test_ok, 'lastTestMessage': ns.last_email_test_msg}
    warnings = []
    if settings.NOTICE_DELIVERY == 'off':
        warnings.append('Automatic dispatch is paused on this server.')
    if cfg.mode == 'disabled':
        warnings.append('Sending is disabled for both channels. Select a sending mode in SMS settings.')
    elif sms_alpha.effective_mode_for_notify(cfg) == 'disabled':
        warnings.append('Live delivery is locked. Check server permission and Super Admin confirmation.')
    if not cfg.enabled:
        warnings.append('SMS is switched off.')
    if not ns.email_enabled:
        warnings.append('Email is switched off.')
    if ns.masking_required and not (cfg.sender_id and ns.sender_id_approved):
        warnings.append('Masking is required but there is no approved Sender ID: no SMS will be sent until Alpha approves it and you confirm it here.')
    if not ns.admin_phone:
        warnings.append('Add the administrator phone number to receive SMS alerts.')
    if not ns.admin_email:
        warnings.append('Add the administrator email to receive email alerts.')
    out['warnings'] = warnings
    return out


@router.get(BASE)
def get_notify_settings(request, org_id: int):
    return _view(_org(org_id))


@router.put(BASE)
def save_notify_settings(request, org_id: int, payload: NotifySettingsIn):
    org = _org(org_id)
    ns = finnotify.get_settings(org)
    sent = payload.dict(exclude_unset=True)
    before = {f: getattr(ns, f) for f in FIELDS} | {'channels': ns.channels, 'categories': ns.categories}
    for f in FIELDS:
        if f not in sent or sent[f] is None:
            continue
        v = sent[f].strip() if isinstance(sent[f], str) else sent[f]
        if f == 'admin_phone' and v:
            v = sms_alpha.normalize_number(v)
            if not v:
                raise HttpError(422, 'Admin alert number must be a valid Bangladesh mobile number.')
        if f in ('test_email', 'admin_email', 'email_reply_to') and v and not finnotify.valid_email(v):
            raise HttpError(422, f'{f.replace("_", " ").capitalize()} is not a valid email address.')
        if f.endswith('_contact') and v and not re.fullmatch(r'[0-9+\-() ]{3,40}', v):
            raise HttpError(422, 'Contact numbers may contain only digits, spaces, +, -, ( and ).')
        if f == 'email_sender_name' and re.search(r'[<>\r\n"]', v or ''):
            raise HttpError(422, 'The sender name contains characters that are not allowed.')
        if f in ('live_daily_limit', 'live_monthly_limit') and not 0 <= v <= 100000:
            raise HttpError(422, 'Limits must be between 0 and 100000.')
        if f == 'content_id' and len(v) > 40:
            raise HttpError(422, 'Content ID is too long.')
        setattr(ns, f, v)
    if sent.get('channels') is not None:
        merged = dict(ns.channels or {})
        for role, value in sent['channels'].items():
            if role not in CHANNEL_ROLES or not isinstance(value, dict) or set(value) - {'sms', 'email'}:
                raise HttpError(422, 'Unknown role or channel in notification controls.')
            merged[role] = {**merged.get(role, {}), **{k: bool(v) for k, v in value.items()}}
        ns.channels = merged
    if sent.get('categories') is not None:
        if set(sent['categories']) - set(finnotify.CATEGORY_DEFAULTS):
            raise HttpError(422, 'Unknown notification category.')
        ns.categories = {**(ns.categories or {}), **{k: bool(v) for k, v in sent['categories'].items()}}
    ns.updated_by = request.user
    ns.save()
    audit(org, request.user, 'notify.settings', 'notify_settings', ns.pk, before=before,
          after={f: getattr(ns, f) for f in FIELDS} | {'channels': ns.channels, 'categories': ns.categories})
    return _view(org)


@router.post(BASE + '/email-test')
def send_test_email(request, org_id: int):
    org = _org(org_id)
    ns, cfg = finnotify.get_settings(org), sms_alpha.get_config(org)
    if sms_alpha.effective_mode_for_notify(cfg) != 'test':
        raise HttpError(422, 'Choose Test Mode before sending a test email.')
    if not ns.email_enabled:
        raise HttpError(422, 'Switch email notifications on first.')
    if not finnotify.valid_email(ns.test_email):
        raise HttpError(422, 'Save a valid test recipient email first.')
    if not configured(org):
        raise HttpError(422, 'Email provider not configured. No email was sent.')
    now = timezone.now()
    reserved = type(ns).objects.filter(pk=ns.pk, last_email_test_at=ns.last_email_test_at, test_email=ns.test_email, email_enabled=True)
    if (ns.last_email_test_at and (now - ns.last_email_test_at).total_seconds() < 30) or not reserved.update(
            last_email_test_at=now, last_email_test_ok=None, last_email_test_msg='Checking delivery…'):
        raise HttpError(429, 'Wait 30 seconds before sending another test email.')
    p = T.preview('admin.alert')
    r = send_email(ns.test_email, '[TEST] ' + p['subject'], '[TEST] This is a test email.\n\n' + p['text'], html=p['html'],
                   reply_to=ns.email_reply_to, from_name=ns.email_sender_name)
    ns.last_email_test_at, ns.last_email_test_ok = timezone.now(), r.sent
    ns.last_email_test_msg = ('The provider accepted the email (this does not prove it reached the inbox).' if r.sent else r.error)[:300]
    ns.save(update_fields=['last_email_test_at', 'last_email_test_ok', 'last_email_test_msg'])
    audit(org, request.user, 'notify.email.test', 'notify_settings', ns.pk, after={'accepted': r.sent})
    return _view(org)


# ── overview ────────────────────────────────────────────────────────────────
@router.get(BASE + '/overview')
def overview(request, org_id: int):
    org = _org(org_id)
    cfg = sms_alpha.get_config(org)
    now = timezone.localtime()
    day, month = now.replace(hour=0, minute=0, second=0, microsecond=0), now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    today = N.objects.filter(organization=org, created_at__gte=day)
    by = {(r['status']): r['n'] for r in today.values('status').annotate(n=Count('id'))}
    sms_called = N.objects.filter(organization=org, channel='sms', provider_called_at__isnull=False)
    info = _view(org)
    return {
        'warnings': info['warnings'],
        'sms': sms_alpha.view(cfg), 'email': info['emailProvider'], 'mode': sms_alpha.effective_mode_for_notify(cfg), 'selectedMode': cfg.mode,
        'today': {'submitted': by.get('submitted', 0) + by.get('delivered', 0), 'failed': by.get('failed', 0),
                  'pending': by.get('pending', 0) + by.get('processing', 0), 'skipped': by.get('skipped', 0), 'unknown': by.get('unknown', 0),
                  'cancelled': by.get('cancelled', 0),
                  'deliveredSms': N.objects.filter(organization=org, channel='sms', status='delivered', delivered_at__gte=day).count()},
        'estimatedSegments': {'today': sms_called.filter(provider_called_at__gte=day).aggregate(v=Sum('segments'))['v'] or 0,
                              'month': sms_called.filter(provider_called_at__gte=month).aggregate(v=Sum('segments'))['v'] or 0},
        'pendingAll': N.objects.filter(organization=org, status__in=['pending', 'processing']).count(),
    }


# ── templates ───────────────────────────────────────────────────────────────
class TemplateIn(Schema):
    sms: str = ''
    email_subject: str = ''
    email_intro: str = ''


def _tpl(org, key):
    label, role, d_sms, d_subject, d_intro = T.DEFAULTS[key]
    sms, subject, intro, version = T.effective(org, key)
    return {'key': key, 'label': label, 'role': role, 'sms': sms, 'emailSubject': subject, 'emailIntro': intro, 'version': version,
            'defaults': {'sms': d_sms, 'emailSubject': d_subject, 'emailIntro': d_intro}}


def _known(key):
    if key not in T.DEFAULTS:
        raise HttpError(404, 'Unknown template')


@router.get(BASE + '/templates')
def list_templates(request, org_id: int):
    org = _org(org_id)
    return {'placeholders': list(T.PLACEHOLDERS), 'templates': [_tpl(org, k) for k in T.DEFAULTS]}


@router.post(BASE + '/templates/{key}/preview')
def preview_template(request, org_id: int, key: str, payload: TemplateIn):
    _org(org_id)
    _known(key)
    return T.preview(key, payload.sms, payload.email_subject, payload.email_intro)


@router.put(BASE + '/templates/{key}')
def save_template(request, org_id: int, key: str, payload: TemplateIn):
    from ..models import NotifyTemplate
    org = _org(org_id)
    _known(key)
    label, role, d_sms, d_subject, d_intro = T.DEFAULTS[key]
    sms, subject, intro = payload.sms.strip(), payload.email_subject.strip(), payload.email_intro.strip()
    bad = sorted(set(T.unknown(sms) + T.unknown(subject) + T.unknown(intro)))
    if bad:
        raise HttpError(422, 'Unsupported placeholders: ' + ', '.join('{' + b + '}' for b in bad))
    if len(sms) > sms_alpha.MAX_CHARS or len(intro) > 2000 or len(subject) > 200:
        raise HttpError(422, f'Too long: SMS up to {sms_alpha.MAX_CHARS} characters, subject 200, email text 2000.')
    if sms and '{reference}' not in sms:
        raise HttpError(422, 'The SMS template must contain {reference}: every financial message carries its transaction reference.')
    if sms and '{amount}' not in sms:
        raise HttpError(422, 'The SMS template must contain {amount}.')
    row, created = NotifyTemplate.objects.get_or_create(organization=org, key=key, defaults={'version': 1})
    before = {'sms': row.sms, 'subject': row.email_subject, 'intro': row.email_intro, 'version': row.version}
    row.sms = '' if sms == d_sms else sms
    row.email_subject = '' if subject == d_subject else subject
    row.email_intro = '' if intro == d_intro else intro
    row.version = 1 if created else row.version + 1
    row.updated_by = request.user
    row.save()
    audit(org, request.user, 'notify.template', 'notify_template', key, before=before, after={'sms': row.sms, 'subject': row.email_subject, 'intro': row.email_intro, 'version': row.version})
    return _tpl(org, key)


# ── history ─────────────────────────────────────────────────────────────────
def _row(n):
    e = n.event
    return {'id': n.pk, 'eventId': e.pk, 'reference': e.reference, 'originalReference': e.original_reference, 'module': e.module, 'type': e.kind,
            'title': e.title, 'amount': str(e.amount), 'role': n.role, 'audience': n.audience, 'recipientName': n.recipient_name,
            'intended': n.intended, 'destination': n.destination, 'channel': n.channel, 'mode': n.mode, 'templateKey': n.template_key,
            'templateVersion': n.template_version, 'subject': n.subject, 'message': n.message, 'segments': n.segments, 'status': n.status,
            'reason': n.reason, 'attempts': n.attempts, 'retryable': n.retryable and n.status == 'failed', 'providerId': n.provider_id,
            'provider': n.provider, 'providerCode': n.provider_code, 'retryAt': n.retry_at.isoformat() if n.retry_at else None,
            'deliveryRaw': n.delivery_raw, 'createdAt': n.created_at.isoformat(),
            'submittedAt': n.submitted_at.isoformat() if n.submitted_at else None, 'deliveredAt': n.delivered_at.isoformat() if n.delivered_at else None,
            'initiatedBy': e.created_by.username if e.created_by_id else '',
            'canCheckDelivery': n.channel == 'sms' and bool(n.provider_id)}


@router.get(BASE + '/history')
def history(request, org_id: int, date_from: Optional[date] = None, date_to: Optional[date] = None, module: str = '', type: str = '',
            reference: str = '', role: str = '', recipient: str = '', channel: str = '', status: str = '', mode: str = '', page: int = 1, page_size: int = 25):
    org = _org(org_id)
    qs = N.objects.filter(organization=org).select_related('event', 'event__created_by').order_by('-created_at', '-id')
    if date_from:
        qs = qs.filter(created_at__date__gte=date_from)
    if date_to:
        qs = qs.filter(created_at__date__lte=date_to)
    for value, lookup in ((module, 'event__module'), (type, 'event__kind'), (role, 'role'), (channel, 'channel'), (status, 'status'), (mode, 'mode')):
        if value:
            qs = qs.filter(**{lookup: value})
    if reference:
        qs = qs.filter(Q(event__reference__icontains=reference) | Q(event__original_reference__icontains=reference) | Q(event__invoice_number__icontains=reference))
    if recipient:
        qs = qs.filter(Q(recipient_name__icontains=recipient) | Q(intended__icontains=recipient) | Q(destination__icontains=recipient))
    page_size = min(max(page_size, 1), 100)
    total = qs.count()
    page = max(page, 1)
    rows = qs[(page - 1) * page_size: page * page_size]
    kinds = sorted(set(FinancialEvent.objects.filter(organization=org).values_list('kind', flat=True)))
    return {'total': total, 'page': page, 'pageSize': page_size, 'kinds': kinds, 'rows': [_row(n) for n in rows]}


def _mine(org_id, nid):
    n = N.objects.filter(pk=nid, organization_id=org_id).select_related('event', 'event__created_by').first()
    if not n:
        raise HttpError(404, 'Notification not found')
    return n


@router.post(BASE + '/history/{nid}/retry')
def retry_notification(request, org_id: int, nid: int):
    org = _org(org_id)
    n = _mine(org_id, nid)
    if not finnotify.retry(n):
        raise HttpError(409, 'Only a message the provider definitely refused can be retried. Anything possibly sent is never sent again.')
    audit(org, request.user, 'notify.retry', 'financial_notification', n.pk)
    return _row(_mine(org_id, nid))


@router.post(BASE + '/history/{nid}/check')
def check_notification_delivery(request, org_id: int, nid: int):
    _org(org_id)
    n = _mine(org_id, nid)
    try:
        finnotify.check_delivery(n)
    except sms_alpha.SmsBlocked as b:
        raise HttpError(422, b.message)
    return _row(_mine(org_id, nid))


@router.post(BASE + '/process')
def process_now(request, org_id: int):
    """Send anything still queued (for example after a restart). Safe to press twice: each row can be claimed only once."""
    org = _org(org_id)
    finnotify.recover_stale(org=org)
    ids = list(N.objects.filter(finnotify.due(), organization=org, status='pending').values_list('pk', flat=True)[:50])
    finnotify.dispatch(ids)
    return {'processed': len(ids)}


# ── used by payment screens ─────────────────────────────────────────────────
@router.get('/orgs/{org_id}/notify-status')
def notify_status(request, org_id: int, ids: str = ''):
    """What a payment just queued. Only the caller's own events (or any, with settings access). No contact details."""
    org = _org(org_id)
    wanted = [int(x) for x in ids.split(',') if x.isdigit()][:20]
    events = FinancialEvent.objects.filter(organization=org, pk__in=wanted).prefetch_related('notifications')
    admin = notification_admin(request.user, org)
    if not admin:
        events = events.filter(created_by=request.user)
    return [{'eventId': e.pk, 'canViewHistory': admin, 'reference': e.reference, 'title': e.title, 'amount': str(e.amount), 'direction': e.direction,
             'notifications': [{'audience': n.audience, 'role': n.role, 'channel': n.channel, 'status': n.status, 'reason': n.reason, 'mode': n.mode}
                               for n in sorted(e.notifications.all(), key=lambda x: (x.audience != 'party', x.channel != 'sms'))]} for e in events]


@router.get('/orgs/{org_id}/notify-preview')
def notify_preview(request, org_id: int, role: Literal['driver', 'owner', 'client', 'vendor'], party_id: int = 0, garage_id: int = 0):
    """Before submitting: who would be told, on which channel, and why not. Availability only, never the numbers."""
    org = _org(org_id)
    authorize_org(request.user, org, ROLE_MODULE[role], 'view')
    ns, cfg = finnotify.get_settings(org), sms_alpha.get_config(org)
    if role == 'vendor':
        g = Garage.objects.filter(pk=garage_id, organization=org).first()
        if not g:
            raise HttpError(404, 'Garage not found')
        name, phone, email, opt_s, opt_e = g.name, g.mobile, g.email, False, False
    else:
        p = Party.objects.filter(pk=party_id, organization=org, kind={'client': 'customer'}.get(role, role)).first()
        if not p:
            raise HttpError(404, 'Record not found')
        explicit = p.consent_updated_at is not None
        name, phone, email, opt_s, opt_e = p.name, p.phone, p.email, explicit and not p.consent_sms, explicit and not p.consent_email
    rows = []
    for audience in ('party', 'admin'):
        for channel in ('sms', 'email'):
            reason, *_ = finnotify.channel_decision(
                org, ns, cfg, role=role, channel=channel, audience=audience,
                phone=phone if audience == 'party' else ns.admin_phone, email=email if audience == 'party' else ns.admin_email,
                opted_out=(opt_s if channel == 'sms' else opt_e) if audience == 'party' else False)
            rows.append({'audience': audience, 'channel': channel, 'willSend': not reason, 'reason': reason})
    return {'mode': sms_alpha.effective_mode_for_notify(cfg), 'testRouting': cfg.test_routing, 'name': name, 'rows': rows}


# ── combined payment ────────────────────────────────────────────────────────
class BatchItemIn(Schema):
    type: Literal['salary_payout', 'advance', 'fuel_gas', 'owner_payment', 'other_expense']
    amount: Decimal
    label: str = ''
    vehicle_id: Optional[int] = None


class BatchIn(Schema):
    role: Literal['driver', 'owner']
    party_id: int
    date: date
    method: str = 'Cash'
    reference: str = ''
    note: str = ''
    items: List[BatchItemIn]


ALLOWED = {'driver': {'salary_payout', 'advance', 'fuel_gas', 'other_expense'}, 'owner': {'owner_payment', 'other_expense'}}
DEFAULT_LABEL = {'salary_payout': 'Salary', 'advance': 'Advance', 'fuel_gas': 'Fuel/Gas', 'owner_payment': 'Rent/payable payment', 'other_expense': 'Additional expense'}


@router.post('/orgs/{org_id}/payment-batches')
def combined_payment(request, org_id: int, payload: BatchIn, idempotency_key: str = Header(..., alias='Idempotency-Key')):
    """One payment to ONE driver or owner made of several existing operations. All post or none; one reference, one message each."""
    org = _org(org_id)
    authorize_org(request.user, org, ROLE_MODULE[payload.role], 'create')
    types = [i.type for i in payload.items]
    if len(payload.items) < 2 or len(payload.items) > 8:
        raise HttpError(422, 'A combined payment has between 2 and 8 items.')
    if set(types) - ALLOWED[payload.role]:
        raise HttpError(422, 'That item type does not apply to this kind of recipient.')
    if len([t for t in types if t != 'other_expense']) != len(set(t for t in types if t != 'other_expense')):
        raise HttpError(422, 'Each payment type can appear once; combine the amounts.')
    if 'other_expense' in types:
        authorize_org(request.user, org, 'accounts', 'create')
        if any(i.type == 'other_expense' and not i.label.strip() for i in payload.items):
            raise HttpError(422, 'Describe each additional expense.')
    if not idempotency_key or len(idempotency_key) > 80:
        raise HttpError(422, 'A valid Idempotency-Key header is required.')
    kind = 'driver' if payload.role == 'driver' else 'owner'
    amounts = [fin.money(i.amount) for i in payload.items]
    digest = fingerprint(payload.dict())

    def previous():
        rec = IdempotencyRecord.objects.filter(organization=org, action='payment_batch', key=idempotency_key).first()
        if not rec:
            return None
        if rec.payload_hash != digest:
            raise HttpError(409, 'This Idempotency-Key was already used for a different combined payment.')
        ev = FinancialEvent.objects.filter(organization=org, event_key=f'batch:{idempotency_key}').first()
        return {'success': True, 'replayed': True, 'reference': ev.reference if ev else '', 'total': str(ev.amount) if ev else str(sum(amounts))}

    done = previous()
    if done:
        return done
    try:
        with transaction.atomic():
            IdempotencyRecord.objects.create(organization=org, action='payment_batch', key=idempotency_key, payload_hash=digest, object_id=payload.party_id)
            party = fin.lock_party(org, payload.party_id, kind)
            with finnotify.batch(f'batch:{idempotency_key}') as collected:
                for index, (item, amount) in enumerate(zip(payload.items, amounts)):
                    key = f'batch:{idempotency_key}:{index}'
                    label = item.label.strip() or DEFAULT_LABEL[item.type]
                    note = f'{label} (combined payment) {payload.note}'.strip()
                    vehicle = None
                    if item.vehicle_id:
                        vehicle = Vehicle.objects.filter(pk=item.vehicle_id, organization=org).first()
                        if not vehicle:
                            raise HttpError(422, 'The chosen vehicle was not found.')
                    before = len(collected)
                    if item.type == 'salary_payout':
                        fin.salary_payout(org, party.pk, request.user, amount, payload.date, payload.method, payload.reference, note, unique_key=key)
                    elif item.type == 'advance':
                        fin.issue_advance(org, party, request.user, amount, payload.date, payload.method, payload.reference, note, key)
                    elif item.type == 'fuel_gas':
                        fin.issue_fuel_gas(org, party, request.user, amount, payload.date, vehicle, payload.reference, note, 'driver_owes', payload.method, key)
                    elif item.type == 'owner_payment':
                        fin.party_payment(org, party.pk, 'owner', request.user, amount, payload.date, payload.method, payload.reference, note, key, vehicle)
                    else:
                        fin.custom_transaction(org, request.user, 'Expense', label, amount, payload.date, payload.method, note, party.name,
                                               vehicle.registration if vehicle else '', '', key)
                    for _, spec in collected[before:]:
                        # every line is this party's own money, labelled as the user entered it, and remembers its source for reversals
                        spec['party'], spec['role'] = party, payload.role
                        spec['lines'] = [{'label': label, 'amount': str(amount), 'cash': True, 'source': spec['key']}]
                        spec['direction'], spec['amount'] = 'paid', amount
                if len(collected) != len(payload.items):
                    raise HttpError(409, 'Part of this combined payment was already posted. Nothing was changed.')
    except IntegrityError:
        done = previous()
        if done:
            return done
        raise HttpError(409, 'This combined payment conflicts with an existing reference.')
    ev = FinancialEvent.objects.filter(organization=org, event_key=f'batch:{idempotency_key}').first()
    return {'success': True, 'replayed': False, 'reference': ev.reference if ev else '', 'total': str(sum(amounts)),
            'items': [{'type': i.type, 'amount': str(a)} for i, a in zip(payload.items, amounts)]}
