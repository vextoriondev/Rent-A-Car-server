"""Scenarios A-F with INDEPENDENT oracles. Each scenario uses its own dedicated (fictional) records; the system's numbers are read
before and after through the same API the website uses, and the DELTA is compared with what the business facts imply.

    QA_DB=<path> QA_MEDIA=<dir> python scripts/qa/scenarios.py
Results go to ../qa_audit/scenario_results.json.  A FAIL is a finding to investigate, not something to hide.
"""
import json
import sys
from datetime import date
from decimal import Decimal as D
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import make_api, ROOT  # noqa: E402

OUT = ROOT.parent / 'qa_audit'
a = make_api()
RESULTS = []
_qa = a.post(a.o('/tasin-accounts'), {'name': 'QA Scenario Cash', 'account_type': 'Cash', 'opening_balance': 2000000})[1]
a.default_account, a.default_account_name = int(_qa['id']), 'QA Scenario Cash'     # every scenario payment moves THIS account only


def kpi():
    f = a.get(a.o('/dashboard/kpis'))[1]['financials']
    inc, exp = D(str(f['totalRevenue'])), D(str(f['totalExpenses']))        # cash-basis totals of all Income / Expense rows (the list endpoint is capped at 50)
    ac = a.get(a.o('/dashboard/kpis'))[1]['financials']['accrual']
    return {'accRevenue': D(str(ac['revenue'])), 'accExpenses': D(str(ac['expenses'])), 'accProfit': D(str(ac['netProfit'])), 'revenue': D(str(f['totalRevenue'])), 'expenses': D(str(f['totalExpenses'])), 'receivable': D(str(f['customerReceivable'])),
            'ownerPayable': D(str(f['ownerPayable'])), 'driverPayable': D(str(f['driverPayable'])), 'garagePayable': D(str(f['garagePayable'])),
            'cashBank': D(str(f['totalBalance'])), 'cashIn': inc, 'cashOut': exp}


def check(scn, name, expected, before, after, key, note=''):
    delta = after[key] - before[key] if key in before else after[key]
    ok = D(str(expected)) == delta
    RESULTS.append({'scenario': scn, 'check': name, 'expected': str(expected), 'actual': str(delta), 'status': 'PASS' if ok else 'FAIL', 'note': note})
    print(f'  {"PASS" if ok else "FAIL"}  {scn} {name}: expected {expected} actual {delta} {note}')


def mk_owner(n, ph): return a.post(a.o('/tasin-owners'), {'name': n, 'phone': ph})[1]['id']
def mk_driver(n, ph, sal, **kw): return a.post(a.o('/tasin-drivers'), {'name': n, 'phone': ph, 'monthly_salary': sal, **kw})[1]['id']
def mk_client(n, ph, **kw): return a.post(a.o('/tasin-clients'), {'name': n, 'contact_person': n, 'phone': ph, **kw})[1]['id']
def mk_garage(n, ph): return a.post(a.o('/tasin-garages'), {'name': n, 'mobile': ph})[1]['id']
def mk_vehicle(reg, owner, rent, driver=None, start='2026-12-01'):
    return a.post(a.o('/tasin-vehicles'), {'registration': reg, 'model': 'Corolla', 'owner_id': int(owner), 'driver_id': int(driver) if driver else None,
                                           'monthly_rent': rent, 'agreement_start': start})[1]['id']


# ───────────── SCENARIO A: complete vehicle rental business ─────────────
print('SCENARIO A')
b = kpi()
o = mk_owner('SC-A Owner (Md. Nurul Islam)', '01700001001'); dr = mk_driver('SC-A Driver (Abdur Rahim)', '01900001001', 20000)
cl = mk_client('SC-A Client (Eastern Cargo Ltd)', '01700001002'); gr = mk_garage('SC-A Garage (Mohammadpur Motors)', '01700001003')
vh = mk_vehicle('DHAKA METRO GHA 51-0001', o, 40000, dr)
a.post(a.o('/rent-accruals'), {'period': '2026-12', 'owner_id': int(o)})                                      # owner rent 40,000 recognised
inv = a.post(a.o('/tasin-invoices'), {'client_id': int(cl), 'issue_date': '2026-12-03', 'due_date': '2026-12-20',
                                      'custom_items': [{'description': 'Monthly vehicle rental', 'quantity': 1, 'unit_price': 95000}]})[1]
a.post(a.o(f'/tasin-invoices/{inv["id"]}/payments'), {'date': '2026-12-04', 'amount': 70000, 'payment_method': 'Cash', 'reference': 'SC-A-COL'})
a.post(a.o(f'/owners/{o}/ledger-payments'), {'amount': 30000, 'date': '2026-12-05', 'payment_method': 'Cash', 'reference': 'SC-A-OWN'})
a.post(a.o(f'/drivers/{dr}/salary-payments'), {'salary_month': '2026-12', 'payment_date': '2026-12-05', 'amount_paid': 15000, 'reference': 'SC-A-SAL'})
for title, cat, amt in [('Petrol', 'Fuel', 5000), ('Gas', 'Fuel', 3000), ('Parking and toll', 'Parking', 1000)]:
    a.post(a.o('/tasin-expenses'), {'date': '2026-12-05', 'category': cat, 'title': f'SC-A {title}', 'amount': amt, 'vehicle_reg': 'DHAKA METRO GHA 51-0001'})
a.post(a.o('/tasin-maintenance'), {'vehicle_reg': 'DHAKA METRO GHA 51-0001', 'garage_name': 'SC-A Garage (Mohammadpur Motors)', 'date': '2026-12-05',
                                   'problem_description': 'SC-A service', 'service_type': 'General Service', 'labour_cost': 1000, 'parts_cost': 3000, 'status': 'Completed'})
a.post(a.o(f'/garages/{gr}/payments'), {'amount': 2500, 'date': '2026-12-05', 'payment_method': 'Cash', 'reference': 'SC-A-GAR'})
af = kpi()
check('A', 'revenue, accrual basis (invoiced)', 95000, b, af, 'accRevenue', 'dashboard financials.accrual')
check('A', 'net profit, accrual basis', 22000, b, af, 'accProfit')
check('A', 'recognised expenses, accrual basis', 73000, b, af, 'accExpenses', 'spec: 40,000+20,000+5,000+3,000+4,000+1,000')
check('A', 'client receivable', 25000, b, af, 'receivable')
check('A', 'owner payable', 10000, b, af, 'ownerPayable')
check('A', 'driver payable', 5000, b, af, 'driverPayable')
check('A', 'garage payable', 1500, b, af, 'garagePayable')
check('A', 'cash received', 70000, b, af, 'cashIn')
check('A', 'cash paid', 56500, b, af, 'cashOut')
check('A', 'net cash movement', 13500, b, af, 'cashBank')

# ───────────── SCENARIO B: driver salary, advance, fuel/gas ─────────────
print('SCENARIO B')
dB = mk_driver('SC-B Driver (Mahbub Alam)', '01900001002', 20000, previous_salary_due=2000)
a.post(a.o(f'/drivers/{dB}/advances'), {'amount': 5000, 'date': '2026-12-01', 'reference': 'SC-B-ADV'})
a.post(a.o(f'/drivers/{dB}/fuel-gas'), {'amount': 3000, 'date': '2026-12-02', 'direction': 'driver_owes', 'reference': 'SC-B-FG'})
fin = a.get(a.o(f'/drivers/{dB}/finance'))[1]
print('  driver finance keys:', {k: fin[k] for k in list(fin)[:14]})
st, r = a.post(a.o(f'/drivers/{dB}/salary-payments'), {'salary_month': '2026-12', 'payment_date': '2026-12-05', 'advance_adjustment': 5000, 'fuel_gas_settlement': 3000,
                                                      'fuel_gas_mode': 'salary_deduction', 'fuel_gas_direction': 'driver_owes', 'amount_paid': 11000, 'reference': 'SC-B-SAL'})
print('  salary payment', st, str(r)[:300])
fin2 = a.get(a.o(f'/drivers/{dB}/finance'))[1]
RESULTS.append({'scenario': 'B', 'check': 'salary 22,000 payable, deductions 8,000, net 14,000, paid 11,000 -> remaining 3,000 (bonus/food/overtime not supported)',
                'expected': 'remaining 3000', 'actual': str(fin2.get('salaryDue', fin2.get('summary', ''))), 'status': 'INFO', 'note': str(fin2)[:400]})
print('  after:', str(fin2)[:500])

# ───────────── SCENARIO C: owner with three vehicles ─────────────
print('SCENARIO C')
oC = mk_owner('SC-C Owner (Alhaj Siddiqur Rahman)', '01700001004')
a.post(a.o(f'/parties/{oC}/opening-balance'), {'balance_type': 'payable', 'amount': 15000, 'date': '2026-11-30', 'description': 'SC-C previous payable'})
vs = [mk_vehicle(f'DHAKA METRO GHA 52-000{i}', oC, r) for i, r in enumerate((40000, 35000, 45000), 1)]
b = kpi()
a.post(a.o('/rent-accruals'), {'period': '2026-12', 'owner_id': int(oC)})
a.post(a.o(f'/owners/{oC}/ledger-payments'), {'amount': 50000, 'date': '2026-12-02', 'reference': 'SC-C-P1'})
a.post(a.o(f'/owners/{oC}/ledger-payments'), {'amount': 30000, 'date': '2026-12-04', 'reference': 'SC-C-P2'})
af = kpi()
check('C', 'owner payable after rent 120,000 + previous 15,000 - payments 80,000 (delta excl. opening)', 40000, b, af, 'ownerPayable', 'opening 15,000 was posted before the snapshot; total payable = 55,000')
oc_fin = a.get(a.o(f'/owners/{oC}/finance'))[1]
RESULTS.append({'scenario': 'C', 'check': 'owner remaining payable total', 'expected': '55000', 'actual': str(oc_fin.get('payable', oc_fin.get('summary', oc_fin)))[:200], 'status': 'INFO', 'note': ''})
print('  owner finance', str(oc_fin)[:300])
dup = a.post(a.o('/rent-accruals'), {'period': '2026-12', 'owner_id': int(oC)})[1]
print('  duplicate accrual re-run created:', len(dup.get('created', [])), 'skipped:', len(dup.get('skipped', [])))
RESULTS.append({'scenario': 'C', 'check': 'duplicate rent accrual prevented', 'expected': '0 created', 'actual': f'{len(dup.get("created", []))} created', 'status': 'PASS' if not dup.get('created') else 'FAIL', 'note': ''})

# ───────────── SCENARIO D: client billing and collection ─────────────
print('SCENARIO D')
cD = mk_client('SC-D Client (Bay Trading Corporation)', '01700001005', opening_balance=20000, opening_balance_type='receivable', opening_balance_date='2026-11-30')
b = kpi()
inv = a.post(a.o('/tasin-invoices'), {'client_id': int(cD), 'issue_date': '2026-12-01', 'due_date': '2026-12-16', 'discount': 2000,
                                      'custom_items': [{'description': 'Monthly rental', 'quantity': 1, 'unit_price': 80000}, {'description': 'Overtime', 'quantity': 1, 'unit_price': 5000},
                                                       {'description': 'Fuel charge', 'quantity': 1, 'unit_price': 4000}, {'description': 'Additional charge', 'quantity': 1, 'unit_price': 3000}]})[1]
print('  invoice', inv)
a.post(a.o(f'/tasin-invoices/{inv["id"]}/payments'), {'date': '2026-12-03', 'amount': 50000, 'payment_method': 'Cash', 'reference': 'SC-D-C1'})
a.post(a.o(f'/tasin-invoices/{inv["id"]}/payments'), {'date': '2026-12-05', 'amount': 30000, 'payment_method': 'Bank Transfer', 'reference': 'SC-D-C2'})
af = kpi()
check('D', 'revenue, accrual (current invoice only; previous due is not revenue)', 90000, b, af, 'accRevenue')
check('D', 'receivable delta (+90,000 invoice - 80,000 collected)', 10000, b, af, 'receivable', 'opening 20,000 was posted before the snapshot; client total receivable should be 30,000')
cf = a.get(a.o(f'/clients/{cD}/finance'))[1]
RESULTS.append({'scenario': 'D', 'check': 'client total receivable 20,000 + 90,000 - 80,000', 'expected': '30000', 'actual': str(cf)[:300], 'status': 'INFO', 'note': ''})
over = a.post(a.o(f'/tasin-invoices/{inv["id"]}/payments'), {'date': '2026-12-06', 'amount': 999999, 'payment_method': 'Cash'}, expect=(400, 409, 422))
RESULTS.append({'scenario': 'D', 'check': 'overpayment rejected', 'expected': '4xx', 'actual': str(over[0]), 'status': 'PASS' if over[0] in (400, 409, 422) else 'FAIL', 'note': str(over[1])[:120]})

# ───────────── SCENARIO E: garage payable ─────────────
print('SCENARIO E')
gE = mk_garage('SC-E Garage (Shyamoli Auto Works)', '01700001006'); oE = mk_owner('SC-E Owner (Anwar Hossain)', '01700001007')
vE = mk_vehicle('DHAKA METRO GHA 53-0001', oE, 30000)
gar = a.get(a.o('/tasin-garages'))[1]
print('  garage fields:', [k for k in gar[0].keys()] if gar else '')
b = kpi()
a.post(a.o('/tasin-maintenance'), {'vehicle_reg': 'DHAKA METRO GHA 53-0001', 'garage_name': 'SC-E Garage (Shyamoli Auto Works)', 'date': '2026-12-02',
                                   'problem_description': 'SC-E engine work', 'service_type': 'Engine', 'labour_cost': 8000, 'parts_cost': 12000, 'status': 'Completed'})
a.post(a.o(f'/garages/{gE}/payments'), {'amount': 10000, 'date': '2026-12-04', 'payment_method': 'Cash', 'reference': 'SC-E-P1'})
af = kpi()
check('E', 'garage payable (+20,000 bill - 10,000 paid)', 10000, b, af, 'garagePayable')
check('E', 'expense recognised when billed (accrual)', 20000, b, af, 'accExpenses')
check('E', 'cash paid', 10000, b, af, 'cashOut')

# ───────────── SCENARIO F: cash and bank transfers ─────────────
print('SCENARIO F')
cashF = a.post(a.o('/tasin-accounts'), {'name': 'SC-F Cash Box', 'account_type': 'Cash', 'opening_balance': 100000})[1]['id']
bankF = a.post(a.o('/tasin-accounts'), {'name': 'SC-F Bank A/C', 'account_type': 'Bank', 'opening_balance': 200000, 'bank_name': 'City Bank'})[1]['id']
b = kpi()
clF = mk_client('SC-F Client (Rupali Packaging)', '01700001008')
invF = a.post(a.o('/tasin-invoices'), {'client_id': int(clF), 'issue_date': '2026-12-02', 'due_date': '2026-12-20', 'custom_items': [{'description': 'Rental', 'quantity': 1, 'unit_price': 50000}]})[1]
a.post(a.o(f'/tasin-invoices/{invF["id"]}/payments'), {'date': '2026-12-03', 'amount': 50000, 'payment_method': 'Cash', 'account_id': int(cashF), 'reference': 'SC-F-COL'})
a.post(a.o('/tasin-expenses'), {'date': '2026-12-04', 'category': 'Other', 'title': 'SC-F cash expense', 'amount': 20000, 'payment_method': 'Cash', 'account_name': 'SC-F Cash Box'})
a.post(a.o('/tasin-accounts/transfer'), {'from_account_id': int(cashF), 'to_account_id': int(bankF), 'amount': 30000, 'reference': 'SC-F-TRF', 'date': '2026-12-05'})
accs = {x['name']: x['currentBalance'] for x in a.get(a.o('/tasin-accounts'))[1]}
af = kpi()
for nm, exp in (('SC-F Cash Box', 100000), ('SC-F Bank A/C', 230000)):
    ok = D(str(accs.get(nm))) == D(exp)
    RESULTS.append({'scenario': 'F', 'check': f'{nm} closing balance', 'expected': str(exp), 'actual': str(accs.get(nm)), 'status': 'PASS' if ok else 'FAIL', 'note': ''})
    print(f'  {"PASS" if ok else "FAIL"}  F {nm}: expected {exp} actual {accs.get(nm)}')
check('F', 'transfer creates no artificial income/expense (cash in = 50,000 only)', 50000, b, af, 'cashIn')
check('F', 'transfer creates no artificial expense (cash out = 20,000 only)', 20000, b, af, 'cashOut')

json.dump(RESULTS, open(OUT / 'scenario_results.json', 'w'), indent=1)
print('\nTotals:', {s: sum(1 for r in RESULTS if r['status'] == s) for s in ('PASS', 'FAIL', 'INFO')}, '| API failures:', len(a.fails))
for f in a.fails: print('  API', f)
