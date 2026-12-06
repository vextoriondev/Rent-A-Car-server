"""Seed the QA / demo workspace through the REAL API layer (auth, permissions, validation, ledger, audit all run).

    QA_DB=<path> QA_MEDIA=<dir> python scripts/qa/seed.py     (default target: demo_workspace.sqlite3, an isolated database)

Everything is fictional. Every amount that is posted is also tallied in EXPECT so reconcile.py can compare the system's numbers
with independently computed ones. SMS is impossible here: the demo database has no Alpha key, and NOTICE_DELIVERY=off.
"""
import json
import os
import sys
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import make_api, ROOT  # noqa: E402

OUT = ROOT.parent / 'qa_audit'
OUT.mkdir(exist_ok=True)
a = make_api()
REG = {k: [] for k in ['owners', 'vehicles', 'drivers', 'clients', 'garages', 'accounts', 'duties', 'invoices', 'rent_accruals',
                       'owner_payments', 'salary_payments', 'advances', 'fuel_gas', 'collections', 'expenses', 'maintenance',
                       'garage_payments', 'agreements', 'documents', 'transfers', 'alerts', 'reminders', 'users', 'followups',
                       'transactions', 'attendance', 'replacements']}
EXPECT = {}          # independent oracle: label -> Decimal
LOG = []


def note(label, resp, key=None):
    st, data = resp
    LOG.append((label, st))
    if not (200 <= st < 300):
        print(f'  !! {label}: {st} {str(data)[:200]}')
    return data


def d(s): return date.fromisoformat(s)


# ───────────────────────── masters ─────────────────────────
OWNERS = [
    ('Md. Habibur Rahman', '01700000101', 'Dhanmondi, Dhaka', 'Sonali Bank', '1985123456701'),
    ('Alhaj Abdul Karim Sarker', '01700000102', 'Uttara Sector 7, Dhaka', 'Islami Bank', '1979123456702'),
    ('Nasrin Sultana', '01700000103', 'Mirpur DOHS, Dhaka', 'BRAC Bank', '1990123456703'),
    ('Engr. Shafiqul Islam', '01700000104', 'Agrabad, Chattogram', 'Dutch-Bangla Bank', '1982123456704'),
    ('Rezaul Karim Chowdhury', '01700000105', 'Zindabazar, Sylhet', 'City Bank', '1975123456705'),
    ('Farhana Yasmin', '01700000106', 'Banani, Dhaka', 'Eastern Bank', '1988123456706'),
    ('Mizanur Rahman Talukder', '01700000107', 'Khulna Sadar', 'Janata Bank', '1971123456707'),
    ('Tahmina Akter', '01700000108', 'Rajshahi Upashahar', 'Agrani Bank', '1992123456708'),
    ('Golam Mostafa', '01700000109', 'Gulshan-2, Dhaka', 'Prime Bank', '1969123456709'),
    ('Sheikh Anwar Hossain', '01700000110', 'Cumilla Kandirpar', 'Pubali Bank', '1980123456710'),
]
MODELS = [('Toyota', 'Corolla', 2021, 'Sedan'), ('Toyota', 'Axio', 2019, 'Sedan'), ('Toyota', 'Noah', 2018, 'Microbus'),
          ('Toyota', 'Hiace', 2020, 'Microbus'), ('Toyota', 'Allion', 2017, 'Sedan'), ('Toyota', 'Premio', 2018, 'Sedan'),
          ('Toyota', 'Prado', 2016, 'SUV'), ('Toyota', 'Land Cruiser', 2015, 'SUV'), ('Toyota', 'Fortuner', 2020, 'SUV'),
          ('Toyota', 'Camry', 2019, 'Sedan'), ('Toyota', 'Harrier', 2018, 'SUV'), ('Toyota', 'Coaster', 2017, 'Microbus'),
          ('Toyota', 'Yaris', 2022, 'Sedan'), ('Toyota', 'Hilux', 2021, 'Pickup'), ('Toyota', 'Voxy', 2019, 'Microbus')]
# owner index per vehicle: owner 0 owns three vehicles (Scenario C), owner 1 owns two, owner 2 owns two, the rest one or none
VEH_OWNER = [0, 0, 0, 1, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9, 3]
RENTS = [40000, 35000, 45000, 60000, 52000, 48000, 70000, 85000, 90000, 38000, 55000, 65000, 42000, 58000, 47000]
AGR_START = ['2026-10-01'] * 15
AGR_START[5] = '2026-10-16'        # partial first month
AGR_START[11] = '2026-11-01'
AGR_START[12] = '2026-11-10'
VEH_STATUS = ['On Duty', 'On Duty', 'Available', 'On Duty', 'Available', 'On Duty', 'In Garage', 'On Duty', 'Available', 'On Duty',
              'On Duty', 'Inactive', 'Available', 'On Duty', 'In Garage']
DISTRICTS = ['DHAKA METRO', 'DHAKA METRO', 'DHAKA METRO', 'CHATTOGRAM METRO', 'SYLHET METRO', 'DHAKA METRO', 'DHAKA METRO', 'DHAKA METRO',
             'KHULNA METRO', 'DHAKA METRO', 'RAJSHAHI METRO', 'DHAKA METRO', 'DHAKA METRO', 'CHATTOGRAM METRO', 'DHAKA METRO']
DRIVERS = [('Karim Uddin', 20000), ('Rafiqul Islam', 18000), ('Jahangir Alam', 22000), ('Shahidul Haque', 19000), ('Abul Kalam', 21000),
           ('Mostafizur Rahman', 17000), ('Delwar Hossain', 23000), ('Nurul Amin', 18500), ('Salim Mia', 20500), ('Babul Mia', 16500),
           ('Khairul Bashar', 19500), ('Anisur Rahman', 24000), ('Liton Das', 17500), ('Faruk Ahmed', 21500), ('Sohel Rana', 18200)]
CLIENTS = [('Padma Logistics Ltd', 'Mr. Alam', 'Company'), ('Meghna Garments Ltd', 'Ms. Rupa Das', 'Company'),
           ('Jamuna Electronics', 'Mr. Kamal Hossain', 'Company'), ('Surma Tea Estate', 'Mr. Deb', 'Company'),
           ('Bangla Travels', 'Mr. Selim', 'Company'), ('Dr. Anwara Begum', 'Dr. Anwara', 'Individual'),
           ('Ministry Pool Office', 'Mr. Hannan', 'Government'), ('Shapla Pharma Ltd', 'Ms. Nusrat', 'Company'),
           ('Mr. Tanvir Ahmed', 'Tanvir Ahmed', 'Individual'), ('Karnaphuli Shipping Co.', 'Capt. Raihan', 'Company')]
GARAGES = [('Mirpur Auto Care', 'General'), ('Tejgaon Motors Workshop', 'Engine'), ('Banani AC & Electric', 'AC Specialist'),
           ('Uttara Body Works', 'Body Works'), ('Agrabad Service Point', 'General'), ('Jatrabari Tyre House', 'General'),
           ('Gulshan Electrical Garage', 'Electrical'), ('Moghbazar Engine Clinic', 'Engine'), ('Sylhet Auto Center', 'General'),
           ('Khulna Motor Works', 'General')]


_EXIST = {}
def mk(label, ep, keyfield, body):
    """create, or reuse the record that an interrupted earlier run already created (names/registrations are unique keys)"""
    if ep not in _EXIST:
        st, lst = a.get(a.o('/' + ep))
        _EXIST[ep] = {str(x.get(keyfield)): x for x in (lst if isinstance(lst, list) else [])}
    hit = _EXIST[ep].get(str(body[{'name': 'name', 'registration': 'registration'}[keyfield]]))
    if hit:
        print(f'  = reuse {label}')
        return hit
    return note(label, a.post(a.o('/' + ep), body))

OWNERS = [(n + ' (QA)',) + tuple(rest) for n, *rest in OWNERS]
DRIVERS = [(n + ' (QA)', sal) for n, sal in DRIVERS]
CLIENTS = [(n + ' (QA)', cp, typ) for n, cp, typ in CLIENTS]
GARAGES = [(n + ' (QA)', typ) for n, typ in GARAGES]
print('· owners / vehicles / drivers / clients / garages / accounts')
for i, (n, ph, addr, bank, nid) in enumerate(OWNERS):
    r = mk(f'owner {i}', 'tasin-owners', 'name', {
        'name': n, 'phone': ph, 'alt_mobile': f'0180000{i:04d}', 'email': f'owner{i+1}@example.invalid', 'nid': nid,
        'present_address': addr, 'permanent_address': addr, 'bank_name': bank, 'account_name': n, 'account_number': f'10200{i:07d}',
        'branch_name': 'Main Branch', 'account_type': 'Savings', 'joining_date': '2026-09-15'})
    REG['owners'].append({'name': n, **{k: r.get(k) for k in ('id', 'ownerId')}})
DRIVER_IDS = []
for i, (n, sal) in enumerate(DRIVERS):
    r = mk(f'driver {i}', 'tasin-drivers', 'name', {
        'name': n, 'phone': f'0190000{i:04d}', 'alt_mobile': f'0160000{i:04d}', 'nid': f'19900123{i:05d}',
        'present_address': f'Mohakhali, Dhaka (QA {i+1})', 'dob': f'{1980 + i % 12}-0{1 + i % 9}-1{i % 9}', 'joining_date': '2026-09-20',
        'license_no': f'DL-QA-{1000+i}', 'license_type': 'Professional', 'license_expiry': ['2026-12-20', '2027-01-04', '2027-06-30', '2026-12-12'][i % 4] if i < 4 else '2028-03-31',
        'emergency_contact': f'0171000{i:04d}', 'monthly_salary': sal, 'daily_allowance': 300})
    DRIVER_IDS.append(r.get('id'))
    REG['drivers'].append({'name': n, 'salary': sal, **{k: r.get(k) for k in ('id', 'driverId')}})
VEH_IDS = []
for i, (brand, model, yr, cat) in enumerate(MODELS):
    reg = f'{DISTRICTS[i]} GA {11 + i}-{2200 + i * 37}'
    r = mk(f'vehicle {i}', 'tasin-vehicles', 'registration', {
        'registration': reg, 'brand': brand, 'model': model, 'year': yr, 'category': cat, 'color': ['White', 'Silver', 'Black', 'Pearl'][i % 4],
        'chassis_no': f'CH{yr}QA{i:05d}', 'engine_no': f'EN{i:05d}QA', 'registration_date': f'{yr}-0{1 + i % 9}-15',
        'agreement_start': AGR_START[i], 'agreement_end': '2027-09-30' if i % 3 == 0 else None,
        'owner_id': int(REG['owners'][VEH_OWNER[i]]['id']), 'driver_id': int(DRIVER_IDS[i]) if i < 12 else None,
        'monthly_rent': RENTS[i], 'status': VEH_STATUS[i]})
    VEH_IDS.append(r.get('id'))
    REG['vehicles'].append({'registration': reg, 'rent': RENTS[i], 'owner': VEH_OWNER[i], **{k: r.get(k) for k in ('id', 'vehicleId')}})
CLIENT_IDS = []
for i, (n, cp, typ) in enumerate(CLIENTS):
    r = mk(f'client {i}', 'tasin-clients', 'name', {
        'name': n, 'contact_person': cp, 'phone': f'0170100{i:04d}', 'email': f'client{i+1}@example.invalid',
        'address': f'Plot {i+3}, Road {i+1}, Gulshan, Dhaka', 'billing_address': f'Accounts Dept, Motijheel C/A, Dhaka', 'trade_license': f'TL-QA-{500+i}',
        'client_type': typ, 'joining_date': '2026-09-25'})
    CLIENT_IDS.append(r.get('id'))
    REG['clients'].append({'name': n, **{k: r.get(k) for k in ('id', 'clientId')}})
GARAGE_IDS = []
for i, (n, typ) in enumerate(GARAGES):
    r = mk(f'garage {i}', 'tasin-garages', 'name', {'name': n, 'contact_person': f'Ustad {i+1}', 'mobile': f'0171200{i:04d}',
                                                           'email': f'garage{i+1}@example.invalid', 'address': f'Workshop Lane {i+1}, Dhaka', 'garage_type': typ})
    GARAGE_IDS.append(r.get('id'))
    REG['garages'].append({'name': n, **{k: r.get(k) for k in ('id', 'garageId')}})
ACC = {}
for n, t, ob, extra in [('QA Main Cash Account', 'Cash', 1500000, {}), ('QA Sonali Bank Current A/C', 'Bank', 1500000, {'bank_name': 'Sonali Bank', 'account_number': '0111002200', 'branch_name': 'Motijheel'}),
                        ('QA Dutch-Bangla Bank A/C', 'Bank', 800000, {'bank_name': 'Dutch-Bangla Bank', 'account_number': '1051234567', 'branch_name': 'Gulshan'}),
                        ('QA bKash Merchant', 'Mobile Banking', 100000, {}), ('QA Petty Cash (Garage Desk)', 'Cash', 100000, {})]:
    r = mk(f'account {n}', 'tasin-accounts', 'name', {'name': n, 'account_type': t, 'opening_balance': ob, **extra})
    ACC[n] = r.get('id')
    REG['accounts'].append({'name': n, 'type': t, 'opening': ob, 'id': r.get('id')})
def acct_for(method):
    return int(ACC['QA Main Cash Account'] if method == 'Cash' else ACC['QA Sonali Bank Current A/C'] if method == 'Bank Transfer' else ACC['QA bKash Merchant'])
print(f'  owners={len(REG["owners"])} vehicles={len(VEH_IDS)} drivers={len(DRIVER_IDS)} clients={len(CLIENT_IDS)} garages={len(GARAGE_IDS)}')


# ───────────────────────── stage 2: three months of operations ─────────────────────────
import random
rnd = random.Random(20261206)
V = lambda i: REG['vehicles'][i]
today = d('2026-12-06')

print('· rent accruals (Oct, Nov, Dec)')
for per in ('2026-10', '2026-11', '2026-12'):
    r = note(f'accrue {per}', a.post(a.o('/rent-accruals'), {'period': per}))
    for c in r.get('created', []):
        REG['rent_accruals'].append({'period': per, 'vehicle': c['registration'], 'amount': c['amount'], 'basis': c['basis'], 'days': c['daysCharged'], 'id': c['accrualId']})

print('· duties')
DUTY_VEH = [0, 1, 2, 3, 4, 5, 7, 8, 9, 10]
PLACES = [('Banani', 'Chattogram'), ('Gulshan-1', 'Cox\'s Bazar'), ('Motijheel', 'Sylhet'), ('Uttara', 'Mymensingh'), ('Dhanmondi', 'Rajshahi'),
          ('Mirpur-10', 'Cumilla'), ('Airport', 'Gazipur EPZ'), ('Tejgaon', 'Narayanganj')]
duty_status = ['Completed'] * 22 + ['Cancelled'] * 3 + ['Running'] * 2 + ['Scheduled'] * 3
for i in range(30):
    vi = DUTY_VEH[i % len(DUTY_VEH)]
    ci = i % 10
    when = d('2026-10-03') + timedelta(days=int(i * 2.3)) if duty_status[i] in ('Completed', 'Cancelled') else (today if duty_status[i] == 'Running' else today + timedelta(days=2 + i % 3))
    if when > today and duty_status[i] == 'Completed': when = today - timedelta(days=1)
    pick, dest = PLACES[i % len(PLACES)]
    rent = 3000 + (i % 7) * 1100
    r = note(f'duty {i}', a.post(a.o('/tasin-duties'), {
        'date': when, 'client_id': CLIENT_IDS[ci], 'client_name': CLIENTS[ci][0], 'vehicle_id': VEH_IDS[vi], 'vehicle_reg': V(vi)['registration'],
        'driver_id': DRIVER_IDS[vi], 'driver_name': DRIVERS[vi][0], 'pickup_location': pick, 'destination': dest, 'start_time': f'{7 + i % 5:02d}:30',
        'end_time': f'{17 + i % 4:02d}:00' if duty_status[i] == 'Completed' else '', 'duty_type': ['Daily', 'Trip', 'Outstation', 'Monthly'][i % 4],
        'customer_contact': f'0170100{ci:04d}', 'description': f'QA duty {i+1}: staff transport', 'agreed_rent': rent, 'fuel_cost': 500 if i % 3 == 0 else 0,
        'overtime_charge': 400 if i % 5 == 0 else 0, 'driver_allowance': 300, 'additional_charge': 200 if i % 4 == 0 else 0, 'discount': 100 if i % 6 == 0 else 0}))
    REG['duties'].append({'seq': i, 'id': r.get('id'), 'dutyId': r.get('dutyId'), 'client': ci, 'vehicle': vi, 'date': str(when), 'total': r.get('totalAmount'), 'target': duty_status[i]})
    if duty_status[i] != 'Scheduled':
        for stt in (['Running', duty_status[i]] if duty_status[i] == 'Completed' else [duty_status[i]]):
            note(f'duty {i} -> {stt}', a.post(a.o(f'/tasin-duties/{r.get("id")}/status'), {'status': stt}))

print('· invoices & collections')
completed = [x for x in REG['duties'] if x['target'] == 'Completed']
inv_plan = []
for k in range(25):
    ci = k % 10
    mine = [x for x in completed if x['client'] == ci and not x.get('used')]
    duty_ids = []
    if mine and k < 20:
        x = mine[0]; x['used'] = True; duty_ids = [int(x['id'])]
    issue = d('2026-10-05') + timedelta(days=k * 3)
    items = [] if duty_ids else [{'description': f'Monthly vehicle rental charge ({issue:%B %Y})', 'quantity': 1, 'unit_price': 20000 + (k % 5) * 6000}]
    if k % 4 == 0: items.append({'description': 'Overtime charge', 'quantity': 1, 'unit_price': 1500})
    r = note(f'invoice {k}', a.post(a.o('/tasin-invoices'), {'client_id': int(CLIENT_IDS[ci]), 'issue_date': issue, 'due_date': issue + timedelta(days=15),
                                                              'discount': 500 if k % 6 == 0 else 0, 'duty_ids': duty_ids, 'custom_items': items, 'notes': f'QA invoice {k+1}'}))
    REG['invoices'].append({'seq': k, 'id': r.get('id'), 'number': r.get('invoiceNumber'), 'client': ci, 'total': r.get('totalAmount'), 'issue': str(issue)})
pay_plan = {}
for k, inv in enumerate(REG['invoices']):
    tot = D(str(inv['total'] or 0))
    if k % 5 == 4: continue                                      # left unpaid -> overdue / outstanding
    parts = [tot] if k % 3 == 0 else [(tot / 2).quantize(D('1')), None]
    for pi, amt in enumerate(parts):
        if amt is None: amt = tot - parts[0]
        if k % 7 == 6 and pi == 1: continue                      # partial only
        when = d(inv['issue']) + timedelta(days=4 + pi * 6)
        if when > today: when = today
        meth = ['Cash', 'Bank Transfer', 'Mobile Banking'][k % 3]
        r = note(f'collection {k}.{pi}', a.post(a.o(f'/tasin-invoices/{inv["id"]}/payments'), {'date': when, 'amount': amt, 'payment_method': meth,
                                                                                               'account_id': int(ACC['QA Main Cash Account'] if meth == 'Cash' else ACC['QA Sonali Bank Current A/C'] if meth == 'Bank Transfer' else ACC['QA bKash Merchant']),
                                                                                               'reference': f'COL-QA-{k+1}-{pi+1}', 'notes': 'QA collection'}))
        REG['collections'].append({'invoice': inv['number'], 'amount': str(amt), 'date': str(when), 'method': meth, 'response': str(r)[:120]})

print('· owner payments / driver advances, fuel-gas, salaries')
for k in range(20):
    oi = [0, 1, 2, 3, 4, 5, 6, 8, 9][k % 9]            # owner 7's only vehicle is inactive: nothing accrued, nothing to pay
    amt = [10000, 15000, 20000, 25000, 30000][k % 5]
    when = d('2026-10-20') + timedelta(days=k * 2)
    r = note(f'owner payment {k}', a.post(a.o(f'/owners/{REG["owners"][oi]["id"]}/ledger-payments'), {'amount': amt, 'date': min(when, today), 'payment_method': ['Cash', 'Bank Transfer', 'Mobile Banking'][k % 3], 'account_id': acct_for(['Cash', 'Bank Transfer', 'Mobile Banking'][k % 3]), 'reference': f'OWN-QA-{k+1}'}))
    REG['owner_payments'].append({'owner': oi, 'amount': amt, 'date': str(min(when, today)), 'resp': str(r)[:100]})
for k in range(15):
    di = k % 15
    amt = [2000, 3000, 5000][k % 3]
    r = note(f'advance {k}', a.post(a.o(f'/drivers/{DRIVER_IDS[di]}/advances'), {'amount': amt, 'date': d('2026-10-10') + timedelta(days=k * 4), 'payment_method': 'Cash', 'account_id': acct_for('Cash'), 'reference': f'ADV-QA-{k+1}', 'description': 'Cash advance'}))
    REG['advances'].append({'driver': di, 'amount': amt, 'resp': str(r)[:100]})
for k in range(20):
    di = k % 12
    direction = 'driver_owes' if k % 2 == 0 else 'company_owes'
    amt = [1500, 2500, 3000, 4000][k % 4]
    r = note(f'fuel/gas {k}', a.post(a.o(f'/drivers/{DRIVER_IDS[di]}/fuel-gas'), {'amount': amt, 'date': d('2026-10-12') + timedelta(days=k * 3), 'vehicle_id': int(VEH_IDS[di]), 'direction': direction,
                                                                                  'payment_method': 'Cash', 'account_id': acct_for('Cash'), 'reference': f'FG-QA-{k+1}', 'description': ('Petrol' if k % 2 == 0 else 'Gas (CNG)') + ' purchase'}))
    REG['fuel_gas'].append({'driver': di, 'direction': direction, 'amount': amt, 'resp': str(r)[:100]})
sal_n = 0
for month in ('2026-10', '2026-11'):
    for di in range(10):
        adj = 0
        r = note(f'salary {month} {di}', a.post(a.o(f'/drivers/{DRIVER_IDS[di]}/salary-payments'), {
            'salary_month': month, 'payment_date': f'{month}-28' if month == '2026-10' else '2026-12-01', 'payment_method': 'Cash', 'account_id': acct_for('Cash'),
            'reference': f'SAL-QA-{month}-{di+1}', 'amount_paid': None if di % 3 else DRIVERS[di][1] - 3000}))
        REG['salary_payments'].append({'driver': di, 'month': month, 'resp': str(r)[:160]})
        sal_n += 1


print('· driver bonus / food allowance / overtime, then December salary with advance recovery and fuel/gas settlement')
EARN = [('bonus', 2000), ('food_allowance', 1000), ('overtime', 1500)]
for di in range(10):
    for ei, (kind, amt) in enumerate(EARN):
        r = note(f'earning {di} {kind}', a.post(a.o(f'/drivers/{DRIVER_IDS[di]}/earnings'), {'kind': kind, 'amount': amt + di * 100, 'date': f'2026-12-0{2 + ei}', 'note': 'QA December', 'reference': f'EARN-QA-{di+1}-{ei+1}'}))
        REG.setdefault('earnings', []).append({'driver': di, 'kind': kind, 'amount': amt + di * 100, 'resp': str(r)[:100]})
for di in range(10):
    fin = a.get(a.o(f'/drivers/{DRIVER_IDS[di]}/finance'))[1]
    adv = min(D(str(fin.get('remainingAdvanceDue', '0'))), D('2000'))
    fg = min(D(str(fin.get('remainingFuelGas', '0'))), D('1500'))
    body = {'salary_month': '2026-12', 'payment_date': '2026-12-06', 'payment_method': 'Cash', 'account_id': acct_for('Cash'), 'reference': f'SAL-QA-2026-12-{di+1}',
            'advance_adjustment': adv, 'fuel_gas_settlement': fg, 'fuel_gas_mode': ('salary_deduction' if di % 2 == 0 else 'cash') if fg > 0 else 'none', 'fuel_gas_direction': 'driver_owes',
            'amount_paid': None if di % 3 else DRIVERS[di][1] - 4000}
    r = note(f'salary 2026-12 {di}', a.post(a.o(f'/drivers/{DRIVER_IDS[di]}/salary-payments'), body))
    REG['salary_payments'].append({'driver': di, 'month': '2026-12', 'advance_adj': str(adv), 'fuel_settled': str(fg), 'resp': str(r)[:200]})

print('· expenses')
CATS = ['Fuel', 'Driver Allowance', 'Parking', 'Toll', 'Vehicle Repair', 'Maintenance', 'Office Rent', 'Staff Salary', 'Utilities', 'Transport', 'Other', 'Additional Income']
for k in range(30):
    cat = CATS[k % 11]
    amt = [1200, 800, 300, 450, 2500, 1800, 25000, 18000, 4200, 900, 600][k % 11]
    vi = (k % 12) if cat in ('Fuel', 'Driver Allowance', 'Parking', 'Toll', 'Vehicle Repair') else None
    r = note(f'expense {k}', a.post(a.o('/tasin-expenses'), {'date': min(d('2026-10-06') + timedelta(days=k * 2), today), 'category': cat, 'title': f'{cat} - QA entry {k+1}', 'amount': amt,
                                                              'payment_method': 'Cash' if k % 3 else 'Bank Transfer', 'account_name': 'QA Main Cash Account' if k % 3 else 'QA Sonali Bank Current A/C',
                                                              'paid_to': f'Vendor {k+1}', 'reference': f'EXP-QA-{k+1}', 'note': 'QA expense', 'vehicle_reg': V(vi)['registration'] if vi is not None else ''}))
    REG['expenses'].append({'seq': k, 'category': cat, 'amount': amt, 'vehicle': vi, 'id': r.get('id')})

print('· maintenance & garage payments')
SVC = ['Engine', 'Gearbox', 'Suspension', 'Brake', 'Electrical', 'AC', 'Tyre', 'Battery', 'Oil Change', 'General Service', 'Other', 'Custom']
MST = ['Pending', 'In Progress', 'Completed', 'Delivered']
for k in range(20):
    vi = k % 15; gi = k % 10
    r = note(f'maintenance {k}', a.post(a.o('/tasin-maintenance'), {
        'vehicle_reg': V(vi)['registration'], 'garage_name': GARAGES[gi][0], 'date': min(d('2026-10-08') + timedelta(days=k * 3), today),
        'problem_description': f'QA {SVC[k % 12]} issue on vehicle {vi+1}', 'service_type': SVC[k % 12], 'custom_purpose': 'Windscreen wiper motor' if SVC[k % 12] == 'Custom' else '',
        'parts_details': 'Genuine parts', 'labour_cost': 500 + (k % 5) * 300, 'parts_cost': 1000 + (k % 6) * 700, 'status': MST[(k // 5 + k) % 4] if k >= 4 else 'Delivered'}))
    REG['maintenance'].append({'seq': k, 'id': r.get('id'), 'garage': gi, 'vehicle': vi, 'total': r.get('totalCost')})
for k in range(15):
    gi = k % 10
    r = note(f'garage payment {k}', a.post(a.o(f'/garages/{GARAGE_IDS[gi]}/payments'), {'amount': [500, 800, 1000, 1500][k % 4], 'date': min(d('2026-11-01') + timedelta(days=k * 2), today), 'payment_method': 'Cash', 'account_id': acct_for('Cash'), 'reference': f'GAR-QA-{k+1}'}))
    REG['garage_payments'].append({'garage': gi, 'resp': str(r)[:110]})

print('· transfers')
pairs = [('QA Main Cash Account', 'QA Sonali Bank Current A/C'), ('QA Sonali Bank Current A/C', 'QA Main Cash Account'), ('QA Sonali Bank Current A/C', 'QA Dutch-Bangla Bank A/C')]
for k in range(10):
    f, t = pairs[k % 3]
    r = note(f'transfer {k}', a.post(a.o('/tasin-accounts/transfer'), {'from_account_id': int(ACC[f]), 'to_account_id': int(ACC[t]), 'amount': 5000 + k * 1000, 'reference': f'TRF-QA-{k+1}', 'description': f'{f} to {t}', 'date': min(d('2026-11-02') + timedelta(days=k * 4), today)}))
    REG['transfers'].append({'from': f, 'to': t, 'amount': 5000 + k * 1000, 'resp': str(r)[:100]})

print('· agreements')
for k in range(20):
    if k < 10:
        typ, party, veh = 'client', int(CLIENT_IDS[k % 10]), (int(VEH_IDS[k]) if k < 12 else None)
        title = f'Client rental agreement {k+1}'
    else:
        vi = k - 10
        typ, party, veh = 'owner', int(REG['owners'][VEH_OWNER[vi]]['id']), int(VEH_IDS[vi])
        title = f'Owner vehicle agreement {k-9}'
    r = note(f'agreement {k}', a.post(a.o('/tasin-agreements'), {'agreement_type': typ, 'party_id': party, 'vehicle_id': veh, 'title': title,
                                                                'start_date': f'2026-{10 + k % 3}-01', 'end_date': ['2026-12-20', '2026-12-13', '2027-03-31', '2026-12-08', '2027-09-30'][k % 5],
                                                                'monthly_amount': 30000 + k * 1500, 'default_terms': ['Payment within 15 days of invoice.'], 'custom_terms': [f'QA custom term {k+1}: fuel borne by client.'], 'finalize': k % 2 == 0}))
    REG['agreements'].append({'seq': k, 'type': typ, 'title': title, 'id': r.get('id')})

print('· vehicle papers (expiry alerts)')
PAPERS = ['registration', 'fitness', 'tax_token', 'insurance', 'route_permit']
exp = ['2026-12-08', '2026-12-13', '2026-12-21', '2026-12-31', '2027-02-15', '2026-12-05', '2027-06-30']
for vi in range(15):
    for pi, pt in enumerate(PAPERS[:4 if vi % 2 else 5]):
        r = note(f'paper v{vi} {pt}', a.post(a.o(f'/tasin-vehicles/{VEH_IDS[vi]}/papers'), {'paper_type': pt, 'paper_number': f'{pt[:3].upper()}-QA-{vi}{pi}', 'issue_date': '2025-12-01', 'expiry_date': exp[(vi + pi) % 7]}))
        REG['documents'].append({'kind': 'vehicle_paper', 'vehicle': vi, 'type': pt, 'id': r.get('id')})

print('· alerts / reminders / follow-ups / attendance')
for k in range(12):
    note(f'alert {k}', a.post(a.o('/tasin-alerts'), {'alert_type': ['payment', 'agreement', 'document', 'maintenance', 'custom'][k % 5], 'severity': ['info', 'warning', 'danger'][k % 3],
                                                       'title': f'QA alert {k+1}', 'detail': 'QA alert detail', 'due_date': today + timedelta(days=k - 3)}))
    REG['alerts'].append({'seq': k})
for k in range(8):
    r = note(f'reminder {k}', a.post(a.o('/custom-reminders'), {'title': f'QA reminder {k+1}', 'reminder_date': today + timedelta(days=k - 2), 'reminder_time': '10:00 AM', 'description': 'Call party', 'related_entity_type': 'Vehicle', 'related_entity_id': V(k)['registration']}))
    REG['reminders'].append({'seq': k, 'id': (r or {}).get('id')})
for k in range(6):
    note(f'followup {k}', a.post(a.o('/due-followups'), {'party_id': int(CLIENT_IDS[k]), 'party_type': 'Customer', 'follow_up_date': today - timedelta(days=k), 'contact_method': 'Phone Call', 'notes': f'Asked to pay invoice, promised in {k+2} days', 'next_follow_up_date': today + timedelta(days=k + 2), 'responsible_staff': 'qa_accountant'}))
    REG['followups'].append({'seq': k})
for k in range(15):
    note(f'attendance {k}', a.post(a.o('/driver-attendance'), {'driver_id': int(DRIVER_IDS[k % 12]), 'date': today - timedelta(days=k // 3), 'status': ['Present', 'Present', 'On Duty', 'Absent', 'Leave'][k % 5], 'notes': 'QA attendance'}))
    REG['attendance'].append({'seq': k})

if os.environ.get('QA_PASSWORD'):
    print('· users with different roles')
    for k, (un, role) in enumerate([('qa_admin2', 'admin'), ('qa_accountant', 'accountant'), ('qa_accountant2', 'accountant'), ('qa_ops', 'operations_manager'), ('qa_ops2', 'operations_manager'),
                                    ('qa_staff', 'staff'), ('qa_staff2', 'staff'), ('qa_staff3', 'staff'), ('qa_viewer', 'staff')]):
        r = note(f'user {un}', a.post(a.o('/tasin-settings/users'), {'username': un, 'password': os.environ['QA_PASSWORD'], 'email': f'{un}@example.invalid', 'role': role, 'name': un.replace('_', ' ').title(), 'phone': f'0170300{k:04d}'}))
        REG['users'].append({'username': un, 'role': role})
REG['users'].insert(0, {'username': 'qa_admin', 'role': 'super_admin'})


# ───────────────────────── stage 3: real image / PDF uploads ─────────────────────────
import io
from PIL import Image, ImageDraw, ImageFont


def make_img(title, sub, color, size=(900, 600)):
    im = Image.new('RGB', size, color)
    dr = ImageDraw.Draw(im)
    try: f1, f2 = ImageFont.truetype('arial.ttf', 44), ImageFont.truetype('arial.ttf', 26)
    except Exception: f1 = f2 = ImageFont.load_default()
    dr.rectangle([20, 20, size[0] - 20, size[1] - 20], outline='white', width=4)
    dr.text((50, 60), title, fill='white', font=f1)
    dr.text((50, 160), sub, fill='white', font=f2)
    dr.text((50, size[1] - 90), 'FICTIONAL TEST DATA - NOT A REAL DOCUMENT', fill='yellow', font=f2)
    b = io.BytesIO(); im.save(b, 'JPEG', quality=88); return b.getvalue()


def make_pdf(title, sub):
    im = Image.new('RGB', (1240, 1754), 'white')
    dr = ImageDraw.Draw(im)
    try: f1, f2 = ImageFont.truetype('arial.ttf', 54), ImageFont.truetype('arial.ttf', 32)
    except Exception: f1 = f2 = ImageFont.load_default()
    dr.text((100, 150), title, fill='black', font=f1)
    for n, line in enumerate(sub.split('|')): dr.text((100, 300 + n * 60), line, fill='black', font=f2)
    dr.text((100, 1600), 'FICTIONAL TEST DATA - NOT A REAL DOCUMENT', fill='red', font=f2)
    b = io.BytesIO(); im.save(b, 'PDF', resolution=150); return b.getvalue()


print('· uploads (real JPEG / PDF files)')
cols = ['#1f4e79', '#7b2d26', '#2e5d34', '#5b3a82', '#7a5c00']
ups = 0
def up(prefix, pk, name, data, ctype, **kw):
    global ups
    st, r = a.upload(prefix, pk, name, data, ctype, **kw)
    ups += 1 if 200 <= st < 300 else 0
    REG['documents'].append({'kind': 'upload', 'entity': prefix, 'pk': pk, 'name': name, 'status': st, 'category': kw.get('category', ''), 'ok': 200 <= st < 300})
for i, o in enumerate(REG['owners']):
    up('tasin-owners', o['id'], f'owner_{i+1}_photo.jpg', make_img(o['name'], 'OWNER PHOTO (QA)', cols[i % 5], (600, 600)), 'image/jpeg', kind='profile')
    up('tasin-owners', o['id'], f'owner_{i+1}_nid.pdf', make_pdf('National ID (sample)', f'Name: {o["name"]}|NID: 19XXXXXXXXX|Fictional sample'), 'application/pdf', category='nid')
for i in range(10):
    dr_ = REG['drivers'][i]
    up('tasin-drivers', dr_['id'], f'driver_{i+1}_photo.jpg', make_img(dr_['name'], 'DRIVER PHOTO (QA)', cols[(i + 1) % 5], (600, 600)), 'image/jpeg', kind='profile')
    up('tasin-drivers', dr_['id'], f'driver_{i+1}_license.jpg', make_img('DRIVING LICENSE (sample)', f'Holder: {dr_["name"]}', cols[(i + 2) % 5]), 'image/jpeg', category='license')
for i in range(12):
    vh = REG['vehicles'][i]
    up('tasin-vehicles', vh['id'], f'vehicle_{i+1}_front.jpg', make_img(vh['registration'], 'VEHICLE PHOTO (QA)', cols[i % 5]), 'image/jpeg', kind='profile')
    if i < 8:
        up('tasin-vehicles', vh['id'], f'vehicle_{i+1}_registration.pdf', make_pdf('Registration Paper (sample)', f'Reg: {vh["registration"]}'), 'application/pdf', category='registration')
for i in range(3):
    up('tasin-clients', REG['clients'][i]['id'], f'client_{i+1}_tradelicense.pdf', make_pdf('Trade License (sample)', REG['clients'][i]['name']), 'application/pdf', category='trade_license')
for i in range(4):
    if REG['agreements'][i]['id']:
        up('tasin-agreements', REG['agreements'][i]['id'], f'agreement_{i+1}.pdf', make_pdf('Rental Agreement (sample)', REG['agreements'][i]['title']), 'application/pdf', category='agreement_pdf')
for i in range(4):
    if REG['maintenance'][i]['id']:
        up('tasin-maintenance', REG['maintenance'][i]['id'], f'garage_bill_{i+1}.pdf', make_pdf('Garage Bill (sample)', f'Maintenance #{i+1}'), 'application/pdf', category='bill')
print(f'  uploaded {ups} of {sum(1 for x in REG["documents"] if x["kind"]=="upload")} files')

json.dump({'registry': REG}, open(OUT / 'registry.json', 'w'), indent=1, default=str)
print('stage 1 done; calls', a.calls, 'failures', len(a.fails))
for f in a.fails[:20]:
    print('   FAIL', f)
