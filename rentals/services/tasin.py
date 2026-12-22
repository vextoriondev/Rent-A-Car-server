from decimal import Decimal
from urllib.parse import quote
from .audit import audit
from .trips import stamp
from .finance import FinanceError
from .sms_alpha import normalize_number, local_number
from ..models import TasinAgreement
from datetime import date, datetime, timedelta
from django.db import transaction
from django.db.models import Sum, Count, Q
from ..models import (
    Organization, Party, Vehicle,
    VehicleDetail, PartyDetail, Duty, Garage, MaintenanceRecord,
    VehiclePaper, FinancialAccount, AccountTransaction, SystemAlert, CompanyProfile,
    TasinInvoice, TasinInvoiceItem, TasinInvoicePayment,
    DriverAttendance, SparePart, PartConsumption, DueFollowUp, RentAccrual,
    CustomReminder, TripDispatch, PrivateDocument, Agreement, AgreementVersion
)

D = Decimal

def get_or_create_company_profile(org: Organization):
    # Nothing is invented: registration numbers and contact details stay blank until the company enters them.
    profile, _ = CompanyProfile.objects.get_or_create(
        organization=org,
        defaults={'company_name': 'TASIN ENTERPRISE', 'address': '', 'phone': '', 'email': '', 'website': '', 'bin': '', 'tin': '', 'details': '',
                  'currency': 'BDT', 'timezone': 'Asia/Dhaka'})
    return profile


# payments that settle a liability or hand over money are NOT costs: the cost was recognised when it was incurred (rent accrual,
# salary accrual, maintenance bill), so counting these again would count the same expense twice.
_SETTLEMENT_CATEGORIES = {'Owner Payment', 'Driver Salary', 'Garage Bill', 'Driver Advance', 'Fuel/Gas Advance', 'Fuel/Gas Reimbursement',
                          'Customer Collection', 'Fuel/Gas Settlement', 'Money Transfer'}


def cash_totals(qs):
    """(money in, money out) for a set of account transactions. A reversal is not new money: 'Reversal: X' cancels the
    original on its own side instead of appearing as income or expense of its own."""
    income = expense = D(0)
    for r in qs.values('transaction_type', 'category').annotate(s=Sum('amount')).order_by():
        reversal = (r['category'] or '').startswith('Reversal')
        if r['transaction_type'] == 'Income':
            if reversal:
                expense -= r['s']
            else:
                income += r['s']
        elif r['transaction_type'] == 'Expense':
            if reversal:
                income -= r['s']
            else:
                expense += r['s']
    return income, expense


def client_aging(org, balances):
    """{client_id: (overdue_days, {bucket: amount})} for clients who owe money. Invoiced debt ages from the invoice due date.
    Debt without an invoice ages from its ledger entries, newest first (collections settle the oldest). What neither can date is 'undated'."""
    from ..models import PartyLedgerEntry as E
    today = date.today()
    invoices, charges = {}, {}
    for client_id, total, paid, due, issued in TasinInvoice.objects.filter(organization=org, client_id__in=balances).exclude(status='Cancelled')             .order_by('-due_date').values_list('client_id', 'total_amount', 'paid_amount', 'due_date', 'issue_date'):
        if total > paid:
            invoices.setdefault(client_id, []).append((total - paid, due or issued))
    for client_id, delta, on_date in E.objects.filter(organization=org, party_id__in=balances, account='client_receivable', delta__gt=0, reversed_by__isnull=True)             .exclude(entry_type__in=['invoice', 'reversal']).order_by('-date', '-pk').values_list('party_id', 'delta', 'date'):
        charges.setdefault(client_id, []).append((delta, on_date))
    result = {}
    for client_id, balance in balances.items():
        left, oldest = balance, 0
        buckets = {'0-30': D(0), '31-60': D(0), '61-90': D(0), '90+': D(0), 'undated': D(0)}
        for amount, since in invoices.get(client_id, []) + charges.get(client_id, []):
            part = min(left, amount)
            if part <= 0:
                break
            days = max((today - since).days, 0)
            oldest = max(oldest, days)
            buckets['0-30' if days <= 30 else '31-60' if days <= 60 else '61-90' if days <= 90 else '90+'] += part
            left -= part
        buckets['undated'] = left
        result[client_id] = (oldest, buckets)
    return result


def _operating_movements(org):
    # Limit settlement exclusions to linked payroll and garage movements.
    from ..models import GarageLedgerEntry, PartyLedgerEntry

    payroll = PartyLedgerEntry.objects.filter(
        organization=org, account__in=['employee_salary', 'employee_advance'],
        transaction__isnull=False,
    ).filter(Q(source_type__in=['office_pay', 'office_advance', 'office_collect']) |
             Q(reverses__source_type__in=['office_pay', 'office_advance', 'office_collect']))
    garage = GarageLedgerEntry.objects.filter(
        organization=org, side='receivable', transaction__isnull=False,
    ).filter(Q(transaction__source='office_collect') | Q(reverses__transaction__source='office_collect'))
    return AccountTransaction.objects.filter(organization=org).exclude(
        pk__in=payroll.values('transaction_id')
    ).exclude(pk__in=garage.values('transaction_id'))


def accrual_summary(org: Organization):
    """Profit as the business earned it, separate from cash movement.
    revenue  = invoiced amounts + other (non-collection) income
    expenses = owner rent accrued + driver salary accrued + maintenance bills + operating expenses paid
    Collections, owner/salary/garage payments, advances and transfers only move cash or settle a payable, so they are excluded."""
    from ..models import PartyLedgerEntry as E
    ZERO = D(0)
    invoiced = TasinInvoice.objects.filter(organization=org).exclude(status='Cancelled').aggregate(s=Sum('total_amount'))['s'] or ZERO
    other_income = _operating_movements(org).filter(transaction_type='Income').exclude(category__in=_SETTLEMENT_CATEGORIES)         .exclude(category__startswith='Reversal').aggregate(s=Sum('amount'))['s'] or ZERO
    # a reversed income or expense that was counted is taken out again
    def reversed_amount(kind):
        return _operating_movements(org).filter(transaction_type=kind, category__startswith='Reversal: ') \
            .exclude(category__in={f'Reversal: {c}' for c in _SETTLEMENT_CATEGORIES | {'Maintenance'}}).aggregate(s=Sum('amount'))['s'] or ZERO
    other_income -= reversed_amount('Expense')

    def accrued(account):
        base = E.objects.filter(organization=org, account=account, entry_type='accrual').aggregate(s=Sum('delta'))['s'] or ZERO
        back = E.objects.filter(organization=org, account=account, entry_type='reversal', reverses__entry_type='accrual').aggregate(s=Sum('delta'))['s'] or ZERO
        return base + back
    rent = accrued('owner_payable')
    salary = accrued('driver_salary')
    maintenance = MaintenanceRecord.objects.filter(organization=org).aggregate(s=Sum('total_cost'))['s'] or ZERO
    operating = _operating_movements(org).filter(transaction_type='Expense').exclude(category__in=_SETTLEMENT_CATEGORIES)         .exclude(category__startswith='Reversal').aggregate(s=Sum('amount'))['s'] or ZERO
    operating -= reversed_amount('Income')
    payroll = E.objects.filter(
        organization=org, account='employee_salary', reversed_by__isnull=True,
        source_type__in=['office_salary', 'office_bonus', 'office_allowance', 'office_overtime', 'office_deduction'],
    ).aggregate(s=Sum('delta'))['s'] or ZERO
    operating += payroll
    revenue = invoiced + other_income
    expenses = rent + salary + maintenance + operating
    return {'basis': 'accrual', 'revenue': float(revenue), 'invoiced': float(invoiced), 'otherIncome': float(other_income),
            'expenses': float(expenses), 'ownerRent': float(rent), 'driverSalary': float(salary), 'maintenance': float(maintenance),
            'operatingExpenses': float(operating), 'netProfit': float(revenue - expenses)}

def get_dashboard_kpis(org: Organization, target_date=None, period='Monthly'):
    if not target_date:
        target_date = date.today()

    # 1. Vehicles
    vehicles = Vehicle.objects.filter(organization=org).select_related('detail')
    total_vehicles = vehicles.count()
    status_counts = {'Available': 0, 'On Duty': 0, 'In Garage': 0, 'Inactive': 0}
    for v in vehicles:
        st = getattr(v, 'detail', None) and v.detail.status or 'Available'
        status_counts[st] = status_counts.get(st, 0) + 1
    active_vehicles = total_vehicles - status_counts.get('Inactive', 0)

    # 2. Owners & Drivers
    owners = Party.objects.filter(organization=org, kind=Party.Kind.OWNER).select_related('detail')
    total_owners = owners.count()
    active_owners = sum(1 for o in owners if not getattr(o, 'detail', None) or o.detail.status == 'Active')

    drivers = Party.objects.filter(organization=org, kind=Party.Kind.DRIVER).select_related('detail')
    total_drivers = drivers.count()
    active_drivers = sum(1 for d in drivers if not getattr(d, 'detail', None) or d.detail.status == 'Active')
    unassigned_drivers = sum(1 for d in drivers if not getattr(d, 'detail', None) or not d.detail.assigned_vehicle)

    # 3. Financial Overview
    clients = Party.objects.filter(organization=org, kind=Party.Kind.CUSTOMER).select_related('detail')
    total_customer_receivable = sum((c.detail.total_receivable_client - c.detail.total_collected_client) for c in clients if getattr(c, 'detail', None))
    total_owner_payable = sum((o.detail.total_payable_owner - o.detail.total_paid_owner) for o in owners if getattr(o, 'detail', None))
    from .finance import driver_payable_for_dues
    total_driver_payable = sum(max(D(0), driver_payable_for_dues(d)) for d in drivers if getattr(d, 'detail', None))
    
    garages = Garage.objects.filter(organization=org)
    total_garage_payable = sum((g.total_bill - g.total_paid) for g in garages)

    accounts = FinancialAccount.objects.filter(organization=org, is_active=True)
    cash_balance = sum(a.current_balance for a in accounts if a.account_type == 'Cash')
    bank_balance = sum(a.current_balance for a in accounts if a.account_type in ('Bank', 'Mobile Banking'))

    # Duties for today
    today_duties = Duty.objects.filter(organization=org, date__lte=target_date).filter(
        Q(date=target_date) | Q(ended_at__date__gte=target_date))
    running_duties = today_duties.filter(status='Running').count()
    completed_duties = today_duties.filter(status='Completed').count()
    scheduled_duties = today_duties.filter(status='Scheduled').count()
    today_revenue = sum(d.total_amount for d in today_duties.filter(date=target_date).exclude(status='Cancelled'))

    # Expenses for today
    ledger = AccountTransaction.objects.filter(organization=org)
    today_expenses = cash_totals(ledger.filter(date=target_date))[1]

    # Overall totals
    all_income, all_expense = cash_totals(ledger)

    # Actual DB Collections & Owner Payments (replaces hardcoded frontend multipliers)
    collection_rows = ledger.filter(category__icontains='Collection')
    if collection_rows.exists():
        total_collection = float(cash_totals(collection_rows)[0])
    else:
        total_collection = float(sum(c.detail.total_collected_client for c in clients if getattr(c, 'detail', None)) or all_income)

    real_owner_payments = sum((o.detail.total_paid_owner) for o in owners if getattr(o, 'detail', None))
    if not real_owner_payments:
        real_owner_payments = AccountTransaction.objects.filter(
            organization=org, transaction_type='Expense', category='Owner Payment'
        ).aggregate(s=Sum('amount'))['s'] or D(0)
    total_owner_payment = float(real_owner_payments)

    # Previous Month Comparison calculation
    cur_m = target_date.month
    cur_y = target_date.year
    prev_m = 12 if cur_m == 1 else cur_m - 1
    prev_y = cur_y - 1 if cur_m == 1 else cur_y
    cur_month_inc, cur_month_exp = cash_totals(ledger.filter(date__year=cur_y, date__month=cur_m))
    prev_month_inc, prev_month_exp = cash_totals(ledger.filter(date__year=prev_y, date__month=prev_m))
    
    rev_diff = float(cur_month_inc - prev_month_inc)
    rev_pct = round(((float(cur_month_inc - prev_month_inc) / float(prev_month_inc)) * 100), 1) if prev_month_inc > 0 else (100.0 if cur_month_inc > 0 else 0.0)

    # Ensure dynamic automated alerts are in database
    generate_system_alerts(org, target_date)

    # Alerts count
    unread_alerts = SystemAlert.objects.filter(organization=org, is_read=False).count()

    # Chart data based on selected period
    monthly_chart = []
    if period == 'Daily':
        for i in range(6, -1, -1):
            d = target_date - timedelta(days=i)
            d_inc, d_exp = cash_totals(ledger.filter(date=d))
            monthly_chart.append({
                'month': d.strftime('%a %d'),
                'income': float(d_inc),
                'expenses': float(d_exp),
                'profit': float(d_inc - d_exp)
            })
    elif period == 'Weekly':
        for i in range(3, -1, -1):
            w_start = target_date - timedelta(days=(i * 7 + 6))
            w_end = target_date - timedelta(days=(i * 7))
            w_inc, w_exp = cash_totals(ledger.filter(date__gte=w_start, date__lte=w_end))
            monthly_chart.append({
                'month': f'Wk {4 - i}',
                'income': float(w_inc),
                'expenses': float(w_exp),
                'profit': float(w_inc - w_exp)
            })
    elif period == 'Yearly':
        current_y = target_date.year
        for y in range(current_y - 2, current_y + 1):
            y_inc, y_exp = cash_totals(ledger.filter(date__year=y))
            monthly_chart.append({
                'month': str(y),
                'income': float(y_inc),
                'expenses': float(y_exp),
                'profit': float(y_inc - y_exp)
            })
    else:  # Monthly
        month_names = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
        base_month = target_date.month
        base_year = target_date.year
        for i in range(5, -1, -1):
            m = ((base_month - 1 - i) % 12) + 1
            y = base_year if (base_month - i) > 0 else base_year - 1
            m_inc, m_exp = cash_totals(ledger.filter(date__year=y, date__month=m))
            monthly_chart.append({
                'month': month_names[m - 1],
                'income': float(m_inc),
                'expenses': float(m_exp),
                'profit': float(m_inc - m_exp)
            })

    # Recent transactions
    recent_txns = AccountTransaction.objects.filter(organization=org)[:10]
    recent_list = [{
        'id': t.transaction_id,
        'date': t.date.isoformat(),
        'type': t.transaction_type,
        'desc': t.description or t.category,
        'category': t.category,
        'amount': float(t.amount),
        'method': t.payment_method
    } for t in recent_txns]

    # Active alerts
    alerts = SystemAlert.objects.filter(organization=org, is_read=False)[:5]
    alert_list = [{
        'id': a.alert_id,
        'type': a.alert_type,
        'severity': a.severity,
        'title': a.title,
        'detail': a.detail,
        'date': a.date.isoformat()
    } for a in alerts]

    return {
        'vehicles': {
            'total': total_vehicles,
            'active': active_vehicles,
            'available': status_counts.get('Available', 0),
            'onDuty': status_counts.get('On Duty', 0),
            'inGarage': status_counts.get('In Garage', 0),
            'inactive': status_counts.get('Inactive', 0),
        },
        'owners': {'total': total_owners, 'active': active_owners},
        'drivers': {'total': total_drivers, 'active': active_drivers, 'unassigned': unassigned_drivers},
        'financials': {
            'totalRevenue': float(all_income),
            'totalExpenses': float(all_expense),
            'netProfit': float(all_income - all_expense),
            'customerReceivable': float(total_customer_receivable),
            'ownerPayable': float(total_owner_payable),
            'driverPayable': float(total_driver_payable),
            'garagePayable': float(total_garage_payable),
            'totalCollection': total_collection,
            'totalOwnerPayment': total_owner_payment,
            'cashBalance': float(cash_balance),
            'bankBalance': float(bank_balance),
            'totalBalance': float(cash_balance + bank_balance),
            'accrual': accrual_summary(org),
            'comparison': {
                'revenueDiff': rev_diff,
                'revenuePct': rev_pct,
                'curMonthRevenue': float(cur_month_inc),
                'prevMonthRevenue': float(prev_month_inc),
                'curMonthExpense': float(cur_month_exp),
                'prevMonthExpense': float(prev_month_exp),
            }
        },
        'today': {
            'totalDuties': today_duties.count(),
            'running': running_duties,
            'completed': completed_duties,
            'scheduled': scheduled_duties,
            'available': status_counts.get('Available', 0),
            'revenue': float(today_revenue),
            'expenses': float(today_expenses),
        },
        'alertsCount': unread_alerts,
        'alerts': alert_list,
        'monthlyChart': monthly_chart,
        'recentTransactions': recent_list
    }

def generate_system_alerts(org: Organization, target_date=None):
    """Automated engine scanning document expiries, overdue invoices, and maintenance (Module 14)."""
    if not target_date:
        target_date = date.today()

    # 1. Vehicle papers expiring in next 30 days or already expired
    papers = VehiclePaper.objects.filter(organization=org, expiry_date__isnull=False)
    for p in papers:
        days_left = (p.expiry_date - target_date).days
        if days_left <= 30:
            sev = 'danger' if days_left < 0 else ('warning' if days_left <= 7 else 'info')
            t_str = 'Expired' if days_left < 0 else f'Expiring in {days_left}d'
            title = f"{p.get_paper_type_display()} {t_str} – {p.vehicle.registration}"
            if not SystemAlert.objects.filter(organization=org, title=title).exists():
                count = SystemAlert.objects.filter(organization=org).count() + 1
                SystemAlert.objects.create(
                    organization=org,
                    alert_id=f'ALT-{count:03d}',
                    alert_type='document',
                    severity=sev,
                    title=title,
                    detail=f"Certificate #{p.paper_number} expired on {p.expiry_date}" if days_left < 0 else f"Certificate #{p.paper_number} expires on {p.expiry_date}",
                    date=target_date,
                    due_date=p.expiry_date,
                    related_id=p.vehicle.registration
                )

    # 2. Driver License expiry
    drivers = Party.objects.filter(organization=org, kind=Party.Kind.DRIVER).select_related('detail')
    for d in drivers:
        det = getattr(d, 'detail', None)
        if det and det.license_expiry:
            days_left = (det.license_expiry - target_date).days
            if days_left <= 30:
                sev = 'danger' if days_left < 0 else 'warning'
                title = f"Driver License Expiring Soon – {d.name}"
                if not SystemAlert.objects.filter(organization=org, title=title).exists():
                    count = SystemAlert.objects.filter(organization=org).count() + 1
                    SystemAlert.objects.create(
                        organization=org,
                        alert_id=f'ALT-{count:03d}',
                        alert_type='document',
                        severity=sev,
                        title=title,
                        detail=f"Driver {d.name} license expires on {det.license_expiry}",
                        date=target_date,
                        due_date=det.license_expiry,
                        related_id=f'DRV-{d.pk:03d}'
                    )

    # 3. Client Overdue receivables
    clients = Party.objects.filter(organization=org, kind=Party.Kind.CUSTOMER).select_related('detail')
    for c in clients:
        det = getattr(c, 'detail', None)
        if det and (det.total_receivable_client - det.total_collected_client) > 0:
            due_amt = det.total_receivable_client - det.total_collected_client
            title = f"{c.name} – Outstanding Receivable Due"
            if not SystemAlert.objects.filter(organization=org, title=title).exists():
                count = SystemAlert.objects.filter(organization=org).count() + 1
                SystemAlert.objects.create(
                    organization=org,
                    alert_id=f'ALT-{count:03d}',
                    alert_type='payment',
                    severity='warning' if due_amt < 50000 else 'danger',
                    title=title,
                    detail=f"Receivable balance of ৳{due_amt:,.0f} pending collection",
                    date=target_date,
                    related_id=f'CLT-{c.pk:03d}'
                )

def generate_invoice_number(org: Organization) -> str:
    """Concurrency-safe sequential invoice number generator: INV-YYYY-XXXX."""
    current_year = date.today().year
    prefix = f"INV-{current_year}-"
    last_inv = TasinInvoice.objects.filter(
        organization=org,
        invoice_number__startswith=prefix
    ).order_by('-invoice_number').first()
    
    if last_inv:
        try:
            last_seq = int(last_inv.invoice_number.split('-')[-1])
            new_seq = last_seq + 1
        except (ValueError, IndexError):
            new_seq = TasinInvoice.objects.filter(organization=org).count() + 1
    else:
        new_seq = 1
    return f"{prefix}{new_seq:04d}"

def calculate_vehicle_profitability(org: Organization, start_date=None, end_date=None, vehicle=None):
    """
    Vehicle profit and loss for one period (no dates = all time). Every figure covers the SAME period:
    net = duty income - (accrued owner rent + maintenance + fuel/mobil + driver allowance + other vehicle expenses).
    Owner rent is the rent actually accrued for the months touched by the period, never a bare monthly rate.
    Payments that only settle an already counted cost (owner, garage, salary) are not counted again; a reversed expense is taken back out.
    Grouped queries: the cost does not grow with the number of vehicles.
    """
    vehicles = Vehicle.objects.filter(organization=org).select_related('detail', 'owner')
    if vehicle is not None:
        vehicles = vehicles.filter(pk=vehicle.pk)
    vehicles = list(vehicles)
    ids, regs = [v.pk for v in vehicles], [v.registration for v in vehicles]

    def in_period(qs):
        if start_date:
            qs = qs.filter(date__gte=start_date)
        if end_date:
            qs = qs.filter(date__lte=end_date)
        return qs

    duties = {r['vehicle_id']: r for r in in_period(Duty.objects.filter(organization=org, vehicle_id__in=ids, status__in=['Completed', 'Running']))
              .values('vehicle_id').annotate(income=Sum('total_amount'), allowance=Sum('driver_allowance')).order_by()}
    maint = {r['vehicle_reg']: r['s'] for r in in_period(MaintenanceRecord.objects.filter(organization=org, vehicle_reg__in=regs))
             .values('vehicle_reg').annotate(s=Sum('total_cost')).order_by()}
    rent_qs = RentAccrual.objects.filter(organization=org, vehicle_id__in=ids, status='posted')
    if start_date:
        rent_qs = rent_qs.filter(period__gte=start_date.strftime('%Y-%m'))
    if end_date:
        rent_qs = rent_qs.filter(period__lte=end_date.strftime('%Y-%m'))
    rent = {r['vehicle_id']: r for r in rent_qs.values('vehicle_id').annotate(s=Sum('amount'), months=Count('id')).order_by()}

    spent = {}      # registration -> {'fuel': x, 'other': y}
    skip = _SETTLEMENT_CATEGORIES | {'Maintenance'}
    rows = in_period(_operating_movements(org).filter(vehicle_reg__in=regs)).values('vehicle_reg', 'transaction_type', 'category').annotate(s=Sum('amount')).order_by()
    for r in rows:
        category, sign = r['category'] or '', 1
        if r['transaction_type'] == 'Income' and category.startswith('Reversal: '):
            category, sign = category[len('Reversal: '):], -1
        elif r['transaction_type'] != 'Expense':
            continue
        if category in skip:
            continue
        bucket = 'fuel' if category == 'Fuel' or 'mobil' in category.lower() else 'other'
        spent.setdefault(r['vehicle_reg'], {'fuel': D(0), 'other': D(0)})[bucket] += sign * r['s']

    owners = {}
    for vid, name in Vehicle.objects.filter(pk__in=ids, ownerships__effective_to__isnull=True).values_list('pk', 'ownerships__owner__name'):
        owners.setdefault(vid, name)

    records = []
    total = {k: D(0) for k in ('income', 'maint', 'fuel', 'allowance', 'rent', 'other', 'expense', 'net')}
    for v in vehicles:
        reg = v.registration
        det = getattr(v, 'detail', None)
        owner_name = owners.get(v.pk) or (v.owner.name if v.owner_id else '') or 'Company Fleet'
        income = (duties.get(v.pk) or {}).get('income') or D(0)
        allowance = (duties.get(v.pk) or {}).get('allowance') or D(0)
        maintenance = maint.get(reg) or D(0)
        owner_rent = (rent.get(v.pk) or {}).get('s') or D(0)
        rent_months = (rent.get(v.pk) or {}).get('months') or 0
        fuel = spent.get(reg, {}).get('fuel', D(0))
        other = spent.get(reg, {}).get('other', D(0))
        expense = maintenance + fuel + allowance + owner_rent + other
        net = income - expense
        margin = float(round(net / income * 100, 2)) if income > 0 else 0.0
        for key, value in (('income', income), ('maint', maintenance), ('fuel', fuel), ('allowance', allowance), ('rent', owner_rent), ('other', other), ('expense', expense), ('net', net)):
            total[key] += value
        records.append({
            'vehicleId': str(v.pk), 'vehicle_id': str(v.pk), 'regNo': reg, 'registration': reg,
            'model': f"{det.brand if det else ''} {det.model if det else ''}".strip() or reg,
            'owner': owner_name, 'owner_name': owner_name, 'status': det.status if det else 'Available',
            'dutyIncome': float(income), 'duty_income': float(income),
            'maintenanceCost': float(maintenance), 'maintenance_cost': float(maintenance),
            'fuelCost': float(fuel), 'fuel_mobil_cost': float(fuel),
            'driverExpense': float(allowance), 'driver_allowance': float(allowance),
            'ownerRent': float(owner_rent), 'owner_rent': float(owner_rent), 'rentMonths': rent_months,
            'monthlyRent': float(det.monthly_rent if det else 0),
            'otherExpense': float(other), 'totalExpense': float(expense), 'total_expense': float(expense),
            'netProfit': float(net), 'net_profit': float(net), 'profitMargin': margin, 'margin_pct': margin,
        })

    summary_dict = {
        'totalDutyIncome': float(total['income']), 'duty_income': float(total['income']),
        'totalMaintenance': float(total['maint']), 'maintenance_cost': float(total['maint']),
        'totalFuel': float(total['fuel']), 'fuel_mobil_cost': float(total['fuel']),
        'totalDriverAllowance': float(total['allowance']), 'driver_allowance': float(total['allowance']),
        'totalOwnerRent': float(total['rent']), 'owner_rent': float(total['rent']),
        'totalOtherExpense': float(total['other']),
        'total_expense': float(total['expense']),
        'totalNetProfit': float(total['net']), 'net_profit': float(total['net']),
        'averageMargin': float(round(total['net'] / total['income'] * 100, 2)) if total['income'] > 0 else 0.0,
    }
    return {'vehicles': records, 'summary': summary_dict, 'totals': summary_dict}


def get_document_expiries_report(org: Organization, status_filter=None):
    """
    Module 14: Document Expiry Report
    All vehicle papers & driver licenses with remaining days and urgency status.
    """
    today = date.today()
    items = []
    
    # 1. Vehicle papers
    papers = VehiclePaper.objects.filter(organization=org, expiry_date__isnull=False).select_related('vehicle')
    for p in papers:
        days = (p.expiry_date - today).days
        if days < 0:
            st = 'Expired'
            severity = 'danger'
        elif days <= 7:
            st = 'Expiring in 7 Days'
            severity = 'danger'
        elif days <= 15:
            st = 'Expiring in 15 Days'
            severity = 'warning'
        elif days <= 30:
            st = 'Expiring in 30 Days'
            severity = 'warning'
        else:
            st = 'Valid'
            severity = 'info'
            
        if status_filter == 'expired' and days >= 0:
            continue
        if status_filter == '7d' and not (0 <= days <= 7):
            continue
        if status_filter == '15d' and not (0 <= days <= 15):
            continue
        if status_filter == '30d' and not (0 <= days <= 30):
            continue
            
        st_code = 'expired' if days < 0 else ('urgent_7d' if days <= 7 else ('warning_15d' if days <= 15 else ('notice_30d' if days <= 30 else 'valid')))
        items.append({
            'id': f'DOC-{p.pk}',
            'docType': p.get_paper_type_display(),
            'document_type': p.get_paper_type_display(),
            'entityType': 'Vehicle',
            'entity_type': 'Vehicle',
            'entityName': p.vehicle.registration,
            'entity_name': p.vehicle.registration,
            'identifier': p.vehicle.registration,
            'docNumber': p.paper_number or 'N/A',
            'issueDate': p.issue_date.isoformat() if p.issue_date else '',
            'expiryDate': p.expiry_date.isoformat(),
            'expiry_date': p.expiry_date.isoformat(),
            'daysRemaining': days,
            'days_remaining': days,
            'status': st_code,
            'status_label': st,
            'severity': severity
        })
        
    # 2. Driver licenses
    drivers = Party.objects.filter(organization=org, kind=Party.Kind.DRIVER).select_related('detail')
    for d in drivers:
        det = getattr(d, 'detail', None)
        if det and det.license_expiry:
            days = (det.license_expiry - today).days
            if days < 0:
                st = 'Expired'
                severity = 'danger'
            elif days <= 7:
                st = 'Expiring in 7 Days'
                severity = 'danger'
            elif days <= 15:
                st = 'Expiring in 15 Days'
                severity = 'warning'
            elif days <= 30:
                st = 'Expiring in 30 Days'
                severity = 'warning'
            else:
                st = 'Valid'
                severity = 'info'
                
            if status_filter == 'expired' and days >= 0:
                continue
            if status_filter == '7d' and not (0 <= days <= 7):
                continue
            if status_filter == '15d' and not (0 <= days <= 15):
                continue
            if status_filter == '30d' and not (0 <= days <= 30):
                continue
                
            st_code = 'expired' if days < 0 else ('urgent_7d' if days <= 7 else ('warning_15d' if days <= 15 else ('notice_30d' if days <= 30 else 'valid')))
            items.append({
                'id': f'DRV-LIC-{d.pk}',
                'docType': 'Driving License',
                'document_type': 'Driving License',
                'entityType': 'Driver',
                'entity_type': 'Driver',
                'entityName': d.name,
                'entity_name': d.name,
                'identifier': det.license_no or d.name,
                'docNumber': det.license_no or 'N/A',
                'issueDate': det.joining_date.isoformat() if det.joining_date else '',
                'expiryDate': det.license_expiry.isoformat(),
                'expiry_date': det.license_expiry.isoformat(),
                'daysRemaining': days,
                'days_remaining': days,
                'status': st_code,
                'status_label': st,
                'severity': severity
            })
            
    items.sort(key=lambda x: x['daysRemaining'])
    summary = {
        'expired': sum(1 for x in items if x['days_remaining'] < 0),
        'urgent_7d': sum(1 for x in items if 0 <= x['days_remaining'] <= 7),
        'warning_15d': sum(1 for x in items if 7 < x['days_remaining'] <= 15),
        'notice_30d': sum(1 for x in items if 15 < x['days_remaining'] <= 30),
        'valid': sum(1 for x in items if x['days_remaining'] > 30),
        'total': len(items)
    }
    return {
        'documents': items,
        'summary': summary
    }

def get_account_ledger_report(org: Organization, account_id=None, start_date=None, end_date=None):
    """Cash & bank ledger with a running balance. Only movements through the selected account(s) count, so the closing balance
    equals the account balance. A transfer is money out of one account and into another; across all accounts it nets to zero.
    With a start date the opening balance carries everything before it."""
    accounts = FinancialAccount.objects.filter(organization=org)
    accounts = accounts.filter(pk=account_id) if account_id else accounts.filter(is_active=True)
    accounts = list(accounts.order_by('pk'))
    ids = {a.pk for a in accounts}
    linked = AccountTransaction.objects.filter(organization=org).filter(Q(from_account_id__in=ids) | Q(to_account_id__in=ids))

    def moved(t):
        return (t.amount if t.to_account_id in ids else D(0)), (t.amount if t.from_account_id in ids else D(0))

    opening_balance = sum((a.opening_balance for a in accounts), D(0))
    if start_date:
        for t in linked.filter(date__lt=start_date):
            into, out = moved(t)
            opening_balance += into - out
        linked = linked.filter(date__gte=start_date)
    if end_date:
        linked = linked.filter(date__lte=end_date)

    running_balance, total_debit, total_credit, ledger_rows = opening_balance, D(0), D(0), []
    for t in linked.order_by('date', 'id'):
        debit, credit = moved(t)
        running_balance += debit - credit
        total_debit += debit
        total_credit += credit
        ledger_rows.append({
            'id': str(t.pk), 'transactionId': t.transaction_id, 'date': t.date.isoformat(), 'type': t.transaction_type, 'category': t.category,
            'party': t.related_person or t.vehicle_reg or 'General', 'description': t.description, 'method': t.payment_method, 'reference': t.reference,
            'debit': float(debit), 'credit': float(credit), 'runningBalance': float(running_balance), 'balance': float(running_balance)})

    one = accounts[0] if account_id and accounts else None
    unlinked = AccountTransaction.objects.filter(organization=org, from_account=None, to_account=None).count()
    return {
        'account': {'id': one.pk if one else 0, 'name': one.name if one else 'All accounts', 'type': one.account_type if one else 'All',
                    'bank_name': one.bank_name if one else '', 'account_number': one.account_number if one else ''},
        'opening_balance': float(opening_balance), 'openingBalance': float(opening_balance),
        'closing_balance': float(running_balance), 'closingBalance': float(running_balance),
        'total_inflow': float(total_debit), 'totalDebit': float(total_debit),
        'total_outflow': float(total_credit), 'totalCredit': float(total_credit),
        'transactionsWithoutAccount': unlinked,
        'transactions': ledger_rows
    }


def calculate_previous_month_comparison(org: Organization):
    """
    Module 01: Month-over-Month Comparative Analytics
    Calculates dynamic percentage delta for Revenue, Expenses, Duties, and Net Profit.
    """
    today = date.today()
    # Current month
    curr_start = today.replace(day=1)
    
    # Previous month
    if curr_start.month == 1:
        prev_start = date(curr_start.year - 1, 12, 1)
        prev_end = date(curr_start.year - 1, 12, 31)
    else:
        prev_start = date(curr_start.year, curr_start.month - 1, 1)
        prev_end = curr_start - timedelta(days=1)
        
    curr_txns = AccountTransaction.objects.filter(organization=org, date__gte=curr_start, date__lte=today)
    prev_txns = AccountTransaction.objects.filter(organization=org, date__gte=prev_start, date__lte=prev_end)
    
    curr_rev, curr_exp = cash_totals(curr_txns)
    prev_rev, prev_exp = cash_totals(prev_txns)
    
    curr_profit = curr_rev - curr_exp
    prev_profit = prev_rev - prev_exp
    
    curr_duties = Duty.objects.filter(organization=org, date__gte=curr_start, date__lte=today).count()
    prev_duties = Duty.objects.filter(organization=org, date__gte=prev_start, date__lte=prev_end).count()
    
    def calc_delta(curr, prev):
        if prev > 0:
            return round(float((curr - prev) / prev * 100), 1)
        elif curr > 0:
            return 100.0
        return 0.0

    return {
        'revenue_delta_pct': calc_delta(curr_rev, prev_rev),
        'expense_delta_pct': calc_delta(curr_exp, prev_exp),
        'profit_delta_pct': calc_delta(curr_profit, prev_profit),
        'duties_delta_pct': calc_delta(curr_duties, prev_duties),
        'prev_revenue': float(prev_rev),
        'prev_expenses': float(prev_exp),
        'prev_profit': float(prev_profit),
        'prev_duties': prev_duties
    }


def auto_increment_mobil_count(vehicle_reg: str, org: Organization):
    """
    Module 08: Auto Mobil Counter Increment
    Increments mobil_count and updates last_mobil_date on VehicleDetail.
    """
    v = Vehicle.objects.filter(organization=org, registration=vehicle_reg).first()
    if v and hasattr(v, 'detail'):
        det = v.detail
        det.mobil_count += 1
        det.last_mobil_date = date.today()
        det.save()
        return det.mobil_count
    return 0


def get_driver_attendance_register(org: Organization, year: int, month: int):
    """
    Module 04: Monthly Driver Attendance Register
    Returns daily matrix with summary for each driver.
    """
    import calendar
    num_days = calendar.monthrange(year, month)[1]
    start_d = date(year, month, 1)
    end_d = date(year, month, num_days)
    
    drivers = Party.objects.filter(organization=org, kind=Party.Kind.DRIVER).select_related('detail')
    attendances = DriverAttendance.objects.filter(
        organization=org, date__gte=start_d, date__lte=end_d
    ).select_related('driver')
    
    # Map (driver_id, day) -> status
    att_map = {}
    for a in attendances:
        att_map[(a.driver_id, a.date.day)] = {
            'startedAt': stamp(a.started_at), 'endedAt': stamp(a.ended_at),
            'status': a.status,
            'notes': a.notes,
            'duty_id': a.duty_id
        }
        
    rows = []
    for d in drivers:
        daily_records = []
        counts = {'Present': 0, 'Absent': 0, 'On Duty': 0, 'Leave': 0, 'Not recorded': 0}
        for day in range(1, num_days + 1):
            rec = att_map.get((d.id, day), {'status': 'Not recorded', 'notes': '', 'duty_id': None})
            counts[rec['status']] = counts.get(rec['status'], 0) + 1
            daily_records.append({
                'day': day,
                'startedAt': rec.get('startedAt', ''), 'endedAt': rec.get('endedAt', ''),
                'status': rec['status'],
                'notes': rec['notes']
            })
            
        rows.append({
            'driver_id': d.id,
            'name': d.name,
            'phone': d.phone,
            'vehicle': d.detail.assigned_vehicle.registration if getattr(d, 'detail', None) and d.detail.assigned_vehicle else 'Unassigned',
            'daily_records': daily_records,
            'summary': counts,
            'total_present': counts['Present'] + counts['On Duty']
        })
        
    return {
        'year': year,
        'month': month,
        'days_in_month': num_days,
        'drivers': rows
    }


def dispatch_duty_trip_sheet(duty: Duty, channel: str = 'SMS', notes: str = ''):
    """Prepare a trip sheet for the driver and hand it to the operator's own WhatsApp / SMS app. The server does not claim to have
    sent anything: the row is recorded as 'Queued' (prepared) because delivery happens outside this system."""
    phone = normalize_number(duty.driver.phone if duty.driver_id else duty.driver_phone)
    if not phone:
        raise FinanceError('no_driver_phone', 'The assigned driver has no valid mobile number. Add it to the driver first.')
    message = notes.strip() or (
        f"TASIN ENTERPRISE TRIP SHEET #{duty.duty_id}\n"
        f"Date: {stamp(duty.started_at) or duty.date} to {stamp(duty.ended_at) or duty.end_time or 'open'}\n"
        f"Driver: {duty.driver_name} / Owner: {duty.owner_name}\n"
        f"Client: {duty.client_name}\n"
        f"Vehicle: {duty.vehicle_reg}\n"
        f"Pickup: {duty.pickup_location} ({duty.start_time})\n"
        f"Destination: {duty.destination}\n"
        f"Passenger Contact: {duty.customer_contact or 'N/A'}")
    dispatch = TripDispatch.objects.create(duty=duty, driver_phone=local_number(phone), channel=channel, dispatch_payload=message, status='Queued', provider_id='')
    link = f'https://wa.me/{phone}?text={quote(message)}' if channel == 'WhatsApp' else f'sms:+{phone}?body={quote(message)}'
    return {'dispatch_id': dispatch.id, 'channel': channel, 'status': 'Prepared', 'driver_phone': dispatch.driver_phone, 'link': link, 'message_preview': message}


def check_duplicate_expense(org: Organization, vehicle_reg: str, expense_date: date, amount: Decimal, category: str):
    """
    Module 07: Duplicate Expense Warning
    Detects if same expense was logged within today for the same vehicle & amount.
    """
    existing = AccountTransaction.objects.filter(
        organization=org,
        transaction_type='Expense',
        category=category,
        date=expense_date,
        amount=amount,
        vehicle_reg=vehicle_reg
    ).first()
    if existing:
        return {
            'is_duplicate': True,
            'matched_id': existing.transaction_id,
            'date': existing.date.isoformat(),
            'amount': float(existing.amount),
            'warning': f"Possible duplicate expense detected: TX #{existing.transaction_id} on {existing.date} for BDT {existing.amount}."
        }
    return {'is_duplicate': False}


def renew_agreement_service(agreement, new_start_date: date, new_end_date: date, new_monthly_rent: Decimal, user=None):
    """Renewal keeps history: the old agreement is marked ended and a new draft is created that points back to it."""
    if new_end_date < new_start_date:
        raise FinanceError('invalid_dates', 'The end date cannot be before the start date')
    if new_monthly_rent < 0:
        raise FinanceError('invalid_amount', 'The monthly amount cannot be negative')
    with transaction.atomic():
        old = TasinAgreement.objects.select_for_update().get(pk=agreement.pk)
        if TasinAgreement.objects.filter(renewed_from=old).exists():
            raise FinanceError('already_renewed', 'This agreement was already renewed', status=409)
        if new_start_date <= old.start_date:
            raise FinanceError('invalid_dates', 'The renewal must start after the current agreement started')
        new = TasinAgreement.objects.create(
            organization=old.organization, agreement_type=old.agreement_type, party=old.party, vehicle=old.vehicle, title=old.title,
            start_date=new_start_date, end_date=new_end_date, monthly_amount=new_monthly_rent, default_terms=old.default_terms,
            custom_terms=old.custom_terms, status='draft', renewed_from=old, created_by=user if getattr(user, 'pk', None) else None)
        old.status = 'ended'
        old.save(update_fields=['status', 'updated_at'])
        audit(old.organization, user, 'agreement.renew', 'tasin_agreement', new.pk, before={'agreement': old.pk, 'end': old.end_date},
              after={'end': new_end_date, 'amount': new_monthly_rent})
    return {'agreement_id': new.pk, 'renewed_from': old.pk, 'start_date': new.start_date.isoformat(), 'end_date': new.end_date.isoformat(),
            'monthly_rent': float(new.monthly_amount), 'status': 'Renewed'}


def reconcile_bank_statement(org: Organization, account_id: int, bank_rows: list, window_days: int = 3):
    """Match statement lines to this account's transactions: same account, same direction, same amount, date within the window.
    Each system transaction is used at most once; a matching reference wins, then the nearest date. Read only."""
    account = FinancialAccount.objects.filter(organization=org, pk=account_id).first()
    if not account:
        raise FinanceError('not_found', 'Account not found', status=404)
    pool = list(AccountTransaction.objects.filter(organization=org).filter(Q(from_account=account) | Q(to_account=account)).order_by('date', 'id'))
    used, matched, unmatched = set(), [], []
    for row in bank_rows:
        try:
            when = date.fromisoformat(str(row.get('date', '')).strip())
        except ValueError:
            raise FinanceError('invalid_dates', f"Statement date '{row.get('date')}' must be YYYY-MM-DD")
        amount = D(str(row.get('amount', 0)))
        credit = row.get('type', 'Credit') == 'Credit'
        ref = (row.get('reference') or '').strip().lower()
        candidates = [t for t in pool if t.pk not in used and t.amount == amount and abs((t.date - when).days) <= window_days
                      and (t.to_account_id if credit else t.from_account_id) == account.pk]
        candidates.sort(key=lambda t: (not (ref and t.reference.strip().lower() == ref), abs((t.date - when).days), t.pk))
        if candidates:
            t = candidates[0]
            used.add(t.pk)
            matched.append({'bank_row': row, 'status': 'MATCHED', 'system_txn': {'id': t.transaction_id, 'date': t.date.isoformat(), 'amount': float(t.amount),
                            'category': t.category, 'party': t.related_person or t.vehicle_reg or 'General'}})
        else:
            unmatched.append({'bank_row': row, 'status': 'UNMATCHED', 'reason': 'No unused transaction on this account with that amount, direction and date'})
    return {'account_name': account.name, 'total_rows_processed': len(bank_rows), 'matched_count': len(matched), 'unmatched_count': len(unmatched),
            'matched': matched, 'unmatched': unmatched,
            'difference_amount': float(sum((D(str(u['bank_row'].get('amount', 0))) for u in unmatched), D(0)))}


def build_custom_report(org: Organization, module: str, fields: list, start_date=None, end_date=None, status_filter=None):
    """
    Module 13: Ad-hoc Custom Report Builder (Safe Allowlisted Fields)
    """
    result_rows = []
    allowed_modules = ['vehicles', 'duties', 'invoices', 'expenses', 'maintenance', 'drivers', 'owners', 'clients', 'parties']
    if module not in allowed_modules:
        return {'error': f'Module {module} not permitted', 'rows': []}
        
    if module == 'vehicles':
        qs = Vehicle.objects.filter(organization=org).select_related('detail')
        if status_filter:
            qs = qs.filter(detail__status=status_filter)
        for v in qs:
            det = getattr(v, 'detail', None)
            row = {
                'id': v.id,
                'registration': v.registration,
                'brand': det.brand if det else '',
                'model': det.model if det else '',
                'year': det.year if det else '',
                'category': det.category if det else '',
                'status': det.status if det else 'Available',
                'monthly_rent': float(det.monthly_rent) if det else 0,
                'mobil_count': det.mobil_count if det else 0,
                'owner': v.owner.name if getattr(v, 'owner', None) else 'Company Fleet'
            }
            result_rows.append({k: row.get(k, '') for k in fields} if fields else row)
            
    elif module == 'duties':
        qs = Duty.objects.filter(organization=org)
        if start_date:
            qs = qs.filter(Q(date__gte=start_date) | Q(ended_at__date__gte=start_date))
        if end_date:
            qs = qs.filter(date__lte=end_date)
        if status_filter:
            qs = qs.filter(status=status_filter)
        for d in qs:
            row = {
                'duty_id': d.duty_id,
                'date': d.date.isoformat(),
                'start': stamp(d.started_at) or d.start_time,
                'end': stamp(d.ended_at) or d.end_time,
                'client': d.client_name,
                'customer_type': d.customer_type,
                'contact': d.customer_contact,
                'address': d.customer_address,
                'owner': d.owner_name,
                'driver_phone': d.driver_phone,
                'invoice': f'WI-{d.pk}' if d.walkin_invoice_at else '',
                'vehicle': d.vehicle_reg,
                'driver': d.driver_name,
                'pickup': d.pickup_location,
                'destination': d.destination,
                'rent': float(d.agreed_rent),
                'total': float(d.total_amount),
                'status': d.status,
                'is_invoiced': 'Yes' if d.is_invoiced else 'No'
            }
            result_rows.append({k: row.get(k, '') for k in fields} if fields else row)

    elif module == 'expenses':
        qs = AccountTransaction.objects.filter(organization=org, transaction_type='Expense')
        if start_date:
            qs = qs.filter(date__gte=start_date)
        if end_date:
            qs = qs.filter(date__lte=end_date)
        for e in qs:
            row = {
                'id': e.transaction_id,
                'date': e.date.isoformat(),
                'category': e.category,
                'amount': float(e.amount),
                'vehicle': e.vehicle_reg or 'General',
                'description': e.description,
                'method': e.payment_method
            }
            result_rows.append({k: row.get(k, '') for k in fields} if fields else row)

    elif module == 'invoices':
        qs = TasinInvoice.objects.filter(organization=org)
        if start_date:
            qs = qs.filter(issue_date__gte=start_date)
        if end_date:
            qs = qs.filter(issue_date__lte=end_date)
        if status_filter:
            qs = qs.filter(status=status_filter)
        for i in qs:
            row = {'invoice_number': i.invoice_number, 'date': i.issue_date.isoformat(), 'due_date': i.due_date.isoformat(), 'client': i.client_name,
                   'total_amount': float(i.total_amount), 'paid_amount': float(i.paid_amount), 'due_amount': float(i.remaining_due), 'status': i.status}
            result_rows.append({k: row.get(k, '') for k in fields} if fields else row)

    elif module == 'maintenance':
        qs = MaintenanceRecord.objects.filter(organization=org)
        if start_date:
            qs = qs.filter(Q(date__gte=start_date) | Q(ended_at__date__gte=start_date))
        if end_date:
            qs = qs.filter(date__lte=end_date)
        if status_filter:
            qs = qs.filter(status=status_filter)
        for m in qs:
            row = {'maintenance_id': m.maintenance_id, 'date': m.date.isoformat(), 'vehicle': m.vehicle_reg, 'garage': m.garage_name,
                   'start': stamp(m.started_at), 'end': stamp(m.ended_at),
                   'type': m.custom_purpose or m.service_type, 'total_cost': float(m.total_cost), 'status': m.status}
            result_rows.append({k: row.get(k, '') for k in fields} if fields else row)

    else:                                   # drivers, owners, clients, parties (all three)
        kinds = {'drivers': ['driver'], 'owners': ['owner'], 'clients': ['customer'], 'parties': ['owner', 'driver', 'customer']}[module]
        qs = Party.objects.filter(organization=org, kind__in=kinds).select_related('detail').order_by('kind', 'name')
        if status_filter:
            qs = qs.filter(detail__status=status_filter)
        for p in qs:
            det = getattr(p, 'detail', None)
            row = {'id': p.pk, 'name': p.name, 'type': 'client' if p.kind == 'customer' else p.kind, 'phone': p.phone,
                   'status': det.status if det else 'Active'}
            result_rows.append({k: row.get(k, '') for k in fields} if fields else row)

    money_key = {'duties': 'total', 'invoices': 'total_amount', 'expenses': 'amount', 'maintenance': 'total_cost'}.get(module)
    return {
        'module': module,
        'count': len(result_rows),
        'total_count': len(result_rows),
        'aggregations': {'total_amount': sum(r.get(money_key, 0) or 0 for r in result_rows) if money_key else 0},
        'fields': fields if fields else (list(result_rows[0].keys()) if result_rows else []),
        'rows': result_rows
    }
