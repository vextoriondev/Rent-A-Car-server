"""Owner profile and owner statement, both read straight from the party ledger (the single source of truth).
Nothing here writes. Debit/credit wording: 'charged' raises what we owe the owner (rent accrual, extra charge, opening
payable); 'paid' lowers it (payment, reversal of a charge). The running balance is the owner payable after that row."""
import calendar
from datetime import date
from decimal import Decimal
from django.db.models import Sum
from ..models import AccountTransaction, PartyDetail, PartyLedgerEntry as E, Vehicle, VehicleOwnership
from ..models.finance import TasinAgreement
from . import finance as fin

ZERO = Decimal('0')
A = E.Account
T = E.EntryType
KIND_LABEL = {T.OPENING: 'Opening balance', T.LEGACY: 'Migrated balance', T.ACCRUAL: 'Monthly rent', T.PAYMENT: 'Payment',
              T.ADJUSTMENT: 'Adjustment', T.REVERSAL: 'Reversal', T.SETTLEMENT: 'Settlement'}


def receipt_no(entry):
    return f'OWN-RCT-{entry.pk:05d}'


def _txn_index(org, owner):
    """Owner-payment cash/bank rows keyed by the idempotency key the ledger entry shares, with a (date, amount, reference) fallback."""
    by_key, by_shape = {}, {}
    for t in AccountTransaction.objects.filter(organization=org, source='owner_payment', related_person=owner.name).select_related('from_account'):
        if t.idempotency_key:
            by_key[t.idempotency_key] = t
        by_shape.setdefault((t.date, t.amount, t.reference), t)
    return by_key, by_shape


def _account_of(entry, idx):
    by_key, by_shape = idx
    t = None
    if entry.unique_key and entry.unique_key.startswith('ownerpay:'):
        t = by_key.get('ownerpay-txn:' + entry.unique_key[len('ownerpay:'):])
    if t is None and entry.entry_type == T.PAYMENT:
        t = by_shape.get((entry.date, -entry.delta, entry.reference))
    if t is None or t.from_account is None:
        return ''
    return f'{t.from_account.name} ({t.from_account.account_id})'


def owner_statement(org, owner, date_from=None, date_to=None, vehicle_id=None, month=None):
    """Statement of the owner payable between two dates. `month` (YYYY-MM) is a shortcut for that month's first/last day."""
    if month:
        y, m = int(month[:4]), int(month[5:7])
        date_from = date(y, m, 1)
        date_to = date(y, m, calendar.monthrange(y, m)[1])
    qs = E.objects.filter(party=owner, account=A.OWNER_PAYABLE).select_related('vehicle', 'reverses').order_by('date', 'id')
    opening = ZERO
    if date_from:
        opening = qs.filter(date__lt=date_from).aggregate(v=Sum('delta'))['v'] or ZERO
    rows_qs = qs
    if date_from:
        rows_qs = rows_qs.filter(date__gte=date_from)
    if date_to:
        rows_qs = rows_qs.filter(date__lte=date_to)
    idx = _txn_index(org, owner)
    running = opening
    lines, charged, paid, per_vehicle = [], ZERO, ZERO, {}
    for e in rows_qs:
        running += e.delta
        c = e.delta if e.delta > 0 else ZERO
        p = -e.delta if e.delta < 0 else ZERO
        charged += c
        paid += p
        reg = e.vehicle.registration if e.vehicle_id else ''
        v = per_vehicle.setdefault(reg or '—', {'vehicle': reg or 'Not vehicle-specific', 'charged': ZERO, 'paid': ZERO})
        v['charged'] += c
        v['paid'] += p
        lines.append({
            'id': e.pk, 'date': e.date.isoformat(), 'type': e.entry_type, 'label': KIND_LABEL.get(e.entry_type, e.entry_type),
            'period': e.period, 'vehicle': reg, 'description': e.description, 'method': e.payment_method,
            'account': _account_of(e, idx) if e.entry_type in (T.PAYMENT, T.REVERSAL) or e.source_type == 'owner_payment' else '',
            'reference': e.reference, 'charged': fin.S(c), 'paid': fin.S(p), 'balance': fin.S(running),
            'receipt': receipt_no(e) if e.entry_type == T.PAYMENT and e.delta < 0 else '',
            'reversalOf': e.reverses_id, 'reversed': hasattr(e, 'reversed_by'),
        })
    if vehicle_id:
        reg = Vehicle.objects.filter(pk=vehicle_id, organization=org).values_list('registration', flat=True).first()
        lines = [l for l in lines if l['vehicle'] == reg]
    ids = {v.registration: v.pk for v in Vehicle.objects.filter(organization=org, owner=owner)}
    rents = {v.registration: (getattr(getattr(v, 'detail', None), 'monthly_rent', None) or ZERO)
             for v in Vehicle.objects.filter(organization=org, owner=owner).select_related('detail')}
    vehicles = []
    for reg, v in per_vehicle.items():
        vehicles.append({'vehicleId': ids.get(reg), 'vehicle': v['vehicle'], 'monthlyRent': fin.S(rents.get(reg, ZERO)), 'charged': fin.S(v['charged']),
                         'paid': fin.S(v['paid']), 'net': fin.S(v['charged'] - v['paid'])})
    for reg, rent in rents.items():
        if reg not in per_vehicle:
            vehicles.append({'vehicleId': ids.get(reg), 'vehicle': reg, 'monthlyRent': fin.S(rent), 'charged': fin.S(ZERO), 'paid': fin.S(ZERO), 'net': fin.S(ZERO)})
    closing = opening + charged - paid
    return {
        'owner': {'id': owner.pk, 'ownerId': f'OWN-{owner.pk:03d}', 'name': owner.name, 'phone': owner.phone},
        'from': date_from.isoformat() if date_from else None, 'to': date_to.isoformat() if date_to else None,
        'openingBalance': fin.S(opening), 'totalCharged': fin.S(charged), 'totalPaid': fin.S(paid), 'closingBalance': fin.S(closing),
        'remainingPayable': fin.S(max(closing, ZERO)), 'currentBalance': fin.S(fin.balance(owner, A.OWNER_PAYABLE)),
        'vehicles': vehicles, 'lines': lines,
    }


def payment_receipt(org, owner, entry_id):
    e = E.objects.filter(pk=entry_id, party=owner, account=A.OWNER_PAYABLE, entry_type=T.PAYMENT, delta__lt=0).select_related('vehicle').first()
    if not e:
        raise fin.FinanceError('not_found', 'Payment not found', status=404)
    idx = _txn_index(org, owner)
    before = (E.objects.filter(party=owner, account=A.OWNER_PAYABLE).filter(id__lte=e.pk).aggregate(v=Sum('delta'))['v'] or ZERO)
    return {'receiptNo': receipt_no(e), 'date': e.date.isoformat(), 'owner': owner.name, 'ownerId': f'OWN-{owner.pk:03d}', 'amount': fin.S(-e.delta),
            'method': e.payment_method, 'account': _account_of(e, idx), 'reference': e.reference, 'note': e.description,
            'vehicle': e.vehicle.registration if e.vehicle_id else '', 'payableAfterPayment': fin.S(before), 'reversed': hasattr(e, 'reversed_by')}


def owner_profile(org, owner):
    det = PartyDetail.objects.filter(party=owner).first()
    vehicles = []
    for v in Vehicle.objects.filter(organization=org, owner=owner).select_related('detail'):
        d = getattr(v, 'detail', None)
        vehicles.append({'id': v.pk, 'registration': v.registration, 'model': (d.model if d and d.model else v.model_name),
                         'status': d.status if d else 'Available', 'monthlyRent': fin.S(d.monthly_rent if d else ZERO),
                         'agreementStart': d.agreement_start.isoformat() if d and d.agreement_start else '',
                         'agreementEnd': d.agreement_end.isoformat() if d and d.agreement_end else ''})
    history = [{'vehicle': h.vehicle.registration, 'from': h.effective_from.isoformat(), 'to': h.effective_to.isoformat() if h.effective_to else None}
               for h in VehicleOwnership.objects.filter(organization=org, owner=owner).select_related('vehicle').order_by('-effective_from')]
    agreements = [{'id': a.pk, 'title': a.title, 'status': a.status, 'start': a.start_date.isoformat(), 'end': a.end_date.isoformat() if a.end_date else '',
                   'monthlyAmount': fin.S(a.monthly_amount), 'vehicle': a.vehicle.registration if a.vehicle_id else ''}
                  for a in TasinAgreement.objects.filter(organization=org, party=owner, agreement_type='owner').select_related('vehicle')]
    summary = fin.owner_summary(org, owner)
    payable = E.objects.filter(party=owner, account=A.OWNER_PAYABLE)
    opening = payable.filter(entry_type__in=[T.OPENING, T.LEGACY], delta__gt=0).aggregate(v=Sum('delta'))['v'] or ZERO
    return {
        'id': owner.pk, 'ownerId': f'OWN-{owner.pk:03d}', 'name': owner.name, 'phone': owner.phone, 'altMobile': det.alt_mobile if det else '',
        'email': owner.email, 'nid': (det.nid if det and det.nid else owner.nid_number), 'presentAddress': det.present_address if det else '',
        'permanentAddress': det.permanent_address if det else '', 'status': det.status if det else 'Active',
        'joiningDate': det.joining_date.isoformat() if det and det.joining_date else '',
        'bank': {'bankName': det.bank_name if det else '', 'accountName': det.account_name if det else '', 'accountNumber': det.account_number if det else '',
                 'branchName': det.branch_name if det else '', 'accountType': det.account_type if det else ''},
        'vehicles': vehicles, 'totalMonthlyRent': fin.S(sum((Decimal(v['monthlyRent']) for v in vehicles), ZERO)),
        'ownershipHistory': history, 'agreements': agreements,
        'previousOutstanding': fin.S(opening), 'totalAccruedRent': summary['totalAccruedRent'], 'totalPayments': summary['totalPayments'],
        'totalAdjustments': summary['totalAdjustments'], 'remainingPayable': summary['currentPayable'], 'outstandingBalance': summary['outstandingBalance'],
        'history': summary['history'][:100],
    }
