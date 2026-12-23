"""Centralized financial notification engine.

  financial service (inside its transaction) -> emit(...) -> FinancialEvent + one FinancialNotification per channel/audience
  (the durable outbox) -> after commit: dispatch -> claim -> send -> record.

Rules:
  * the engine only reads money; it never computes or changes a balance;
  * emit() runs in a savepoint: a bug here can never roll back or block a payment;
  * one event per business transaction (unique event_key); inside `batch()` several operations for one party merge into one;
  * what to send, to whom and in which mode is decided and stored at posting time; if the sending mode changes before the
    message goes out it is cancelled, never redirected;
  * retries are limited to known temporary refusals or errors before submission.
"""
import contextlib
import contextvars
import logging
import threading
import uuid
from datetime import timedelta
from decimal import Decimal
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, close_old_connections, transaction
from django.db.models import F, Q
from django.utils import timezone
from ..models import (AccountTransaction, CompanyProfile, FinancialEvent, FinancialNotification as N, NotifySequence, NotifySettings, SmsConfig)
from ..models.sms import HARD_REQUEST_CAP
from . import fin_templates as T
from . import sms_alpha, sms_usage
from .email_resend import configured, send_email, provider_name

log = logging.getLogger(__name__)
ROLE_OF_KIND = {'driver': 'driver', 'owner': 'owner', 'customer': 'client'}
CATEGORY_DEFAULTS = {'fuel': True, 'custom': True, 'reversal': True, 'noncash': True}
ROLES = ('driver', 'owner', 'client', 'vendor', 'employee', 'admin')
STALE_AFTER = timedelta(minutes=5)

_batch = contextvars.ContextVar('fin_notify_batch', default=None)
_request_events = contextvars.ContextVar('fin_notify_request_events', default=None)
_request_failed = contextvars.ContextVar('fin_notify_failure', default=False)


def planning_failed():
    _request_failed.set(True)


def get_settings(org) -> NotifySettings:
    ns = NotifySettings.objects.get_or_create(organization=org)[0]
    if str(org.pk) == settings.NOTIFY_ORG_ID:
        ns.admin_phone = ns.admin_phone or settings.NOTIFY_ADMIN_PHONE
        ns.admin_email = ns.admin_email or settings.NOTIFY_ADMIN_EMAIL
    return ns


def category_on(ns, name) -> bool:
    return bool((ns.categories or {}).get(name, CATEGORY_DEFAULTS[name]))


def channel_on(ns, role, channel) -> bool:
    return bool(((ns.channels or {}).get(role) or {}).get(channel, True))


def valid_email(value: str) -> bool:
    try:
        validate_email(value or '')
        return True
    except ValidationError:
        return False


# ── emitting ────────────────────────────────────────────────────────────────
def line(label, amount, cash=True):
    return {'label': label, 'amount': str(Decimal(amount).quantize(Decimal('0.01'))), 'cash': cash}


def emit(org, **spec):
    """Record one business transaction and plan its notifications. Never raises. Returns the event, or None (duplicate / failure)."""
    current = _batch.get()
    if current is not None:
        current.append((org, spec))
        return None
    try:
        with transaction.atomic():
            return _create(org, spec)
    except IntegrityError:
        if FinancialEvent.objects.filter(organization=org, event_key=spec.get('key')).exists():
            return None
        planning_failed()
        log.exception('Could not store financial notifications for %s', spec.get('key'))
    except Exception:
        planning_failed()
        log.exception('Financial notification planning failed for %s; the financial transaction is unaffected', spec.get('key'))
    return None


@contextlib.contextmanager
def batch(key, title='Combined payment'):
    """Operations for ONE party posted inside this block become ONE combined event. Use inside the same transaction.atomic()."""
    items = []
    token = _batch.set(items)
    try:
        yield items
    finally:
        _batch.reset(token)
    if not items:
        return
    org, first = items[0]
    specs = [s for _, s in items]
    same_party = len({(s.get('role'), getattr(s.get('party'), 'pk', None)) for s in specs}) == 1
    if not same_party:
        raise ValueError('A combined payment must involve exactly one financial party')
    lines = [ln for s in specs for ln in (s.get('lines') or [line(s['title'], s['amount'], s['direction'] != 'noncash')])]
    cash = [s for s in specs if s['direction'] in ('paid', 'received')]
    directions = {s['direction'] for s in cash}
    if len(directions) > 1:
        raise ValueError('A combined payment cannot mix money paid and money received')
    direction = directions.pop() if directions else 'noncash'
    amount = sum((Decimal(s['amount']) for s in (cash or specs)), Decimal('0'))
    flags = sorted({f for s in specs for f in s.get('flags', [])} - ({'noncash'} if cash else set()) - {'fuel', 'custom'})
    last = specs[-1]
    merged = dict(first, key=key, kind='combined', title=title, direction=direction, amount=amount, lines=lines, flags=flags,
                  balance=last.get('balance') if len({s.get('balance_label') for s in specs}) == 1 else None,
                  balance_label=last.get('balance_label', '') if len({s.get('balance_label') for s in specs}) == 1 else '',
                  txn_reference=next((s.get('txn_reference') for s in cash if s.get('txn_reference')), None), period='', invoice_number='')
    emit(org, **merged)


def _reference(org, wanted, txn_date):
    """The existing account transaction id when it is unique in this organization; otherwise a sequence number FN-YYYY-NNNNNN."""
    if wanted and AccountTransaction.objects.filter(organization=org, transaction_id=wanted).count() <= 1 \
            and not FinancialEvent.objects.filter(organization=org, reference=wanted).exists():
        return wanted
    year = txn_date.year
    NotifySequence.objects.get_or_create(organization=org, year=year)
    NotifySequence.objects.filter(organization=org, year=year).update(last=F('last') + 1)   # row lock held until commit
    return f'FN-{year}-{NotifySequence.objects.get(organization=org, year=year).last:06d}'


def _create(org, spec):
    if FinancialEvent.objects.filter(organization=org, event_key=spec['key']).exists():
        return None
    original = None
    if spec.get('original_key'):
        original = FinancialEvent.objects.filter(organization=org, event_key=spec['original_key']).first()
    if original is None and spec.get('original_key'):   # the item may have been posted inside a combined payment
        original = FinancialEvent.objects.filter(organization=org, kind='combined', lines__icontains=f'"{spec["original_key"]}"').first()
    party, garage = spec.get('party'), spec.get('garage')
    role = spec.get('role') or ''
    if party is not None and party.organization_id != org.pk:
        raise ValueError('party belongs to another organization')
    if garage is not None and garage.organization_id != org.pk:
        raise ValueError('garage belongs to another organization')
    txn_date = spec.get('txn_date') or timezone.localdate()
    if isinstance(txn_date, str):
        from datetime import date
        txn_date = date.fromisoformat(txn_date)
    user = spec.get('user')
    event = FinancialEvent.objects.create(
        organization=org, event_key=spec['key'][:160], reference=_reference(org, spec.get('txn_reference'), txn_date), kind=spec['kind'],
        module=spec['module'], title=spec['title'][:160], direction=spec['direction'], amount=Decimal(spec['amount']), role=role,
        party=party, garage=garage, party_name=(party.name if party else garage.name if garage else spec.get('party_name', ''))[:180],
        vehicle_reg=(spec.get('vehicle_reg') or '')[:64], invoice_number=spec.get('invoice_number', ''), period=spec.get('period', ''),
        method=(spec.get('method') or '')[:40], source_reference=(spec.get('source_reference') or '')[:120], txn_date=txn_date,
        lines=spec.get('lines') or [], balance=spec.get('balance'), balance_label=spec.get('balance_label', ''), flags=list(spec.get('flags', [])) + (['custom_contact'] if any(spec.get('contact') or ()) and not party and not garage else []),
        original=original, original_reference=original.reference if original else '',
        created_by=user if getattr(user, 'pk', None) else None)
    ids = _plan(event, spec.get('contact'))
    seen = _request_events.get()
    if seen is not None:
        seen.append(event.pk)
    dispatch(ids)
    return event


# ── planning ────────────────────────────────────────────────────────────────
def _template_key(ev):
    if 'reversal' in ev.flags:
        return 'party.reversal'
    if ev.kind == 'combined':
        return 'party.combined'
    if ev.direction == 'noncash':
        return 'party.noncash'
    if ev.direction == 'received':
        return 'client.received' if ev.role == 'client' else 'party.received'
    if ev.role == 'driver':
        return {'driver_salary': 'driver.salary', 'driver_advance': 'driver.advance', 'driver_fuel': 'driver.fuel'}.get(ev.kind, 'driver.paid')
    return {'owner': 'owner.paid', 'client': 'client.paid', 'vendor': 'vendor.paid', 'employee': 'employee.paid'}.get(ev.role, 'driver.paid')


DIRECTION_LABEL = {'paid': 'Paid', 'received': 'Received', 'noncash': 'Recorded (no money moved)', 'reversed': 'Reversed',
                   'expense': 'Expense paid', 'transfer': 'Internal transfer'}


def _values(ev, contact):
    cash = [x for x in ev.lines]
    deducted = sum((Decimal(x['amount']) for x in ev.lines if not x['cash'] and 'deduct' in x['label'].lower()), Decimal('0'))
    return {
        'party_name': ev.party_name, 'party_role': ev.role.title() if ev.party_id or ev.garage_id or 'custom_contact' in ev.flags else ('Payee' if ev.party_name else ''), 'title': ev.title, 'amount': T.tk(ev.amount),
        'action': 'received from you' if ev.direction == 'received' else ('paid' if ev.direction == 'paid' else 'recorded'),
        'direction_label': DIRECTION_LABEL.get(ev.direction, ev.direction), 'reference': ev.reference, 'original_reference': ev.original_reference,
        'period': ev.period, 'invoice_number': ev.invoice_number, 'vehicle': ev.vehicle_reg, 'method': ev.method, 'date': ev.txn_date.strftime('%d %b %Y'),
        'balance': T.tk(ev.balance) if ev.balance is not None else '', 'balance_label': ev.balance_label if ev.balance is not None else '',
        'breakdown': '; '.join(f"{x['label']} {T.tk(x['amount'])}" for x in cash) if len(cash) > 1 else '',
        'deducted': T.tk(deducted) if deducted else '', 'contact': contact,
    }


def _contacts(ev):
    """(name, phone, email, opted_out_sms, opted_out_email) of the financial party. Never anyone else's."""
    if ev.party_id:
        p = ev.party
        explicit = p.consent_updated_at is not None
        return p.name, p.phone, p.email, explicit and not p.consent_sms, explicit and not p.consent_email
    if ev.garage_id:
        return ev.garage.name, ev.garage.mobile, ev.garage.email, False, False
    return ev.party_name, '', '', False, False


def channel_decision(org, ns, cfg, *, role, channel, audience, phone='', email='', flags=(), opted_out=False, has_record=True):
    """The single place that decides whether one message may go out. Returns (reason_to_skip or '', intended, destination, mode)."""
    mode = sms_alpha.effective_mode_for_notify(cfg)
    raw = phone if channel == 'sms' else email
    who = 'admin' if audience == 'admin' else role
    if not has_record:
        return 'No linked party record: this entry only has a typed name, so there is no registered contact.', raw, '', mode
    if opted_out:
        return f'The {who} has opted out of {channel.upper()} messages.', raw, '', mode
    if not (raw or '').strip():
        reason = ('SMS not sent: No phone number available for this recipient.' if channel == 'sms'
                  else 'Email not sent: No email address available for this recipient.')
        return reason, raw, '', mode
    if mode == 'disabled':
        reason = 'Live sending is locked. Check server permission and administrator confirmation.' if cfg.mode == 'live' else 'Sending is disabled. Choose a sending mode in Notification Settings.'
        return reason, raw, '', ''
    if channel == 'sms' and not cfg.enabled:
        return 'SMS is switched off.', raw, '', mode
    if channel == 'email' and not ns.email_enabled:
        return 'Email notifications are switched off.', raw, '', mode
    names = {'noncash': 'Non-cash posting', 'reversal': 'Reversal', 'fuel': 'Fuel and gas', 'custom': 'Custom transaction'}
    for f in flags:
        if f in CATEGORY_DEFAULTS and not category_on(ns, f):
            return f'{names[f]} notifications are switched off.', raw, '', mode
    if not channel_on(ns, 'admin' if audience == 'admin' else role, channel):
        return f'{"Admin" if audience == "admin" else role.title()} {channel.upper()} notifications are switched off.', raw, '', mode
    if channel == 'sms':
        norm = sms_alpha.normalize_number(raw)
        if not norm:
            return f'The {who} mobile number is not a valid Bangladesh mobile number.', raw, '', mode
        intended = norm
        if not sms_alpha.get_api_key(cfg)[0]:
            return 'SMS not sent: Provider not configured. Add an Alpha SMS key.', intended, '', mode
        if mode == 'test' and cfg.test_routing == SmsConfig.TestRouting.APPROVED:
            if norm not in (cfg.approved_numbers or []):   # never redirected elsewhere: an unapproved number simply gets nothing
                return f'The {who} mobile number is not on the approved test numbers list; nothing was sent.', intended, '', mode
            return '', intended, norm, mode
        test_to = sms_alpha.normalize_number(cfg.test_recipient)
    else:
        if not valid_email(raw.strip()):
            return f'The {who} email address is not valid.', raw, '', mode
        intended = raw.strip()
        test_to = ns.test_email.strip() if valid_email(ns.test_email.strip()) else ''
        if not configured(org):
            return 'Email not sent: Provider not configured. Check email credentials.', intended, '', mode
    if mode == 'test':
        if not test_to:
            return f'No valid test {"mobile number" if channel == "sms" else "email address"} is saved.', intended, '', mode
        return '', intended, test_to, mode
    return '', intended, intended, mode


def _plan(ev, contact_data=None):
    org = ev.organization
    ns, cfg = get_settings(org), sms_alpha.get_config(org)
    company = CompanyProfile.objects.filter(organization=org).first()
    company_name = (company.company_name if company else '') or 'TASIN ENTERPRISE'
    info = {k: getattr(company, k, '') for k in ('address', 'phone', 'email')} if company else {}
    targets = []
    if ev.role:
        targets.append('party')
    targets.append('admin')
    ids = []
    for audience in targets:
        if audience == 'party':
            name, phone, email, opt_sms, opt_email = _contacts(ev)
            key, contact = _template_key(ev), getattr(ns, f'{ev.role}_contact', '')
            has_record = bool(ev.party_id or ev.garage_id)
            if not has_record and contact_data and any(contact_data):
                phone, email = contact_data
                has_record = True
        else:
            name, phone, email, opt_sms, opt_email = 'Admin', ns.admin_phone, ns.admin_email, False, False
            key, contact, has_record = 'admin.alert', '', True
        sms_tpl, subject_tpl, intro_tpl, version = T.effective(org, key)
        values = _values(ev, contact)
        if audience == 'admin' and 'reversal' in ev.flags:
            values['title'] = f'{ev.title}' + (f' of {ev.original_reference}' if ev.original_reference else '')
        for channel in ('sms', 'email'):
            reason, intended, dest, mode = channel_decision(
                org, ns, cfg, role=ev.role or 'admin', channel=channel, audience=audience, phone=phone, email=email, flags=ev.flags,
                opted_out=opt_sms if channel == 'sms' else opt_email, has_record=has_record)
            # Separate role-specific receipts even if the two roles share an address.
            label = '[TEST] ' if mode == 'test' else ''
            text = label + T.render(sms_tpl, values)
            subject = html = ''
            if channel == 'email':
                subject = label + T.render(subject_tpl, values)
                intro = T.render(intro_tpl, values)
                rows = [('Transaction reference', ev.reference), ('Transaction date', values['date']), ('Recorded at', timezone.localtime(ev.created_at).strftime('%d %b %Y %H:%M')),
                        ('Transaction type', ev.title), ('Direction', values['direction_label']), ('Amount', f"BDT {values['amount']}"), ('Payment method', ev.method),
                        ('Vehicle', ev.vehicle_reg), ('Period', ev.period), ('Invoice', ev.invoice_number), ('Original reference', ev.original_reference),
                        (ev.balance_label, f"BDT {values['balance']}" if values['balance'] else '')]
                if audience == 'admin':
                    rows.insert(3, ('Party', f"{values['party_role']}: {ev.party_name}" if ev.party_name else ''))
                items = [(x['label'] + ('' if x['cash'] else ' (no cash)'), T.tk(x['amount'])) for x in ev.lines] if len(ev.lines) > 1 else []
                help_line = f"{'Billing' if ev.role == 'client' else 'Accounts contact'}: {contact}" if contact else ''
                html = T.email_html(company_name, info, ev.title, name or ev.party_name, intro, rows, items, values['amount'] if items else '', help_line, mode == 'test')
                text = label + f'{company_name}\n\nDear {name},\n{intro}\n\n' + '\n'.join(f'{k}: {v}' for k, v in rows if v) \
                       + ('\n\nBreakdown:\n' + '\n'.join(f'- {k}: BDT {v}' for k, v in items) if items else '') + (f'\n\n{help_line}' if help_line else '')
            row = N.objects.create(
                event=ev, organization=org, channel=channel, audience=audience, role=ev.role if audience == 'party' else 'admin',
                recipient_name=(name or '')[:180], intended=(intended or '')[:254], destination=dest, mode=mode, template_key=key,
                template_version=version, subject=subject[:250], message=text, html=html,
                segments=sms_alpha.sms_stats(text)['segments'] if channel == 'sms' else 0,
                status=N.Status.SKIPPED if reason else N.Status.PENDING, reason=reason)
            if not reason:
                ids.append(row.pk)
    return ids


# ── dispatch and worker ─────────────────────────────────────────────────────
def dispatch(ids):
    """After commit, hand the rows to a background thread. The rows are already durable: if the process dies, the worker
    (`manage.py process_notifications`) or the next dispatch picks them up."""
    if not ids:
        return
    mode = settings.NOTICE_DELIVERY
    org_id = settings.NOTIFY_ORG_ID or None

    def go():
        if mode in ('off', 'worker'):
            return
        if mode == 'inline':
            for i in ids:
                _safe_process(i)
            return

        def work():
            try:
                for i in ids:
                    _safe_process(i)
                process_pending(older_than=timedelta(seconds=60), org=org_id)
            finally:
                close_old_connections()
        threading.Thread(target=work, daemon=True, name='fin-notify').start()
    transaction.on_commit(go, robust=True)


def _safe_process(pk):
    try:
        process_one(pk)
    except Exception:
        log.exception('Financial notification %s crashed', pk)


def due():
    return Q(retry_at__isnull=True) | Q(retry_at__lte=timezone.now())


def claim(pk):
    """Atomically move one row from pending to processing. Only one worker can win."""
    token = str(uuid.uuid4())
    won = N.objects.filter(due(), pk=pk, status=N.Status.PENDING).update(retry_at=None, status=N.Status.PROCESSING, claim_token=token, claimed_at=timezone.now())
    return token if won else None


def _finish(row, status, reason='', retryable=False):
    row.status, row.reason, row.retryable = status, reason, retryable
    row.save()
    return status


def _declined(row, error, temporary):
    # Only confirmed refusals or failures before submission can be scheduled again.
    if temporary and row.attempts < 3:
        row.retry_at = timezone.now() + timedelta(seconds=60 * 5 ** (row.attempts - 1))
        row.provider_called_at = None
        row.claim_token, row.claimed_at = '', None
        return _finish(row, N.Status.PENDING, f'{error} Retry scheduled.')
    return _finish(row, N.Status.FAILED, error, retryable=True)


def _reserve(row, provider):
    # A stale worker must not call a provider after its lease has been recovered.
    row.provider, row.attempts, row.provider_called_at = provider, row.attempts + 1, timezone.now()
    return N.objects.filter(pk=row.pk, claim_token=row.claim_token, status=N.Status.PROCESSING,
                            provider_called_at__isnull=True).update(provider=provider, attempts=row.attempts,
                                                                  provider_called_at=row.provider_called_at)



def process_one(pk):
    token = claim(pk)
    if not token:
        return None
    row = N.objects.select_related('organization','event__party','event__garage').filter(pk=pk, claim_token=token).first()
    if not row:
        return None
    org = row.organization
    ns, cfg = get_settings(org), sms_alpha.get_config(org)
    mode = sms_alpha.effective_mode_for_notify(cfg)
    if mode != row.mode:
        return _finish(row, N.Status.CANCELLED, 'The sending mode changed before this message went out; it was not sent.')
    if mode == 'test':      # re-resolve the test destination: it must never be anything else
        if row.channel == 'sms' and cfg.test_routing == SmsConfig.TestRouting.APPROVED:
            allowed = row.destination == row.intended and row.destination in (cfg.approved_numbers or [])
        else:
            allowed = row.destination == (sms_alpha.normalize_number(cfg.test_recipient) if row.channel == 'sms' else ns.test_email.strip())
        if not allowed:
            return _finish(row, N.Status.CANCELLED, 'The test destination changed before this message went out; it was not sent.')
    if (row.channel == 'sms' and not cfg.enabled) or (row.channel == 'email' and not ns.email_enabled):
        return _finish(row, N.Status.CANCELLED, 'The channel was switched off before this message went out.')
    if row.audience == 'admin':
        phone, email, opt_sms, opt_email = ns.admin_phone, ns.admin_email, False, False
    elif row.event.party_id or row.event.garage_id:
        _, phone, email, opt_sms, opt_email = _contacts(row.event)
    elif 'custom_contact' in row.event.flags:
        phone, email, opt_sms, opt_email = row.intended, row.intended, False, False
    else:
        return _finish(row, N.Status.CANCELLED, 'The original contact record is no longer available.')
    reason, intended, dest, _ = channel_decision(org, ns, cfg, role=row.role, channel=row.channel,
        audience=row.audience, phone=phone, email=email, flags=row.event.flags,
        opted_out=opt_sms if row.channel == 'sms' else opt_email)
    if reason or intended != row.intended or dest != row.destination:
        return _finish(row, N.Status.CANCELLED, reason or 'Recipient changed. Delivery cancelled to protect privacy.')
    return _send_sms(row, ns, cfg) if row.channel == 'sms' else _send_email(row, ns)


def _send_sms(row, ns, cfg):
    key, _ = sms_alpha.get_api_key(cfg)
    if not key:
        return _finish(row, N.Status.SKIPPED, 'No Alpha SMS API key is configured.')
    if ns.masking_required and not (cfg.sender_id and ns.sender_id_approved):
        return _finish(row, N.Status.SKIPPED, 'Masking is required but no approved Sender ID is configured. Nothing was sent as non-masking.')
    if cfg.sender_id and not ns.sender_id_approved:
        return _finish(row, N.Status.SKIPPED, 'Confirm the approved Sender ID in settings.')
    if row.mode == 'test':
        cap = min(cfg.max_requests, HARD_REQUEST_CAP)
        if SmsConfig.objects.filter(pk=cfg.pk, requests_used__lt=cap).update(requests_used=F('requests_used') + 1) != 1:
            return _finish(row, N.Status.SKIPPED, f'Test request limit ({cap}) reached; nothing was sent.')
    if not _reserve(row, 'alpha'):
        return None
    result = sms_alpha.transmit(key, row.destination, row.message, cfg.sender_id, ns.content_id)
    row.provider_response = result['raw']
    row.provider_code = result.get('code', '')
    if result['ambiguous']:
        return _finish(row, N.Status.UNKNOWN, f'Outcome uncertain, not retried (the SMS may have been submitted): {result["error"]}')
    if result['error']:
        return _declined(row, result['error'], result.get('temporary', False))
    row.provider_id, row.submitted_at = result['request_id'][:120], timezone.now()
    status = _finish(row, N.Status.SUBMITTED)
    sms_usage.record(cfg, row.provider_id, row.submitted_at, row.message, row.segments)
    return status


def _send_email(row, ns):
    if not _reserve(row, 'gmail' if provider_name() == 'Gmail API' else 'resend'):
        return None
    r = send_email(row.destination, row.subject, row.message, html=row.html, reply_to=ns.email_reply_to, from_name=ns.email_sender_name)
    row.provider_code = r.code
    if r.sent:
        row.provider_id, row.submitted_at = r.message_id[:120], timezone.now()
        return _finish(row, N.Status.SUBMITTED)
    if r.uncertain or r.error.startswith('Could not reach'):
        return _finish(row, N.Status.UNKNOWN, f'Outcome uncertain, not retried: {r.error}')
    return _declined(row, r.error, r.temporary)


def recover_stale(now=None, org=None):
    """Rows stuck in `processing` after a crash: not yet sent to the provider -> queued again; possibly sent -> unknown."""
    cutoff = (now or timezone.now()) - STALE_AFTER
    stuck = N.objects.filter(status=N.Status.PROCESSING, claimed_at__lt=cutoff)
    if org is not None:
        stuck = stuck.filter(organization=org)
    unknown = stuck.filter(provider_called_at__isnull=False).update(status=N.Status.UNKNOWN, reason='The process stopped during sending. It may have been sent, so it is not retried.')
    requeued = stuck.filter(provider_called_at__isnull=True).update(status=N.Status.PENDING, claim_token='', claimed_at=None)
    return requeued, unknown


def process_pending(limit=50, older_than=timedelta(0), org=None):
    recover_stale(org=org)
    pending = N.objects.filter(due(), status=N.Status.PENDING, created_at__lte=timezone.now() - older_than)
    if org is not None:
        pending = pending.filter(organization=org)
    ids = list(pending.order_by('id').values_list('pk', flat=True)[:limit])
    for i in ids:
        _safe_process(i)
    return len(ids)


def retry(row):
    """Manual retry, only after a definite refusal (so a duplicate delivery cannot happen)."""
    updated = N.objects.filter(pk=row.pk, status=N.Status.FAILED, retryable=True).update(
        status=N.Status.PENDING, retryable=False, reason='', claim_token='', claimed_at=None, provider_called_at=None,
        provider_id='', submitted_at=None, checked_at=None, delivery_raw='', provider_code='', retry_at=None)
    if updated:
        dispatch([row.pk])
    return bool(updated)


def check_delivery(row):
    """Alpha report for an SMS. Email acceptance has no delivery report here, so it stays 'submitted'."""
    if row.channel != 'sms' or not row.provider_id:
        raise sms_alpha.SmsBlocked('no_request', 'There is no provider delivery report for this notification.')
    state, raw, err = sms_alpha.delivery_report(row.organization, row.provider_id, row.destination)
    # A late report from a previous attempt must never overwrite a newer claim.
    updates = {'checked_at': timezone.now(), 'delivery_raw': raw}
    if err:
        updates['reason'] = f'Delivery report: {err}'[:300]
    elif state == 'delivered':
        updates.update(status=N.Status.DELIVERED, delivered_at=timezone.now(), retryable=False, reason='')
    elif state == 'failed':
        updates.update(status=N.Status.FAILED, retryable=True, reason=f'Provider reports: {raw}')
    else:
        updates['reason'] = ''
    N.objects.filter(pk=row.pk, provider_id=row.provider_id, status=N.Status.SUBMITTED).update(**updates)
    row.refresh_from_db()
    return row


def check_pending_deliveries(limit=10, every=timedelta(seconds=60), window=timedelta(hours=24), org=None):
    """Worker step: ask Alpha for the report of recently submitted SMS. Read-only: sends nothing and uses no test request."""
    now = timezone.now()
    rows = N.objects.select_related('organization').filter(channel='sms', status=N.Status.SUBMITTED, submitted_at__gte=now - window) \
        .exclude(provider_id='').filter(Q(checked_at__isnull=True) | Q(checked_at__lt=now - every))
    if org is not None:
        rows = rows.filter(organization=org)
    rows = rows.order_by(F('checked_at').asc(nulls_first=True), 'id')[:limit]
    done = 0
    for row in rows:
        try:
            check_delivery(row)
            done += 1
        except Exception:
            log.exception('Delivery check failed for notification %s', row.pk)
    return done


# ── request tracking (so screens can show what a payment queued) ────────────
class FinancialEventHeaderMiddleware:
    """Adds `X-Financial-Events: <ids>` to a response whose request recorded financial events. No contact data is exposed."""
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = _request_events.set([])
        failed = _request_failed.set(False)
        try:
            response = self.get_response(request)
            ids = _request_events.get()
            if response.status_code < 400:
                if _request_failed.get():
                    response['X-Financial-Events'] = 'unavailable'
                elif ids:
                    response['X-Financial-Events'] = ','.join(str(i) for i in ids[:20])
            return response
        finally:
            _request_failed.reset(failed)
            _request_events.reset(token)
