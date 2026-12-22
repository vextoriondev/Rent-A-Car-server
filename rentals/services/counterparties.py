"""Signed ledger entries for office payroll and additional counterparty balances."""

import hashlib
from decimal import Decimal
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from ..models import (
    Party,
    Garage,
    GarageLedgerEntry as G,
    PartyLedgerEntry as E,
    IdempotencyRecord,
    AccountTransaction,
    Vehicle,
)
from . import finance as fin, garage as workshop, finnotify
from .audit import audit

A, T = E.Account, E.EntryType
MODULE = {
    'employee': 'employees',
    'supplier': 'accounts',
    'owner': 'owners',
    'driver': 'drivers',
    'client': 'clients',
    'garage': 'maintenance',
}
ROLE = {'supplier': 'vendor', 'garage': 'vendor'}
PAIRS = {
    'employee': (A.EMPLOYEE_SALARY, A.EMPLOYEE_ADVANCE),
    'driver': (A.DRIVER_SALARY, A.DRIVER_ADVANCE),
    'owner': (A.OWNER_PAYABLE, A.PARTY_OTHER_OWES_US),
    'client': (A.PARTY_OTHER_WE_OWE, A.CLIENT_RECEIVABLE),
    'supplier': (A.PARTY_OTHER_WE_OWE, A.PARTY_OTHER_OWES_US),
    'garage': ('payable', 'receivable'),
}
EARNINGS = ('salary', 'bonus', 'allowance', 'overtime', 'deduction', 'advance', 'recover')
OUT = ('pay', 'advance', 'custom_payment', 'refund_sent')
IN = ('collect', 'custom_receipt', 'refund_received')
INSTANT = ('custom_payment', 'custom_receipt', 'refund_sent', 'refund_received')


def require(ok, message, status=422):
    if not ok:
        raise fin.FinanceError('invalid_entry', message, status=status)


def target(org, kind, pk, lock=False):
    if kind == 'garage':
        qs = Garage.objects.filter(organization=org)
    else:
        qs = Party.directory.filter(
            organization=org, kind={'client': 'customer', 'supplier': 'vendor'}.get(kind, kind)
        )
    row = (qs.select_for_update() if lock else qs).filter(pk=pk).first()
    require(row, 'Record not found.', 404)
    return row


def account_for(kind, side):
    if side.startswith('other_'):
        require(kind in ('owner', 'driver', 'client'), 'Choose a valid balance.')
        return A.PARTY_OTHER_WE_OWE if side == 'other_payable' else A.PARTY_OTHER_OWES_US
    return PAIRS[kind][side == 'receivable']


def balance(obj, account):
    if isinstance(obj, Garage):
        return obj.ledger_entries.filter(side=account).aggregate(v=Sum('delta'))['v'] or fin.ZERO
    return fin.balance(obj, account)


def receipt(org, obj, kind, row, txn, user, title, original='', recovery=0):
    garage = kind == 'garage'
    account = row.side if garage else row.account
    amount = txn.amount if txn else abs(row.delta)
    flags = [] if txn else ['noncash']
    if original:
        flags.append('reversal')
    lines = [finnotify.line(title, amount, cash=bool(txn))]
    if recovery and txn:
        lines.append(finnotify.line('Advance recovered', recovery, False))
    finnotify.emit(
        org,
        key=f'book:{kind}:{row.pk}',
        original_key=original,
        role=ROLE.get(kind, kind),
        party=None if garage else obj,
        garage=obj if garage else None,
        user=user,
        module=MODULE[kind],
        kind='reversal' if original else ('settlement' if txn else 'posting'),
        direction='reversed' if original else (
            'noncash' if not txn else 'paid' if txn.transaction_type == 'Expense' else 'received'
        ),
        title=title,
        amount=amount,
        txn_reference=txn.transaction_id if txn else '',
        txn_date=row.date,
        source_reference=row.reference,
        method=txn.payment_method if txn else '',
        period=getattr(row, 'period', ''),
        balance=balance(obj, account),
        balance_label='Remaining balance',
        lines=lines,
        flags=flags,
    )


@transaction.atomic
def post(org, kind, pk, user, data, key):
    obj = target(org, kind, pk, True)
    require(key and len(key) <= 100, 'A unique submission key is required.')
    digest = hashlib.sha256(f'{kind}:{pk}:{data.model_dump_json()}'.encode()).hexdigest()
    request, created = IdempotencyRecord.objects.get_or_create(
        organization=org, action='book.entry', key=key, defaults={'payload_hash': digest, 'object_id': 0}
    )
    if not created:
        require(request.payload_hash == digest, 'This submission key was already used.', 409)
        return {'entryId': request.object_id, 'replayed': True}

    def finish(entry):
        request.object_id = entry.pk
        request.save(update_fields=['object_id'])
        return {'entryId': entry.pk, 'replayed': False}

    garage = kind == 'garage'
    action = data.action
    name = data.purpose.strip()
    require(name, 'Enter a purpose.')
    side = data.side
    if action in EARNINGS:
        require(kind == 'employee', 'Select an employee.')
        side = 'receivable' if action == 'advance' else 'payable'
    if action in INSTANT:
        side = 'payable' if action in OUT else 'receivable'
    account = account_for(kind, side)
    ref = data.reference.strip()
    period = data.period or ''
    if period:
        period = fin.month_key(period)
    amount = fin.money(data.amount, allow_zero=action in ('salary', 'pay'))
    recovery = fin.money(data.recovery, allow_zero=True)
    require(amount < 10**10 and recovery < 10**10, 'Amount too large.')
    require(not recovery or (kind == 'employee' and action == 'pay'), 'Recovery requires a salary payment.')
    if action in EARNINGS:
        profile = obj.office
        if action == 'salary':
            require(period and profile.active, 'Select an active employee and salary month.')
            require(profile.joining_date <= fin.month_bounds(period)[1], 'Salary month precedes joining.')
            require(
                not obj.ledger_entries.filter(
                    account=account,
                    period=period,
                    entry_type=T.ACCRUAL,
                    source_type='office_salary',
                    reversed_by__isnull=True,
                ).exists(),
                'Salary already posted for this month.',
                409,
            )
            amount = fin.money(profile.monthly_salary)
        elif action == 'recover':
            recovery, amount = amount, fin.ZERO
    if action == 'pay':
        require(
            side.endswith('payable') and amount + recovery > 0,
            'Choose a payable and enter a payment or recovery.',
        )
    if action == 'collect':
        require(side.endswith('receivable'), 'Choose a receivable.')
    if recovery:
        require(
            recovery <= balance(obj, A.EMPLOYEE_ADVANCE), 'Recovery exceeds the outstanding advance.', 409
        )
    if action in ('pay', 'collect', 'deduction', 'decrease', 'recover'):
        require(amount + recovery <= balance(obj, account), 'Amount exceeds the outstanding balance.', 409)
    if action == 'opening':
        require(ref, 'Enter a distinct opening reference.')
        require(
            not obj.ledger_entries.filter(
                entry_type='opening', reference__iexact=ref, reversed_by__isnull=True
            ).exists(),
            'Opening reference already used.',
            409,
        )
    elif action in IN + OUT:
        require(ref, 'Enter a unique payment reference.')
        require(
            not obj.ledger_entries.filter(
                reference__iexact=ref, reversed_by__isnull=True, reverses__isnull=True
            ).exists(),
            'Reference already used for this record.',
            409,
        )
    vehicle = None
    if data.vehicle_id:
        vehicle = Vehicle.objects.filter(organization=org, pk=data.vehicle_id).first()
        require(vehicle, 'Vehicle not found.', 404)
    token = f'book:{request.pk}'
    description = name + (' — ' + data.notes.strip() if data.notes.strip() else '')
    if action == 'collect' and kind == 'client' and account == A.CLIENT_RECEIVABLE:
        # Invoice allocation must remain on the existing customer collection path.
        with fin.paid_from(data.account_id):
            entry, _, _ = fin.party_payment(
                org, pk, 'customer', user, amount, data.date, data.method, ref, description, token, vehicle
            )
        return finish(entry)
    if garage and action == 'pay':
        with fin.paid_from(data.account_id):
            entry, _, _ = workshop.pay_garage(
                org, pk, user, amount, data.date, data.method, ref, description, vehicle, token
            )
        return finish(entry)

    cash = action in IN + OUT and amount > 0
    txn = None
    if cash:
        label = (
            'Salary payment' if kind == 'employee' and action == 'pay' else action.replace('_', ' ').title()
        )
        method = data.method
        selected = fin.resolve_account(org, method, data.account_id)
        require(selected, 'Select an active cash or bank account.')
        txn = fin._post_account_txn(
            org,
            user,
            data.date,
            'Expense' if action in OUT else 'Income',
            label,
            obj.name,
            amount,
            method,
            ref,
            name,
            vehicle.registration if vehicle else '',
            'office_' + action,
            token,
            account=selected,
        )

    def append(acct, delta, entry_type, suffix='', movement=None):
        common = dict(
            reference=ref,
            payment_method=data.method if movement else '',
            vehicle=vehicle,
            description=description,
            transaction=movement,
        )
        if garage:
            return workshop.post(
                org, obj, entry_type, delta, data.date, user, token + suffix, side=acct, **common
            )[0]
        return fin.post_entry(
            org,
            obj,
            acct,
            entry_type,
            delta,
            data.date,
            user,
            token + suffix,
            period=period,
            source_type='office_' + action,
            source_id=str(request.pk),
            **common,
        )[0]

    if action in INSTANT:
        # Cash on the spot. The charge and its settlement leave prior dues unchanged.
        append(account, amount, T.ADJUSTMENT, ':charge')
    if recovery:
        append(A.EMPLOYEE_ADVANCE, -recovery, T.SETTLEMENT, ':recovery')
    decrease = action in INSTANT or action in ('decrease', 'deduction', 'pay', 'recover', 'collect')
    delta = -(amount + recovery) if decrease else amount
    entry_type = {'opening': T.OPENING, 'salary': T.ACCRUAL, 'advance': T.ISSUE, 'recover': T.SETTLEMENT}.get(
        action, ('receipt' if garage and action in IN else T.PAYMENT) if cash else T.ADJUSTMENT
    )
    entry = append(account, delta, entry_type, movement=txn)
    audit(
        org,
        user,
        'book.' + action,
        kind,
        pk,
        after={'entry': entry.pk, 'amount': amount, 'recovery': recovery, 'account': account},
    )
    if txn:
        receipt(org, obj, kind, entry, txn, user, label + ' - ' + name, recovery=recovery)
    elif kind in ('employee', 'garage'):
        label = 'Advance recovery' if recovery else action.replace('_', ' ').title()
        receipt(org, obj, kind, entry, None, user, f'{label} - {name}')
    return finish(entry)


@transaction.atomic
def reverse(org, kind, pk, user, row_id, reason):
    require(reason.strip(), 'Enter a reason for the correction.')
    obj = target(org, kind, pk, True)
    entry = obj.ledger_entries.filter(pk=row_id).first()
    require(entry, 'Entry not found.', 404)
    if kind == 'garage' and entry.entry_type == 'payment' and (entry.unique_key or '').startswith('gpay:'):
        return workshop.reverse_garage_payment(org, row_id, user, reason).pk
    key = entry.unique_key or ''
    require(
        (key.startswith('book:') and key.count(':') == 1)
        or (entry.entry_type == 'opening' and key.startswith('opening:')),
        'Use the original workflow to reverse this item.',
    )
    require(not hasattr(entry, 'reversed_by'), 'Already reversed.', 409)
    linked = list(obj.ledger_entries.filter(unique_key__in=[key + ':charge', key + ':recovery']))
    rows = [entry, *linked]
    garage = kind == 'garage'
    changes = {}
    for row in rows:
        acct = row.side if garage else row.account
        changes[acct] = changes.get(acct, 0) - row.delta
    for acct, change in changes.items():
        require(balance(obj, acct) + change >= 0, 'Reverse the settlement first.', 409)
    rev_txn = None
    today = timezone.localdate()
    if entry.transaction_id:
        src = entry.transaction
        rev_txn = fin._post_account_txn(
            org,
            user,
            today,
            'Income' if src.transaction_type == 'Expense' else 'Expense',
            'Reversal: ' + src.category,
            obj.name,
            src.amount,
            src.payment_method,
            src.reference,
            reason,
            src.vehicle_reg,
            'office_reversal',
            'rev:' + key,
            account=src.from_account or src.to_account,
        )
    for row in rows:
        extra = dict(
            reverses=row,
            description=reason,
            reference=row.reference,
            vehicle=row.vehicle,
            transaction=rev_txn if row == entry else None,
        )
        if garage:
            rev = workshop.post(
                org, obj, 'reversal', -row.delta, today, user, 'rev:' + row.unique_key, side=row.side, **extra
            )[0]
        else:
            rev = fin.post_entry(
                org,
                obj,
                row.account,
                'reversal',
                -row.delta,
                today,
                user,
                'rev:' + row.unique_key,
                period=row.period,
                source_type='office_reversal',
                **extra,
            )[0]
        if row == entry:
            main = rev
    if rev_txn or kind in ('employee', 'garage'):
        title = 'Payment reversal' if rev_txn else 'Non-cash entry reversed'
        receipt(org, obj, kind, main, rev_txn, user, title, f'book:{kind}:{entry.pk}')
    audit(
        org, user, 'book.reverse', kind, pk, reason=reason, after={'entry': entry.pk, 'correction': main.pk}
    )
    return main.pk
