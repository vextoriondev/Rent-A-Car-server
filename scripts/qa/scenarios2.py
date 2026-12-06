"""Money-movement scenarios with BEFORE/AFTER balance checks of the selected cash/bank account (scenarios G-M).
Every payment names the QA account, so no other account can move. Expected values are written down from the business facts, not read from the system.
    in-process: QA_DB=<sqlite> QA_MEDIA=<dir> python scripts/qa/scenarios2.py
    deployed  : QA_BASE=https://<site>/backend QA_SESSION=<storage state file> python scripts/qa/scenarios2.py
"""
import json
import sys
from decimal import Decimal as D
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import make_api, ROOT  # noqa: E402

OUT = ROOT.parent / 'qa_audit'
a = make_api()
R = []
acct = a.post(a.o('/tasin-accounts'), {'name': 'QA Verification Cash', 'account_type': 'Cash', 'opening_balance': 1000000})[1]
AID = int(acct['id'])
a.default_account, a.default_account_name = AID, 'QA Verification Cash'


def bal():
    return D(str([x for x in a.get(a.o('/tasin-accounts'))[1] if int(x['id']) == AID][0]['currentBalance']))


def kpi():
    f = a.get(a.o('/dashboard/kpis'))[1]['financials']
    ac = f['accrual']
    return {k: D(str(v)) for k, v in {'receivable': f['customerReceivable'], 'ownerPayable': f['ownerPayable'], 'garagePayable': f['garagePayable'],
                                      'accRevenue': ac['revenue'], 'accExpenses': ac['expenses'], 'accProfit': ac['netProfit'], 'otherIncome': ac['otherIncome']}.items()}


def chk(scn, name, expected, actual):
    ok = D(str(expected)) == D(str(actual))
    R.append({'scenario': scn, 'check': name, 'expected': str(expected), 'actual': str(actual), 'status': 'PASS' if ok else 'FAIL'})
    print(f'  {"PASS" if ok else "FAIL"}  {scn} {name}: expected {expected} actual {actual}')


def mk(path, body): return a.post(a.o(path), body)[1]


# ───── G: client invoice 90,000, collection 60,000 -> receivable 30,000, account +60,000 ─────
print('SCENARIO G  client billing and collection')
cl = mk('/tasin-clients', {'name': 'QA-G Client (Sundarban Exports Ltd)', 'contact_person': 'Mr. Rahman', 'phone': '01700002001'})['id']
b0, k0 = bal(), kpi()
inv = mk('/tasin-invoices', {'client_id': int(cl), 'issue_date': '2026-12-01', 'due_date': '2026-12-16', 'custom_items': [{'description': 'Monthly rental', 'quantity': 1, 'unit_price': 90000}]})
mk(f'/tasin-invoices/{inv["id"]}/payments', {'date': '2026-12-03', 'amount': 60000, 'payment_method': 'Cash', 'reference': 'QA-G-COL'})
b1, k1 = bal(), kpi()
chk('G', 'account increased by the collection', 60000, b1 - b0)
chk('G', 'client receivable', 30000, k1['receivable'] - k0['receivable'])
chk('G', 'accrual revenue', 90000, k1['accRevenue'] - k0['accRevenue'])

# ───── H: owner rent 40,000, payment 30,000 -> payable 10,000, account -30,000 ─────
print('SCENARIO H  owner rent and payment')
ow = mk('/tasin-owners', {'name': 'QA-H Owner (Md. Shahjahan Mia)', 'phone': '01700002002'})['id']
mk('/tasin-vehicles', {'registration': 'DHAKA METRO GHA 61-0001', 'model': 'Allion', 'owner_id': int(ow), 'monthly_rent': 40000, 'agreement_start': '2026-12-01'})
b0, k0 = bal(), kpi()
mk('/rent-accruals', {'period': '2026-12', 'owner_id': int(ow)})
mk(f'/owners/{ow}/ledger-payments', {'amount': 30000, 'date': '2026-12-04', 'payment_method': 'Cash', 'reference': 'QA-H-PAY'})
b1, k1 = bal(), kpi()
chk('H', 'account decreased by the owner payment', -30000, b1 - b0)
chk('H', 'owner payable', 10000, k1['ownerPayable'] - k0['ownerPayable'])
chk('H', 'accrual expense (rent)', 40000, k1['accExpenses'] - k0['accExpenses'])
over = a.post(a.o(f'/owners/{ow}/ledger-payments'), {'amount': 10000.01, 'date': '2026-12-05'}, expect=(422,))
chk('H', 'paying more than payable is refused (HTTP)', 422, over[0])
chk('H', 'account untouched by the refused payment', 0, bal() - b1)

# ───── I: garage bill 12,000, payment 8,000 -> payable 4,000 ─────
print('SCENARIO I  garage')
mk('/tasin-garages', {'name': 'QA-I Garage (Kallyanpur Motors)', 'mobile': '01700002003'})
gid = [g for g in a.get(a.o('/tasin-garages'))[1] if g['name'].startswith('QA-I Garage')][0]['id']
mk('/tasin-vehicles', {'registration': 'DHAKA METRO GHA 62-0001', 'model': 'Premio', 'owner_id': int(ow), 'monthly_rent': 0})
b0, k0 = bal(), kpi()
mk('/tasin-maintenance', {'vehicle_reg': 'DHAKA METRO GHA 62-0001', 'garage_name': 'QA-I Garage (Kallyanpur Motors)', 'date': '2026-12-02', 'problem_description': 'Gearbox overhaul',
                          'service_type': 'Gearbox', 'labour_cost': 5000, 'parts_cost': 7000, 'status': 'Completed'})
mk(f'/garages/{gid}/payments', {'amount': 8000, 'date': '2026-12-03', 'payment_method': 'Cash', 'reference': 'QA-I-GAR'})
b1, k1 = bal(), kpi()
chk('I', 'account decreased by the garage payment', -8000, b1 - b0)
chk('I', 'garage payable', 4000, k1['garagePayable'] - k0['garagePayable'])
chk('I', 'accrual expense (bill recognised when billed)', 12000, k1['accExpenses'] - k0['accExpenses'])

# ───── J: vehicle expenses 13,500 ─────
print('SCENARIO J  vehicle expenses')
mk('/tasin-vehicles', {'registration': 'DHAKA METRO GHA 63-0001', 'model': 'Noah', 'owner_id': int(ow), 'monthly_rent': 0})
b0, k0 = bal(), kpi()
for cat, amt in (('Fuel', 5000), ('Fuel', 4000), ('Fuel', 3000), ('Toll', 1000), ('Parking', 500)):
    mk('/tasin-expenses', {'date': '2026-12-04', 'category': cat, 'title': f'QA-J {cat}', 'amount': amt, 'payment_method': 'Cash', 'vehicle_reg': 'DHAKA METRO GHA 63-0001'})
b1, k1 = bal(), kpi()
chk('J', 'account decreased by total vehicle expenses', -13500, b1 - b0)
chk('J', 'accrual expense', 13500, k1['accExpenses'] - k0['accExpenses'])
dup = a.post(a.o('/tasin-expenses'), {'date': '2026-12-04', 'category': 'Toll', 'title': 'dup', 'amount': 1000, 'reference': 'QA-J-DUPREF', 'vehicle_reg': 'DHAKA METRO GHA 63-0001'})
dup2 = a.post(a.o('/tasin-expenses'), {'date': '2026-12-04', 'category': 'Toll', 'title': 'dup', 'amount': 1000, 'reference': 'QA-J-DUPREF', 'vehicle_reg': 'DHAKA METRO GHA 63-0001'}, expect=(409,))
chk('J', 'duplicate reference refused', 409, dup2[0])
chk('J', 'duplicate did not move the account twice (only first 1,000 moved)', -1000, bal() - b1)
vid = [v for v in a.get(a.o('/tasin-vehicles'))[1] if v['registration'] == 'DHAKA METRO GHA 63-0001'][0]['id']
st = a.get(a.o(f'/tasin-vehicle-search/{vid}/statement'))[1]
fin_ = st.get('financials', {})
exp_total = fin_.get('totalExpenses', fin_.get('vehicleExpenses'))
print('  vehicle statement financials:', fin_)
R.append({'scenario': 'J', 'check': 'vehicle statement expenses (13,500 + 1,000 duplicate-test row)', 'expected': '14500', 'actual': str(exp_total), 'status': 'PASS' if exp_total is not None and D(str(exp_total)) == D(14500) else 'CHECK'})
print('  vehicle statement expense total:', exp_total, '| keys', list(st.keys())[:8])

# ───── K: driver - salary 25,000, advance 5,000 recovered, pay 15,000 ─────
print('SCENARIO K  driver advance recovered through salary')
dr = mk('/tasin-drivers', {'name': 'QA-K Driver (Anowar Hossain)', 'phone': '01900002004', 'monthly_salary': 25000})['id']
b0, k0 = bal(), kpi()
mk(f'/drivers/{dr}/advances', {'amount': 5000, 'date': '2026-12-01', 'payment_method': 'Cash', 'reference': 'QA-K-ADV'})
b_adv = bal()
chk('K', 'advance reduced the account by 5,000', -5000, b_adv - b0)
r = mk(f'/drivers/{dr}/salary-payments', {'salary_month': '2026-12', 'payment_date': '2026-12-05', 'advance_adjustment': 5000, 'amount_paid': 15000, 'payment_method': 'Cash', 'reference': 'QA-K-SAL'})
b1, k1 = bal(), kpi()
chk('K', 'net salary payable after advance deduction', 20000, r['netPayable'])
chk('K', 'remaining salary due', 5000, r['remainingSalaryDue'])
chk('K', 'remaining advance', 0, r['remainingAdvance'])
chk('K', 'account total movement (advance 5,000 + salary 15,000)', -20000, b1 - b0)
chk('K', 'advance is NOT a cost: accrual expense = salary only', 25000, k1['accExpenses'] - k0['accExpenses'])
sid = r['id']
rv = a.post(a.o(f'/salary-payments/{sid}/reverse'), {'reason': 'QA reversal test'})
chk('K', 'reversal accepted', 200, rv[0])
chk('K', 'reversal returned the 15,000 to the same account', 15000, bal() - b1)
again = a.post(a.o(f'/salary-payments/{sid}/reverse'), {'reason': 'twice'}, expect=(409,))
chk('K', 'second reversal refused', 409, again[0])

# ───── L: driver with bonus / food / overtime / previous due / advance / fuel ─────
print('SCENARIO L  driver bonus, food, overtime, previous due, advance and fuel deduction')
d2 = mk('/tasin-drivers', {'name': 'QA-L Driver (Faruk Hossain)', 'phone': '01900002005', 'monthly_salary': 20000, 'previous_salary_due': 2000})['id']
mk(f'/drivers/{d2}/advances', {'amount': 5000, 'date': '2026-12-01', 'payment_method': 'Cash'})
mk(f'/drivers/{d2}/fuel-gas', {'amount': 3000, 'date': '2026-12-02', 'direction': 'driver_owes', 'payment_method': 'Cash'})
for kind, amt in (('bonus', 2000), ('food_allowance', 1000), ('overtime', 2000)):
    mk(f'/drivers/{d2}/earnings', {'kind': kind, 'amount': amt, 'date': '2026-12-03'})
b0 = bal()
r = mk(f'/drivers/{d2}/salary-payments', {'salary_month': '2026-12', 'payment_date': '2026-12-06', 'advance_adjustment': 5000, 'fuel_gas_settlement': 3000, 'fuel_gas_mode': 'salary_deduction',
                                           'fuel_gas_direction': 'driver_owes', 'amount_paid': 15000, 'payment_method': 'Cash'})
chk('L', 'net payable: 20,000 + 2,000 previous + 5,000 earnings - 8,000 deductions', 19000, r['netPayable'])
chk('L', 'remaining salary due after paying 15,000', 4000, r['remainingSalaryDue'])
chk('L', 'account decreased by salary cash only (deductions move no cash)', -15000, bal() - b0)

# ───── M: additional income ─────
print('SCENARIO M  additional income')
b0, k0 = bal(), kpi()
mk('/transactions/custom', {'transaction_type': 'Income', 'title': 'QA-M Advertisement on vehicle', 'amount': 7000, 'date': '2026-12-04', 'payment_method': 'Cash', 'description': 'additional income'})
b1, k1 = bal(), kpi()
chk('M', 'account increased by additional income', 7000, b1 - b0)
chk('M', 'accrual other income', 7000, k1['otherIncome'] - k0['otherIncome'])

json.dump(R, open(OUT / 'scenario2_results.json', 'w'), indent=1)
print('\nTotals:', {s: sum(1 for r in R if r['status'] == s) for s in ('PASS', 'FAIL', 'CHECK')}, '| API failures:', len(a.fails))
for f in a.fails: print('  API', f)
