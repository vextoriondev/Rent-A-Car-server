"""TASIN invoices and their money.

Invariant kept by every function here:  client receivable = dues without an invoice (opening / earlier balances)
                                                          + unpaid amount of the open invoices.
So the same debt can never be collected twice, whether the money is taken against an invoice, at client level or through a vehicle.
Collections are append-only: a mistake is undone by a reversal, never by editing or deleting."""
from datetime import date
from decimal import Decimal

from django.db import transaction

from . import finance as fin
from . import fin_events
from .trips import stamp
from .audit import audit
from ..models import AccountTransaction, Duty, Organization, PartyLedgerEntry, TasinInvoice, TasinInvoiceItem, TasinInvoicePayment

ZERO = Decimal('0')


def open_invoices(org, client):
    """Unpaid invoices, oldest due date first, locked."""
    rows = TasinInvoice.objects.select_for_update().filter(organization=org, client=client).exclude(status='Cancelled').order_by('due_date', 'pk')
    return [i for i in rows if i.total_amount > i.paid_amount]


def _apply(inv, amount, on_date, method, account, reference, note):
    """Record `amount` (negative for a reversal) on the invoice itself. Money and ledger are posted by the caller."""
    number = inv.payments.count() + 1
    payment = TasinInvoicePayment.objects.create(invoice=inv, payment_id=f'PAY-{inv.invoice_number}-{number:02d}', date=on_date, amount=amount,
                                                 payment_method=method, account=account, reference=(reference or '')[:120], notes=note or '')
    inv.paid_amount += amount
    inv.status = 'Paid' if inv.paid_amount >= inv.total_amount else ('Partially Paid' if inv.paid_amount > 0 else 'Sent')
    inv.save(update_fields=['paid_amount', 'status', 'updated_at'])
    return payment


def allocate_collection(org, client, amount, receivable_before, on_date, method, account, reference, note):
    """Settle invoices with a client-level collection. The oldest debt is paid first: dues that have no invoice (opening or earlier
    balances), then invoices by due date."""
    invoices = open_invoices(org, client)
    uninvoiced = max(receivable_before - sum((i.total_amount - i.paid_amount for i in invoices), ZERO), ZERO)
    left = amount - min(amount, uninvoiced)
    for inv in invoices:
        if left <= 0:
            break
        part = min(left, inv.total_amount - inv.paid_amount)
        _apply(inv, part, on_date, method, account, reference, note or 'Client collection')
        left -= part


def _validate_items(custom_items):
    for item in custom_items:
        if not item.description.strip():
            raise fin.FinanceError('invalid_item', 'Every line needs a description')
        if item.quantity <= 0 or item.unit_price <= 0:
            raise fin.FinanceError('invalid_amount', 'Quantity and unit price must be more than zero')


def create(org, client, user, payload, number_for, key=''):
    """-> (invoice, replayed)."""
    _validate_items(payload.custom_items)
    if payload.due_date < payload.issue_date:
        raise fin.FinanceError('invalid_dates', 'The due date cannot be before the issue date')
    if payload.discount < 0 or payload.tax < 0:
        raise fin.FinanceError('invalid_amount', 'Discount and tax cannot be negative')
    duty_ids = list(dict.fromkeys(payload.duty_ids))
    if not duty_ids and not payload.custom_items:
        raise fin.FinanceError('empty_invoice', 'Add at least one duty or one line to the invoice')
    with transaction.atomic():
        Organization.objects.select_for_update().get(pk=org.pk)      # one invoice numbering at a time per organization
        fin.lock_party(org, client.pk)
        if key:
            prior = PartyLedgerEntry.objects.filter(organization=org, unique_key=f'invoice-key:{key}').first()
            if prior:
                return TasinInvoice.objects.get(pk=int(prior.source_id)), True
        duties = list(Duty.objects.select_for_update().filter(pk__in=duty_ids, organization=org).order_by('date', 'pk'))
        if len(duties) != len(duty_ids):
            raise fin.FinanceError('duty_not_found', 'One of the selected duties was not found', status=404)
        for d in duties:
            if d.client_id != client.pk:
                raise fin.FinanceError('duty_other_client', f'Duty {d.duty_id} belongs to another client')
            if d.status == 'Cancelled':
                raise fin.FinanceError('duty_cancelled', f'Duty {d.duty_id} is cancelled and cannot be billed')
            if d.is_invoiced:
                raise fin.FinanceError('duty_invoiced', f'Duty {d.duty_id} is already on an invoice', status=409)
        subtotal = sum((d.total_amount for d in duties), ZERO) + sum((fin.money(i.quantity * i.unit_price) for i in payload.custom_items), ZERO)
        if payload.discount > subtotal + payload.tax:
            raise fin.FinanceError('discount_exceeds_total', f'The discount (৳{payload.discount}) is larger than the invoice amount (৳{subtotal + payload.tax})')
        total = subtotal - payload.discount + payload.tax          # zero is allowed: a fully discounted (free) job
        if subtotal <= 0:
            raise fin.FinanceError('invalid_amount', 'The invoice lines must add up to more than zero')
        inv = TasinInvoice.objects.create(organization=org, invoice_number=number_for(org), client=client, client_name=client.name,
                                          issue_date=payload.issue_date, due_date=payload.due_date, discount=payload.discount, tax=payload.tax,
                                          subtotal=subtotal, total_amount=total, notes=payload.notes or '', status='Sent')
        for d in duties:
            start = stamp(d.started_at) or f'{d.date} {d.start_time}'
            end = stamp(d.ended_at) or d.end_time
            period = f'{start} to {end}' if end else start
            desc = f'Trip on {period}: {d.vehicle_reg} / {d.driver_name} / {d.owner_name} / {d.pickup_location} → {d.destination}'
            TasinInvoiceItem.objects.create(invoice=inv, duty=d, description=desc[:255],
                                            quantity=1, unit_price=d.total_amount, total_price=d.total_amount)
            d.is_invoiced, d.invoice = True, inv
            d.save(update_fields=['is_invoiced', 'invoice'])
        for i in payload.custom_items:
            TasinInvoiceItem.objects.create(invoice=inv, description=i.description.strip(), quantity=i.quantity, unit_price=i.unit_price,
                                            total_price=fin.money(i.quantity * i.unit_price))
        if total > 0:
            fin.post_entry(org, client, fin.A.CLIENT_RECEIVABLE, fin.T.INVOICE, total, inv.issue_date, user,
                           unique_key=f'invoice-key:{key}' if key else f'invoice:{inv.pk}', reference=inv.invoice_number,
                           description=f'Invoice {inv.invoice_number}', source_type='invoice', source_id=str(inv.pk))
            fin_events.invoice_raised(org, inv, user)
    return inv, False


def pay(org, invoice_id, user, amount, on_date, method='Cash', account_id=None, reference='', note='', key=''):
    """-> (invoice, replayed). The amount is capped by both the invoice balance and what the client still owes."""
    amount = fin.money(amount)
    with transaction.atomic():
        head = TasinInvoice.objects.filter(pk=invoice_id, organization=org).first()
        if not head:
            raise fin.FinanceError('not_found', 'Invoice not found', status=404)
        client = fin.lock_party(org, head.client_id)                  # same lock order as client collections: client, then invoice
        inv = TasinInvoice.objects.select_for_update().get(pk=head.pk)
        if key:
            prior = PartyLedgerEntry.objects.filter(organization=org, unique_key=f'invpay-key:{key}').first()
            if prior:
                if prior.source_id != str(inv.pk) or -prior.delta != amount:
                    raise fin.FinanceError('idempotency_conflict', 'This request key was already used for a different payment', status=409)
                return inv, True
        if inv.status == 'Cancelled':
            raise fin.FinanceError('invoice_void', 'This invoice has been cancelled', status=409)
        remaining = inv.total_amount - inv.paid_amount
        if amount > remaining:
            raise fin.FinanceError('exceeds_invoice', f'Payment amount (৳{amount}) exceeds remaining due (৳{remaining})')
        owed = fin.balance(client, fin.A.CLIENT_RECEIVABLE)
        if amount > owed:
            raise fin.FinanceError('exceeds_balance', f'The client owes only ৳{max(owed, ZERO)}; this invoice was already collected at client level')
        txn = fin._post_account_txn(org, user, on_date, 'Income', 'Customer Collection', inv.client_name, amount, method, reference or inv.invoice_number,
                                    f'Invoice Payment for {inv.invoice_number}: {note or "Settlement"}', source='invoice_payment',
                                    key=f'invpay-txn:{key}' if key else None, account=account_id)
        payment = _apply(inv, amount, on_date, method, txn.to_account, reference, note)
        fin.post_entry(org, client, fin.A.CLIENT_RECEIVABLE, fin.T.PAYMENT, -amount, on_date, user,
                       unique_key=f'invpay-key:{key}' if key else f'invpay:{inv.pk}:{payment.pk}', payment_method=method,
                       reference=reference or inv.invoice_number, description=f'Payment for {inv.invoice_number}',
                       source_type='invoice_payment', source_id=str(inv.pk))
        audit(org, user, 'invoice.payment', 'invoice', inv.pk, after={'amount': amount, 'date': on_date})
        fin_events.invoice_payment(org, inv, payment, txn.transaction_id, user)
    return inv, False


def reverse_payment(org, invoice_id, payment_pk, user, reason):
    """Give a recorded collection back: the client owes it again and the money leaves the account it went into."""
    reason = (reason or '').strip()
    if not reason:
        raise fin.FinanceError('reason_required', 'Give the reason for the reversal')
    with transaction.atomic():
        head = TasinInvoice.objects.filter(pk=invoice_id, organization=org).first()
        if not head:
            raise fin.FinanceError('not_found', 'Invoice not found', status=404)
        client = fin.lock_party(org, head.client_id)
        inv = TasinInvoice.objects.select_for_update().get(pk=head.pk)
        payment = inv.payments.filter(pk=payment_pk, amount__gt=0).first()
        if not payment:
            raise fin.FinanceError('not_found', 'Payment not found', status=404)
        unique = f'invpay-reversal:{payment.pk}'
        if PartyLedgerEntry.objects.filter(organization=org, unique_key=unique).exists():
            raise fin.FinanceError('already_reversed', 'This payment was already reversed', status=409)
        txn = fin._post_account_txn(org, user, date.today(), 'Expense', 'Reversal: Customer Collection', inv.client_name, payment.amount, payment.payment_method,
                              inv.invoice_number, f'Reversal of {payment.payment_id}: {reason}', source='invoice_reversal', account=payment.account_id)
        _apply(inv, -payment.amount, date.today(), payment.payment_method, payment.account, f'REV {payment.payment_id}', reason)
        fin.post_entry(org, client, fin.A.CLIENT_RECEIVABLE, fin.T.REVERSAL, payment.amount, date.today(), user, unique_key=unique,
                       reference=inv.invoice_number, description=f'Reversal of {payment.payment_id}: {reason}'[:500],
                       source_type='invoice_payment', source_id=str(inv.pk))
        audit(org, user, 'invoice.payment.reverse', 'invoice', inv.pk, reason=reason, after={'amount': payment.amount})
        fin_events.posting(org, unique, 'reversal', 'clients', f'Payment refunded for {inv.invoice_number}',
                           payment.amount, user, client, original=f'invpay:{payment.pk}', txn=txn,
                           balance=fin.balance(client, fin.A.CLIENT_RECEIVABLE), balance_label='Remaining due')
    return inv


def void(org, invoice_id, user, reason):
    """Cancel an invoice that has no money on it: the receivable is reversed and its duties can be billed again."""
    reason = (reason or '').strip()
    if not reason:
        raise fin.FinanceError('reason_required', 'Give the reason for cancelling the invoice')
    with transaction.atomic():
        head = TasinInvoice.objects.filter(pk=invoice_id, organization=org).first()
        if not head:
            raise fin.FinanceError('not_found', 'Invoice not found', status=404)
        client = fin.lock_party(org, head.client_id)
        inv = TasinInvoice.objects.select_for_update().get(pk=head.pk)
        if inv.status == 'Cancelled':
            raise fin.FinanceError('already_void', 'This invoice is already cancelled', status=409)
        if inv.paid_amount > 0:
            raise fin.FinanceError('invoice_has_payments', 'Reverse the payments on this invoice before cancelling it', status=409)
        entry = PartyLedgerEntry.objects.filter(organization=org, entry_type=fin.T.INVOICE, source_type='invoice', source_id=str(inv.pk)).first()
        if entry:
            if fin.balance(client, fin.A.CLIENT_RECEIVABLE) < entry.delta:
                raise fin.FinanceError('invoice_collected', 'This invoice was already collected at client level; reverse that collection first', status=409)
            fin.reverse_entry(org, entry, user, reason)
        inv.status = 'Cancelled'
        inv.notes = (inv.notes + f'\nCancelled: {reason}').strip()
        inv.save(update_fields=['status', 'notes', 'updated_at'])
        Duty.objects.filter(organization=org, invoice=inv).update(is_invoiced=False, invoice=None)
        audit(org, user, 'invoice.void', 'invoice', inv.pk, reason=reason, before={'total': inv.total_amount})
        fin_events.posting(org, f'invoice-void:{inv.pk}', 'reversal', 'clients', f'Invoice {inv.invoice_number} cancelled',
                           inv.total_amount, user, client, original=f'invoice:{inv.pk}')
    return inv
