"""What each existing financial operation *means* for notifications. Called by the financial services, inside their transaction.
Amounts and balances are read from the records just posted; nothing here calculates or changes money."""
from decimal import Decimal
from django.db.models import Sum
from ..models import AccountTransaction, GarageLedgerEntry, PartyLedgerEntry as E
from .finnotify import emit, line

ZERO = Decimal('0')
A = E.Account
FUEL_WORDS = ('petrol', 'diesel', 'octane', 'fuel', 'gas', 'cng', 'lpg')


def _bal(party, account):
    return E.objects.filter(party=party, account=account).aggregate(v=Sum('delta'))['v'] or ZERO


def _is_fuel(*texts):
    return any(w in (t or '').lower() for t in texts for w in FUEL_WORDS)


def _txn(org, key):
    t = AccountTransaction.objects.filter(organization=org, idempotency_key=key).first()
    return t.transaction_id if t else None


# ── driver ───────────────────────────────────────────────────────────────────
def salary_settled(org, sp, user):
    fuel_cash_out = sp.fuel_gas_settled if sp.fuel_gas_mode == 'cash' and sp.fuel_gas_account == A.DRIVER_FUEL_REIMB else ZERO
    fuel_cash_in = sp.fuel_gas_settled if sp.fuel_gas_mode == 'cash' and sp.fuel_gas_account == A.DRIVER_FUEL_GAS else ZERO
    lines = []
    if sp.amount_paid:
        lines.append(line('Salary paid', sp.amount_paid))
    if fuel_cash_out:
        lines.append(line('Fuel/Gas reimbursed', fuel_cash_out))
    if fuel_cash_in:
        lines.append(line('Fuel/Gas money returned by driver', fuel_cash_in))
    if sp.advance_adjusted:
        lines.append(line('Advance deducted', sp.advance_adjusted, False))
    if sp.fuel_gas_settled and sp.fuel_gas_mode == 'salary_deduction':
        lines.append(line('Fuel/Gas deducted', sp.fuel_gas_settled, False))
    if sp.fuel_gas_settled and sp.fuel_gas_mode == 'salary_addition':
        lines.append(line('Fuel/Gas reimbursement added to salary', sp.fuel_gas_settled, False))
    paid = sp.amount_paid + fuel_cash_out
    if paid:
        direction, amount, kind, title, flags = 'paid', paid, 'driver_salary', 'Salary payment', []
    elif fuel_cash_in:
        direction, amount, kind, title, flags = 'received', fuel_cash_in, 'driver_fuel_return', 'Fuel/Gas money returned', []
    else:
        amount = sum((Decimal(x['amount']) for x in lines), ZERO)
        if not amount:
            return
        direction, kind, title, flags = 'noncash', 'driver_salary_settlement', 'Salary adjustment', ['noncash']
    month = f'{sp.salary_month}-01'
    from datetime import date
    emit(org, key=f'salary:{sp.pk}', kind=kind, module='drivers', title=title, direction=direction, amount=amount, role='driver', party=sp.driver,
         lines=lines, flags=flags, period=date.fromisoformat(month).strftime('%b %Y'), method=sp.payment_method, txn_date=sp.payment_date,
         source_reference=sp.reference, balance=sp.remaining_salary_due, balance_label='Remaining salary due', user=user,
         txn_reference=_txn(org, f'salpay-txn:{sp.pk}:salary') or _txn(org, f'salpay-txn:{sp.pk}:fuelcash'))


def salary_reversed(org, sp, user):
    fuel_cash = sp.fuel_gas_settled if sp.fuel_gas_mode == 'cash' else ZERO
    amount = sp.amount_paid or fuel_cash or (sp.advance_adjusted + sp.fuel_gas_settled)
    if not amount:
        return
    rev = AccountTransaction.objects.filter(organization=org, source='salary_reversal', description__startswith='Reversal of ',
                                            related_person=sp.driver.name).order_by('-id').first()
    emit(org, key=f'salary-rev:{sp.pk}', original_key=f'salary:{sp.pk}', kind='reversal', module='drivers', title='Salary payment reversal',
         direction='reversed', amount=amount, role='driver', party=sp.driver, flags=['reversal'], user=user, method=sp.payment_method,
         txn_reference=rev.transaction_id if rev else None)


def driver_issue(org, entry, user, kind, txn=None, vehicle=None):
    """Advance, or fuel/gas money. `company_owes` fuel is only a payable (the driver paid from their own pocket): no cash moved."""
    d = entry.party
    if kind == 'advance':
        emit(org, key=f'issue:{entry.pk}', kind='driver_advance', module='drivers', title='Advance payment', direction='paid', amount=entry.delta,
             role='driver', party=d, method=entry.payment_method, txn_date=entry.date, source_reference=entry.reference,
             balance=_bal(d, A.DRIVER_ADVANCE), balance_label='Advance outstanding', user=user, txn_reference=txn.transaction_id if txn else None,
             lines=[line('Advance', entry.delta)])
    elif entry.account == A.DRIVER_FUEL_GAS:
        emit(org, key=f'issue:{entry.pk}', kind='driver_fuel', module='drivers', title='Fuel/Gas payment', direction='paid', amount=entry.delta,
             role='driver', party=d, flags=['fuel'], vehicle_reg=vehicle.registration if vehicle else '', method=entry.payment_method,
             txn_date=entry.date, source_reference=entry.reference, user=user, txn_reference=txn.transaction_id if txn else None,
             lines=[line('Fuel/Gas', entry.delta)])
    else:
        emit(org, key=f'issue:{entry.pk}', kind='driver_fuel_payable', module='drivers', title='Fuel/Gas reimbursement recorded', direction='noncash',
             amount=entry.delta, role='driver', party=d, flags=['noncash', 'fuel'], vehicle_reg=vehicle.registration if vehicle else '',
             txn_date=entry.date, source_reference=entry.reference, balance=_bal(d, A.DRIVER_FUEL_REIMB), balance_label='Reimbursement due to you',
             user=user, lines=[line('Fuel/Gas reimbursement due', entry.delta, False)])


def issue_reversed(org, entry, user, txn=None):
    cash = entry.account in (A.DRIVER_ADVANCE, A.DRIVER_FUEL_GAS)
    emit(org, key=f'issue-rev:{entry.pk}', original_key=f'issue:{entry.pk}', kind='reversal', module='drivers',
         title='Advance reversal' if entry.account == A.DRIVER_ADVANCE else 'Fuel/Gas reversal', direction='reversed', amount=entry.delta,
         role='driver', party=entry.party, flags=['reversal'] + ([] if cash else ['noncash']), user=user, txn_reference=txn.transaction_id if txn else None)


def driver_payout(org, entry, txn, user):
    amount = -entry.delta
    emit(org, key=f'payout:{entry.pk}', kind='driver_payout', module='drivers', title='Salary payout', direction='paid', amount=amount, role='driver',
         party=entry.party, method=entry.payment_method, txn_date=entry.date, source_reference=entry.reference, balance=_bal(entry.party, A.DRIVER_SALARY),
         balance_label='Remaining salary due', user=user, txn_reference=txn.transaction_id, lines=[line('Salary payout', amount)])


# ── owner / client ───────────────────────────────────────────────────────────
def ledger_payment(org, entry, party, kind, balance, txn, user, vehicle=None):
    amount = -entry.delta
    owner = kind == 'owner'
    emit(org, key=f'ledgerpay:{entry.pk}', kind='owner_payment' if owner else 'client_collection', module='owners' if owner else 'clients',
         title='Owner payment' if owner else 'Payment received', direction='paid' if owner else 'received', amount=amount,
         role='owner' if owner else 'client', party=party, vehicle_reg=vehicle.registration if vehicle else '', method=entry.payment_method,
         txn_date=entry.date, source_reference=entry.reference, balance=balance, balance_label='Remaining payable' if owner else 'Remaining due',
         user=user, txn_reference=txn.transaction_id, lines=[line('Owner payment' if owner else 'Payment received', amount)])


def invoice_payment(org, invoice, payment, txn_reference, user=None):
    emit(org, key=f'invpay:{payment.pk}', kind='invoice_payment', module='clients', title='Invoice payment received', direction='received',
         amount=payment.amount, role='client', party=invoice.client, invoice_number=invoice.invoice_number, method=payment.payment_method,
         txn_date=payment.date, source_reference=payment.reference, balance=_bal(invoice.client, A.CLIENT_RECEIVABLE), balance_label='Remaining due',
         user=user, txn_reference=txn_reference, lines=[line(f'Invoice {invoice.invoice_number}', payment.amount)])


def invoice_raised(org, invoice, user=None):
    emit(org, key=f'invoice:{invoice.pk}', kind='invoice_raised', module='clients', title=f'Invoice {invoice.invoice_number} raised',
         direction='noncash', amount=invoice.total_amount, role='client', party=invoice.client, invoice_number=invoice.invoice_number,
         flags=['noncash'], txn_date=invoice.issue_date, balance=_bal(invoice.client, A.CLIENT_RECEIVABLE), balance_label='Remaining due', user=user)


def vehicle_payment(org, txn, direction, vehicle, party, invoice, user):
    role = {'driver': 'driver', 'owner': 'owner', 'customer': 'client'}.get(party.kind, '') if party else ''
    balance, label = None, ''
    if invoice:
        party, role = invoice.client, 'client'
        balance, label = _bal(party, A.CLIENT_RECEIVABLE), 'Remaining due'
    emit(org, key=f'vehpay:{txn.pk}', kind='vehicle_payment', module='accounts',
         title='Vehicle payment received' if direction == 'receive' else 'Vehicle payment made',
         direction=('received' if direction == 'receive' else 'paid') if role else ('received' if direction == 'receive' else 'expense'),
         amount=txn.amount, role=role, party=party if role else None, party_name='' if role else txn.related_person, vehicle_reg=vehicle.registration,
         invoice_number=invoice.invoice_number if invoice else '', method=txn.payment_method, txn_date=txn.date, source_reference=txn.reference,
         balance=balance, balance_label=label, user=user, txn_reference=txn.transaction_id, lines=[line('Vehicle payment', txn.amount)])


def owner_charge(org, entry, user):
    emit(org, key=f'charge:{entry.pk}', kind='owner_charge', module='owners', title='Extra amount added to your payable', direction='noncash',
         amount=entry.delta, role='owner', party=entry.party, flags=['noncash'], vehicle_reg=entry.vehicle.registration if entry.vehicle_id else '',
         txn_date=entry.date, source_reference=entry.reference, balance=_bal(entry.party, A.OWNER_PAYABLE), balance_label='Total payable to you', user=user)


def rent_accrued(org, acc, user):
    from datetime import date
    emit(org, key=f'rent:{acc.pk}', kind='rent_accrual', module='owners', title='Monthly rent recorded as payable', direction='noncash',
         amount=acc.amount, role='owner', party=acc.owner, flags=['noncash'], vehicle_reg=acc.vehicle.registration,
         period=date.fromisoformat(f'{acc.period}-01').strftime('%b %Y'), balance=_bal(acc.owner, A.OWNER_PAYABLE), balance_label='Total payable to you', user=user)


def rent_reversed(org, acc, user):
    emit(org, key=f'rent-rev:{acc.pk}', original_key=f'rent:{acc.pk}', kind='reversal', module='owners', title='Rent accrual reversal',
         direction='reversed', amount=acc.amount, role='owner', party=acc.owner, flags=['reversal', 'noncash'], vehicle_reg=acc.vehicle.registration, user=user)


# ── garage ───────────────────────────────────────────────────────────────────
def _gbal(garage):
    return GarageLedgerEntry.objects.filter(garage=garage).aggregate(v=Sum('delta'))['v'] or ZERO


def garage_payment(org, entry, txn, user):
    amount = -entry.delta
    emit(org, key=f'gpay:{entry.pk}', kind='garage_payment', module='maintenance', title='Garage payment', direction='paid', amount=amount,
         role='vendor', garage=entry.garage, vehicle_reg=entry.vehicle.registration if entry.vehicle_id else '', method=entry.payment_method,
         txn_date=entry.date, source_reference=entry.reference, balance=_gbal(entry.garage), balance_label='Remaining payable', user=user,
         txn_reference=txn.transaction_id, lines=[line('Garage payment', amount)])


def garage_payment_reversed(org, entry, txn, user):
    emit(org, key=f'gpay-rev:{entry.pk}', original_key=f'gpay:{entry.pk}', kind='reversal', module='maintenance', title='Garage payment reversal',
         direction='reversed', amount=-entry.delta, role='vendor', garage=entry.garage, flags=['reversal'], user=user,
         txn_reference=txn.transaction_id if txn else None)


def garage_bill(org, entry, what, user):
    """what: bill | adjustment | cancel. A bill is a payable being recognised: no money moves."""
    if not entry:
        return
    titles = {'bill': 'Garage bill recorded', 'adjustment': 'Garage bill adjusted', 'cancel': 'Garage bill cancelled'}
    emit(org, key=f'g{what}:{entry.pk}', kind=f'garage_{what}', module='maintenance', title=titles[what], direction='noncash', amount=abs(entry.delta),
         role='vendor', garage=entry.garage, flags=['noncash'] + (['reversal'] if what == 'cancel' else []),
         vehicle_reg=entry.vehicle.registration if entry.vehicle_id else '', txn_date=entry.date, source_reference=entry.reference,
         balance=_gbal(entry.garage), balance_label='Remaining payable', user=user)


# ── general ──────────────────────────────────────────────────────────────────
def custom_transaction(org, txn, user):
    income = txn.transaction_type == 'Income'
    emit(org, key=f'custom:{txn.pk}', kind='custom', module='accounts', title=f'Custom {"credit" if income else "debit"}: {txn.custom_title}'[:160],
         direction='received' if income else 'expense', amount=txn.amount, role='', party_name=txn.related_person, vehicle_reg=txn.vehicle_reg,
         method=txn.payment_method, txn_date=txn.date, source_reference=txn.reference, flags=['custom'] + (['fuel'] if _is_fuel(txn.custom_title) else []),
         user=user, txn_reference=txn.transaction_id, lines=[line(txn.custom_title, txn.amount)])


def daily_expense(org, txn, title, user=None):
    """A typed payee name is not a contact record, so only Admin is told. A vehicle on an expense never implies its driver."""
    emit(org, key=f'expense:{txn.pk}', kind='expense', module='expenses', title=f'Expense: {txn.category}', direction='expense', amount=txn.amount,
         role='', party_name=txn.related_person, vehicle_reg=txn.vehicle_reg, method=txn.payment_method, txn_date=txn.date,
         source_reference=txn.reference, flags=['fuel'] if _is_fuel(txn.category) else [], user=user, txn_reference=txn.transaction_id,
         lines=[line(title or txn.category, txn.amount)])


def account_transfer(org, txn, source, target, user=None):
    emit(org, key=f'transfer:{txn.pk}', kind='transfer', module='accounts', title=f'Transfer {source} to {target}'[:160], direction='transfer',
         amount=txn.amount, role='', flags=['noncash'], txn_date=txn.date, source_reference=txn.reference, user=user, txn_reference=txn.transaction_id)


# ── agreements engine (Billing / Settlements pages) ──────────────────────────
def agreement_payment(org, payment, user):
    party = payment.party
    role = {'driver': 'driver', 'owner': 'owner', 'customer': 'client'}[party.kind]
    received = role == 'client'
    title = {'customer_payment': 'Payment received', 'owner_payout': 'Owner payment', 'driver_payout': 'Driver payment', 'salary_advance': 'Salary advance'}[payment.kind]
    emit(org, key=f'agrpay:{payment.pk}', kind='driver_advance' if payment.kind == 'salary_advance' else 'agreement_payment', module='billing', title=title,
         direction='received' if received else 'paid', amount=payment.amount, role=role, party=party, method=payment.method, txn_date=payment.event_date,
         source_reference=payment.reference, user=user, lines=[line(title, payment.amount)])


def agreement_expense(org, expense, user):
    cash = expense.paid_by == 'operator'
    emit(org, key=f'agrexp:{expense.pk}', kind='agreement_expense', module='expenses', title=f'Vehicle cost: {expense.category}'[:160],
         direction='expense' if cash else 'noncash', amount=expense.amount, role='', flags=([] if cash else ['noncash']) + (['fuel'] if _is_fuel(expense.category) else []),
         txn_date=expense.event_date, source_reference=expense.reference, user=user)


def agreement_expense_reversed(org, expense, user):
    emit(org, key=f'agrexp-rev:{expense.pk}', original_key=f'agrexp:{expense.pk}', kind='reversal', module='expenses', title='Vehicle cost reversal',
         direction='reversed', amount=expense.amount, role='', flags=['reversal'] + ([] if expense.paid_by == 'operator' else ['noncash']), user=user)
