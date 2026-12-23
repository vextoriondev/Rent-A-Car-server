"""Alpha account balance and workspace usage. Never submit SMS from this module."""
from bisect import bisect_right
from decimal import Decimal, InvalidOperation
import hashlib
import logging

from django.conf import settings
from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from ..models import FinancialNotification as Notice, NotifySettings, SmsLog
from ..models.sms import SmsBalance, SmsCharge
from . import sms_alpha

log = logging.getLogger(__name__)
NON_MASKING = Decimal('0.40')
MASKING = Decimal('0.64')


def _amount(value):
    try:
        n = Decimal(str(value))
        if n.is_finite() and 0 <= n < 10**14:
            return n.quantize(Decimal('0.0001'))
    except InvalidOperation:
        pass
    return None


def _segments(message, stored=0):
    # Astral characters consume two UTF-16 units in Unicode SMS.
    if any(ord(c) > 0xffff for c in message):
        units = len(message.encode('utf-16-be')) // 2
        return 1 if units <= 70 else (units + 66) // 67
    return stored or sms_alpha.sms_stats(message)['segments'] or 1


def _rate(masked):
    if not masked:
        return NON_MASKING
    rate = _amount(settings.ALPHA_MASKING_RATE_BDT)
    return rate if rate and rate < 10**6 else MASKING


def record(cfg, request_id, at, message, segments=0):
    """Statistics failure must never change the send outcome or cause another submission."""
    try:
        with transaction.atomic():
            SmsCharge.objects.get_or_create(organization_id=cfg.organization_id, request_id=request_id,
                defaults=dict(accepted_at=at, segments=_segments(message, segments), masked=bool(cfg.sender_id),
                              rate=_rate(bool(cfg.sender_id))))
    except Exception:
        log.warning('SMS pricing snapshot unavailable. Usage will be recovered from accepted logs.')


def reported(org, request_id, data, state):
    """Called only for a matched recipient. Each Alpha request has one destination."""
    cost = _amount(data.get('request_charge'))
    if cost is None or cost >= 10**10 or (not cost and state not in ('delivered', 'failed')):
        return
    try:
        with transaction.atomic():
            charge = SmsCharge.objects.filter(organization=org, request_id=request_id)
            # A report for an older submission can arrive before the first settings visit.
            if not charge.filter(actual_cost=None).update(actual_cost=cost) and not charge.exists():
                _collect(org)
                charge.filter(actual_cost=None).update(actual_cost=cost)
    except Exception:
        log.warning('Could not save the Alpha charge. Keeping the original estimate.')


def _collect(org):
    """Recover pre-upgrade or missed snapshots without changing either source log."""
    charges = SmsCharge.objects.filter(organization=org)
    financial = Notice.objects.filter(organization=org, channel='sms', provider='alpha',
        submitted_at__isnull=False, status__in=['submitted', 'delivered', 'failed']).exclude(provider_id='')
    earlier = SmsLog.objects.filter(organization=org, state='submitted').exclude(request_id='')
    missing = financial.exclude(provider_id__in=charges.values('request_id'))
    old = earlier.exclude(request_id__in=charges.values('request_id'))
    if missing.exists() or old.exists():
        changes = list(org.audit_events.filter(action__in=['notify.sms.settings', 'notify.live.activate'])
                       .order_by('at').values_list('at', 'before', 'after'))
        times = [t for t, _, _ in changes]

        def snapshot(rid, at, segments, message):
            i = bisect_right(times, at)
            config = changes[i-1][2] if i else (changes[0][1] if changes else None)
            masked = bool((config or {}).get('sender_id'))
            return SmsCharge(organization=org, request_id=rid, accepted_at=at, masked=masked,
                segments=_segments(message, segments),
                rate=MASKING if masked else NON_MASKING)

        rows = [snapshot(*row) for row in missing.order_by('submitted_at').values_list(
            'provider_id', 'submitted_at', 'segments', 'message')]
        rows.extend(snapshot(rid, at, 0, msg) for rid, at, msg in old.order_by('created_at').values_list(
            'request_id', 'created_at', 'message'))
        SmsCharge.objects.bulk_create(rows, ignore_conflicts=True, batch_size=500)
    delivered = (Q(request_id__in=financial.filter(status='delivered').values('provider_id')) |
                 Q(request_id__in=earlier.filter(delivery_state='delivered').values('request_id')))
    return charges.annotate(billable_cost=Coalesce('actual_cost', F('rate') * F('segments'))), delivered


def _remember(cfg, key, amount, at):
    fingerprint = hashlib.sha256(key.encode()).hexdigest()
    with transaction.atomic():
        row, created = SmsBalance.objects.select_for_update().get_or_create(organization_id=cfg.organization_id,
            defaults=dict(key_fingerprint=fingerprint, amount=amount, verified_at=at))
        if not created and at > row.verified_at:
            row.key_fingerprint, row.amount, row.verified_at = fingerprint, amount, at
            row.save()
    return row


def verified_check(cfg, key):
    # A manual connection check is also a balance checkpoint.
    amount = _amount(cfg.last_balance)
    if cfg.last_check_ok and amount is not None:
        try:
            _remember(cfg, key, amount, cfg.last_check_at)
        except Exception:
            log.warning('Could not store SMS balance checkpoint.')


def _balance(cfg, charges, refresh):
    key, _ = sms_alpha.get_api_key(cfg)
    if not key:
        return None, 'unavailable', None
    anchor = SmsBalance.objects.filter(organization_id=cfg.organization_id).first()
    if not anchor and cfg.last_check_ok and cfg.last_check_at and _amount(cfg.last_balance) is not None:
        if not cfg.organization.audit_events.filter(action__in=['notify.sms.settings', 'notify.live.activate'],
                at__gt=cfg.last_check_at, after__api_key_changed=True).exists():
            anchor = _remember(cfg, key, _amount(cfg.last_balance), cfg.last_check_at)
    if anchor and anchor.key_fingerprint != hashlib.sha256(key.encode()).hexdigest():
        anchor = None
    if refresh or not anchor or charges.filter(accepted_at__gt=anchor.verified_at).exists():
        status, data, _, err = sms_alpha._get(sms_alpha.BALANCE_URL, key)
        if not sms_alpha._failure(data, status, err) and isinstance(data.get('data'), dict):
            amount = _amount(data['data'].get('balance'))
            if amount is not None:
                anchor = _remember(cfg, key, amount, timezone.now())
                return anchor.amount, 'verified', anchor.verified_at
        if not anchor:
            return None, 'unavailable', None
    else:
        return anchor.amount, 'cached', anchor.verified_at
    spent = charges.filter(accepted_at__gt=anchor.verified_at).aggregate(total=Sum('billable_cost'))['total'] or 0
    return anchor.amount - spent, 'estimated', anchor.verified_at


def statistics(org, refresh=False):
    cfg = sms_alpha.get_config(org)
    ns = NotifySettings.objects.filter(organization=org).first()
    masked = bool(cfg.sender_id and ns and ns.sender_id_approved)
    blocked = not masked and bool(cfg.sender_id or (ns and ns.masking_required))
    charges, delivered = _collect(org)
    balance, source, verified_at = _balance(cfg, charges, refresh)
    now = timezone.localtime()
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    charges = charges.filter(accepted_at__lte=now)

    def totals(rows):
        values = rows.aggregate(sent=Count('id'), delivered=Count('id', filter=delivered),
            unit_count=Sum('segments', default=0), cost=Sum('billable_cost', default=0),
            estimated=Count('id', filter=Q(actual_cost=None)))
        values['segments'] = values.pop('unit_count')
        values['cost'] = str(values['cost'])
        return values

    return dict(balance=str(balance) if balance is not None else None, balanceSource=source,
        verifiedAt=verified_at.isoformat() if verified_at else None,
        masking='pending' if blocked else 'masking' if masked else 'non-masking',
        rate=None if blocked else str(_rate(masked)),
        today=totals(charges.filter(accepted_at__gte=day)),
        month=totals(charges.filter(accepted_at__gte=day.replace(day=1))), total=totals(charges))
