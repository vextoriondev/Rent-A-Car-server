"""Expense approval workflow: draft -> pending -> approved -> paid (or rejected / reversed).
Recognition (the decision that the cost is valid) is separate from settlement (the cash/bank movement): only `pay` and `adjust`
create AccountTransaction rows, and a request is paid at most once (row lock + status check + idempotency key), so approval and payment
can never deduct the same amount twice."""
from datetime import date
from decimal import Decimal
from django.db import IntegrityError, transaction
from django.utils import timezone
from ..models import AccountTransaction, ExpenseRequest as R, ExpenseRequestEvent, FinancialAccount, Vehicle
from . import finance as fin, fin_events
from .audit import audit

S = R.Status
EDITABLE = (S.DRAFT, S.PENDING, S.REJECTED, S.APPROVED)


def _name(user):
    return (user.get_username() if getattr(user, 'pk', None) else '')[:150]


def _event(req, user, action, note='', detail=None):
    ExpenseRequestEvent.objects.create(request=req, action=action, actor=user if getattr(user, 'pk', None) else None, actor_name=_name(user), note=(note or '')[:500], detail=detail or {})


def _clean(org, data):
    amount = fin.money(data['amount'], field='Expense amount')
    if not str(data.get('category') or '').strip():
        raise fin.FinanceError('category_required', 'Expense category is required')
    if not str(data.get('title') or '').strip():
        raise fin.FinanceError('title_required', 'A title is required')
    reg = (data.get('vehicle_reg') or '').strip()
    if reg and not Vehicle.objects.filter(organization=org, registration=reg).exists():
        raise fin.FinanceError('vehicle_not_found', 'Related vehicle was not found')
    account = None
    if data.get('account_id'):
        account = FinancialAccount.objects.filter(pk=data['account_id'], organization=org, is_active=True).first()
        if not account:
            raise fin.FinanceError('account_not_found', 'Financial account not found')
    return {'expense_date': data['date'], 'category': data['category'].strip(), 'title': data['title'].strip(), 'note': (data.get('note') or '').strip(),
            'amount': amount, 'vehicle_reg': reg, 'paid_to': (data.get('paid_to') or '').strip(), 'payment_method': data.get('payment_method') or 'Cash',
            'recipient_phone': (data.get('recipient_phone') or '').strip(), 'recipient_email': (data.get('recipient_email') or '').strip(),
            'account': account, 'reference': (data.get('reference') or '').strip()}


def _snapshot(req):
    return {'date': req.expense_date.isoformat(), 'category': req.category, 'title': req.title, 'amount': str(req.amount), 'vehicle': req.vehicle_reg,
            'paid_to': req.paid_to, 'method': req.payment_method, 'account': req.account.name if req.account_id else '', 'reference': req.reference}


def create(org, user, data, submit=False, key=None):
    fields = _clean(org, data)
    if key:
        prior = R.objects.filter(organization=org, idempotency_key=f'req:{key}').first()
        if prior:
            return prior, True
    try:
        with transaction.atomic():
            req = R.objects.create(organization=org, request_no=fin.new_txn_id('EXR'), requested_by=user if getattr(user, 'pk', None) else None,
                                   idempotency_key=f'req:{key}' if key else None, **fields)
            _event(req, user, 'created', detail=_snapshot(req))
            if submit:
                _submit(req, user)
    except IntegrityError:
        prior = R.objects.filter(organization=org, idempotency_key=f'req:{key}').first()
        if prior:
            return prior, True
        raise
    audit(org, user, 'expense_request.create', 'expense_request', req.pk, after=_snapshot(req))
    return req, False


def _locked(org, pk):
    # lock only the request row: PostgreSQL refuses FOR UPDATE across the nullable side of the joins to account / txn
    req = R.objects.select_for_update(of=('self',)).filter(pk=pk, organization=org).select_related('account', 'txn').first()
    if not req:
        raise fin.FinanceError('not_found', 'Expense request not found', status=404)
    return req


def _need(req, allowed, what):
    if req.status not in allowed:
        raise fin.FinanceError('wrong_status', f'A {req.get_status_display().lower()} expense cannot be {what}', status=409)


def _submit(req, user):
    req.status, req.submitted_at, req.rejection_reason = S.PENDING, timezone.now(), ''
    req.save(update_fields=['status', 'submitted_at', 'rejection_reason', 'updated_at'])
    _event(req, user, 'submitted')


def submit(org, user, pk):
    with transaction.atomic():
        req = _locked(org, pk)
        _need(req, (S.DRAFT, S.REJECTED), 'submitted')
        _submit(req, user)
    audit(org, user, 'expense_request.submit', 'expense_request', pk)
    return req


def update(org, user, pk, data):
    """Edit before payment. A change to an approved request sends it back for approval; a rejected one returns to draft."""
    fields = _clean(org, data)
    with transaction.atomic():
        req = _locked(org, pk)
        _need(req, EDITABLE, 'edited here. A paid expense is corrected with an adjustment or a reversal')
        before = _snapshot(req)
        for k, v in fields.items():
            setattr(req, k, v)
        if req.status == S.APPROVED:
            req.status, req.decided_by, req.decided_at = S.PENDING, None, None
            note = 'Changed after approval; approval is needed again'
        elif req.status == S.REJECTED:
            req.status, req.rejection_reason = S.DRAFT, ''
            note = 'Edited after rejection; back to draft'
        else:
            note = ''
        req.save()
        _event(req, user, 'edited', note, {'before': before, 'after': _snapshot(req)})
    audit(org, user, 'expense_request.edit', 'expense_request', pk, before=before, after=_snapshot(req))
    return req


def delete_draft(org, user, pk):
    with transaction.atomic():
        req = _locked(org, pk)
        _need(req, (S.DRAFT,), 'deleted')
        snap = _snapshot(req)
        req.delete()
    audit(org, user, 'expense_request.delete', 'expense_request', pk, before=snap)


def approve(org, user, pk):
    with transaction.atomic():
        req = _locked(org, pk)
        _need(req, (S.PENDING,), 'approved')
        req.status, req.decided_by, req.decided_at, req.rejection_reason = S.APPROVED, user, timezone.now(), ''
        req.save()
        _event(req, user, 'approved')
    audit(org, user, 'expense_request.approve', 'expense_request', pk, after={'amount': req.amount})
    return req


def reject(org, user, pk, reason):
    if not (reason or '').strip():
        raise fin.FinanceError('reason_required', 'A rejection reason is required')
    with transaction.atomic():
        req = _locked(org, pk)
        _need(req, (S.PENDING,), 'rejected')
        req.status, req.decided_by, req.decided_at, req.rejection_reason = S.REJECTED, user, timezone.now(), reason.strip()[:500]
        req.save()
        _event(req, user, 'rejected', reason)
    audit(org, user, 'expense_request.reject', 'expense_request', pk, reason=reason)
    return req


def _post(org, user, req, key, account=None):
    """The one place a request becomes cash/bank movement: one Expense transaction, from a real account."""
    if req.reference and AccountTransaction.objects.filter(organization=org, reference=req.reference).exclude(pk=getattr(req.txn, 'pk', None)).exists():
        raise fin.FinanceError('duplicate_reference', f"A transaction with reference '{req.reference}' already exists", status=409)
    acct = account or req.account or fin.resolve_account(org, req.payment_method)
    if acct is None:
        raise fin.FinanceError('account_required', 'Choose the financial account the money is paid from')
    acct = FinancialAccount.objects.select_for_update().get(pk=acct.pk)
    t = AccountTransaction.objects.create(
        organization=org, transaction_id=fin.new_txn_id('EXP'), idempotency_key=key, date=req.expense_date, transaction_type='Expense', category=req.category,
        related_person=req.paid_to, vehicle_reg=req.vehicle_reg, amount=req.amount, payment_method=req.payment_method, reference=req.reference,
        description=f'{req.title}: {req.note}', from_account=acct, source='expense_request', created_by=user if getattr(user, 'pk', None) else None)
    fin.move_balance(acct, -req.amount)
    fin_events.daily_expense(org, t, req.title, user, (req.recipient_phone, req.recipient_email))
    return t, acct


def pay(org, user, pk, account_id=None, method=None, pay_date=None):
    """Settle an approved request from a chosen account. Idempotent: a second call finds it already paid and changes nothing."""
    with transaction.atomic():
        req = _locked(org, pk)
        if req.status == S.PAID:
            return req, True
        _need(req, (S.APPROVED,), 'paid')
        account = None
        if account_id:
            account = FinancialAccount.objects.filter(pk=account_id, organization=org, is_active=True).first()
            if not account:
                raise fin.FinanceError('account_not_found', 'Financial account not found')
        if method:
            req.payment_method = method
        if pay_date:
            req.expense_date = pay_date
        t, acct = _post(org, user, req, f'expreq-pay:{req.pk}', account)
        req.status, req.paid_by, req.paid_at, req.txn, req.account = S.PAID, user, timezone.now(), t, acct
        req.save()
        _event(req, user, 'paid', detail={'transaction': t.transaction_id, 'account': acct.name, 'amount': str(req.amount)})
    audit(org, user, 'expense_request.pay', 'expense_request', pk, after={'amount': req.amount, 'account': acct.name})
    return req, False


def _undo_txn(org, user, req, reason):
    t = req.txn
    key = f'expreq-rev:{req.pk}:{t.pk}'
    if AccountTransaction.objects.filter(organization=org, idempotency_key=key).exists():
        raise fin.FinanceError('already_reversed', 'Already reversed', status=409)
    rev = fin._post_account_txn(org, user, date.today(), 'Income', f'Reversal: {t.category}', t.related_person, t.amount, t.payment_method, t.reference,
                          f'Reversal of {t.transaction_id}: {reason}', t.vehicle_reg, 'expense_reversal', key, account=t.from_account)
    fin_events.expense_reversed(org, t, rev, user)


def reverse(org, user, pk, reason):
    if not (reason or '').strip():
        raise fin.FinanceError('reason_required', 'A reason is required')
    with transaction.atomic():
        req = _locked(org, pk)
        _need(req, (S.PAID,), 'reversed')
        _undo_txn(org, user, req, reason.strip())
        req.status = S.REVERSED
        req.save()
        _event(req, user, 'reversed', reason, {'transaction': req.txn.transaction_id})
    audit(org, user, 'expense_request.reverse', 'expense_request', pk, reason=reason)
    return req


def adjust(org, user, pk, data, reason):
    """Correct a PAID expense without touching posted history: the original payment is reversed and a replacement payment is posted,
    in one transaction. Cash 100,000 -> pay 5,000 (95,000) -> correct to 7,000: +5,000 reversal, -7,000 replacement = 93,000."""
    if not (reason or '').strip():
        raise fin.FinanceError('reason_required', 'A reason is required')
    fields = _clean(org, data)
    with transaction.atomic():
        req = _locked(org, pk)
        _need(req, (S.PAID,), 'adjusted')
        before = _snapshot(req)
        old = req.txn
        _undo_txn(org, user, req, f'corrected: {reason.strip()}')
        for k, v in fields.items():
            setattr(req, k, v)
        t, acct = _post(org, user, req, f'expreq-pay:{req.pk}:{old.pk}', req.account)
        req.txn, req.account = t, acct
        req.save()
        _event(req, user, 'adjusted', reason, {'before': before, 'after': _snapshot(req), 'replaced': old.transaction_id, 'replacement': t.transaction_id})
    audit(org, user, 'expense_request.adjust', 'expense_request', pk, before=before, after=_snapshot(req), reason=reason)
    return req


def as_dict(req, with_events=False):
    d = {'id': req.pk, 'requestNo': req.request_no, 'date': req.expense_date.isoformat(), 'category': req.category, 'title': req.title, 'note': req.note,
         'amount': fin.S(req.amount), 'vehicleReg': req.vehicle_reg, 'paidTo': req.paid_to, 'paymentMethod': req.payment_method,
         'recipientPhone': req.recipient_phone, 'recipientEmail': req.recipient_email,
         'accountId': req.account_id, 'account': req.account.name if req.account_id else '', 'reference': req.reference, 'status': req.status,
         'statusLabel': req.get_status_display(), 'requestedBy': req.requested_by.get_username() if req.requested_by_id else '',
         'submittedAt': req.submitted_at.isoformat() if req.submitted_at else None, 'approvedBy': req.decided_by.get_username() if req.decided_by_id and req.status != S.REJECTED else '',
         'approvedAt': req.decided_at.isoformat() if req.decided_at and req.status != S.REJECTED else None, 'rejectionReason': req.rejection_reason,
         'paidAt': req.paid_at.isoformat() if req.paid_at else None, 'transactionId': req.txn.transaction_id if req.txn_id else ''}
    if with_events:
        d['history'] = [{'action': e.action, 'by': e.actor_name, 'at': e.at.isoformat(), 'note': e.note, 'detail': e.detail} for e in req.events.all()]
    return d
