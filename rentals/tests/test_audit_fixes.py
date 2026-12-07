"""Regression tests for the A-Z audit fixes: account balances move with EVERY payment, accrual-basis profit, vehicle agreement dates."""
import json
from decimal import Decimal as D
from django.contrib.auth import get_user_model
from django.test import TestCase, Client
from rentals.models import FinancialAccount, Membership, Organization

User = get_user_model()
B = '/api/v1'


class AuditFixBase(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name='Audit Org')
        u = User.objects.create_user('auditor', password='x')
        Membership.objects.create(organization=self.org, user=u, role='admin', is_super_admin=True)
        self.c = Client()
        self.c.force_login(u)
        self.o = f'{B}/orgs/{self.org.pk}'

    def post(self, path, body, ok=True):
        r = self.c.post(f'{self.o}{path}', data=json.dumps(body, default=str), content_type='application/json')
        if ok:
            self.assertEqual(r.status_code, 200, r.content)
        return r

    def get(self, path):
        r = self.c.get(f'{self.o}{path}')
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def bal(self, pk):
        return FinancialAccount.objects.get(pk=pk).current_balance

    def account(self, name, kind, opening):
        return int(self.post('/tasin-accounts', {'name': name, 'account_type': kind, 'opening_balance': opening}).json()['id'])

    def party(self, path, body):
        return int(self.post(path, body).json()['id'])


class AccountBalanceTests(AuditFixBase):
    def test_every_outgoing_payment_reduces_the_account_it_was_paid_from(self):
        cash = self.account('Cash', 'Cash', 100000)
        bank = self.account('Bank', 'Bank', 200000)
        owner = self.party('/tasin-owners', {'name': 'O', 'phone': '01700000001'})
        driver = self.party('/tasin-drivers', {'name': 'D', 'phone': '01900000001', 'monthly_salary': 20000})
        self.post('/tasin-vehicles', {'registration': 'DHAKA GA 1', 'model': 'X', 'owner_id': owner, 'monthly_rent': 40000, 'agreement_start': '2026-12-01'})
        garage = self.party('/tasin-garages', {'name': 'G', 'mobile': '01600000001'})
        self.post('/rent-accruals', {'period': '2026-12'})
        self.post('/tasin-maintenance', {'vehicle_reg': 'DHAKA GA 1', 'garage_name': 'G', 'date': '2026-12-02', 'problem_description': 'x', 'labour_cost': 1000, 'parts_cost': 3000})

        self.post(f'/owners/{owner}/ledger-payments', {'amount': 10000, 'date': '2026-12-03', 'payment_method': 'Cash'})
        self.assertEqual(self.bal(cash), D('90000'))
        self.post(f'/drivers/{driver}/advances', {'amount': 2000, 'date': '2026-12-03', 'payment_method': 'Bank Transfer'})
        self.assertEqual(self.bal(bank), D('198000'))
        self.post(f'/garages/{garage}/payments', {'amount': 1000, 'date': '2026-12-03', 'payment_method': 'Cash'})
        self.assertEqual(self.bal(cash), D('89000'))
        self.post('/tasin-expenses', {'date': '2026-12-03', 'category': 'Fuel', 'title': 'Petrol', 'amount': 500, 'payment_method': 'Bank Transfer', 'account_name': 'Bank'})
        self.assertEqual(self.bal(bank), D('197500'))
        self.post(f'/drivers/{driver}/salary-payments', {'salary_month': '2026-12', 'payment_date': '2026-12-04', 'amount_paid': 15000, 'payment_method': 'Cash'})
        self.assertEqual(self.bal(cash), D('74000'))

    def test_a_payment_can_name_the_account_and_never_touches_the_others(self):
        real = self.account('Real Cash', 'Cash', 100000)      # lowest pk: what a method-only payment would pick
        qa = self.account('QA Cash', 'Cash', 50000)
        owner = self.party('/tasin-owners', {'name': 'O', 'phone': '01700000041'})
        self.post('/tasin-vehicles', {'registration': 'DHAKA GA 7', 'model': 'X', 'owner_id': owner, 'monthly_rent': 40000, 'agreement_start': '2026-12-01'})
        self.post('/rent-accruals', {'period': '2026-12'})
        self.post(f'/owners/{owner}/ledger-payments', {'amount': 5000, 'date': '2026-12-03', 'payment_method': 'Cash', 'account_id': qa})
        self.assertEqual((self.bal(real), self.bal(qa)), (D('100000'), D('45000')))
        bad = self.post(f'/owners/{owner}/ledger-payments', {'amount': 1000, 'date': '2026-12-03', 'account_id': 99999}, ok=False)
        self.assertEqual(bad.status_code, 422)
        self.assertEqual((self.bal(real), self.bal(qa)), (D('100000'), D('45000')))

    def test_reversal_returns_money_to_the_same_account(self):
        cash = self.account('Cash', 'Cash', 50000)
        bank = self.account('Bank', 'Bank', 50000)
        driver = self.party('/tasin-drivers', {'name': 'D', 'phone': '01900000002', 'monthly_salary': 10000})
        r = self.post(f'/drivers/{driver}/salary-payments', {'salary_month': '2026-12', 'payment_date': '2026-12-04', 'amount_paid': 10000, 'payment_method': 'Bank Transfer'})
        self.assertEqual(self.bal(bank), D('40000'))
        self.post(f'/salary-payments/{r.json()["id"]}/reverse', {'reason': 'entered twice'})
        self.assertEqual(self.bal(bank), D('50000'))
        self.assertEqual(self.bal(cash), D('50000'))

    def test_transfer_moves_money_without_income_or_expense_and_rejects_overdraw(self):
        cash = self.account('Cash', 'Cash', 100000)
        bank = self.account('Bank', 'Bank', 200000)
        self.post('/tasin-accounts/transfer', {'from_account_id': cash, 'to_account_id': bank, 'amount': 30000, 'date': '2026-12-05'})
        self.assertEqual((self.bal(cash), self.bal(bank)), (D('70000'), D('230000')))
        self.assertEqual(self.post('/tasin-accounts/transfer', {'from_account_id': cash, 'to_account_id': bank, 'amount': 999999}, ok=False).status_code, 422)
        self.assertEqual(self.post('/tasin-accounts/transfer', {'from_account_id': cash, 'to_account_id': cash, 'amount': 1}, ok=False).status_code, 422)
        self.assertEqual(self.post('/tasin-accounts/transfer', {'from_account_id': cash, 'to_account_id': bank, 'amount': 0}, ok=False).status_code, 422)
        self.assertEqual((self.bal(cash), self.bal(bank)), (D('70000'), D('230000')))
        fin = self.get('/dashboard/kpis')['financials']
        self.assertEqual((fin['totalRevenue'], fin['totalExpenses']), (0.0, 0.0))


class AccrualProfitTests(AuditFixBase):
    def test_scenario_a_from_the_brief(self):
        """invoice 95,000; collected 70,000; owner rent 40,000 (paid 30,000); salary 20,000 (paid 15,000); fuel 5,000+3,000; maintenance 4,000 (garage paid 2,500); parking 1,000."""
        self.account('Cash', 'Cash', 0)
        owner = self.party('/tasin-owners', {'name': 'O', 'phone': '01700000011'})
        driver = self.party('/tasin-drivers', {'name': 'D', 'phone': '01900000011', 'monthly_salary': 20000})
        client = self.party('/tasin-clients', {'name': 'C', 'contact_person': 'C', 'phone': '01700000012'})
        garage = self.party('/tasin-garages', {'name': 'G', 'mobile': '01600000011'})
        self.post('/tasin-vehicles', {'registration': 'DHAKA GA 9', 'model': 'X', 'owner_id': owner, 'driver_id': driver, 'monthly_rent': 40000, 'agreement_start': '2026-12-01'})
        self.post('/rent-accruals', {'period': '2026-12'})
        inv = self.post('/tasin-invoices', {'client_id': client, 'issue_date': '2026-12-03', 'due_date': '2026-12-20',
                                            'custom_items': [{'description': 'Rental', 'quantity': 1, 'unit_price': 95000}]}).json()
        self.post(f'/tasin-invoices/{inv["id"]}/payments', {'date': '2026-12-04', 'amount': 70000, 'payment_method': 'Cash'})
        self.post(f'/owners/{owner}/ledger-payments', {'amount': 30000, 'date': '2026-12-05'})
        self.post(f'/drivers/{driver}/salary-payments', {'salary_month': '2026-12', 'payment_date': '2026-12-05', 'amount_paid': 15000})
        for cat, amt in (('Fuel', 5000), ('Fuel', 3000), ('Parking', 1000)):
            self.post('/tasin-expenses', {'date': '2026-12-05', 'category': cat, 'title': 't', 'amount': amt, 'vehicle_reg': 'DHAKA GA 9'})
        self.post('/tasin-maintenance', {'vehicle_reg': 'DHAKA GA 9', 'garage_name': 'G', 'date': '2026-12-05', 'problem_description': 'x', 'labour_cost': 1000, 'parts_cost': 3000})
        self.post(f'/garages/{garage}/payments', {'amount': 2500, 'date': '2026-12-05'})
        f = self.get('/dashboard/kpis')['financials']
        ac = f['accrual']
        self.assertEqual((ac['revenue'], ac['expenses'], ac['netProfit']), (95000.0, 73000.0, 22000.0))
        self.assertEqual((f['customerReceivable'], f['ownerPayable'], f['garagePayable']), (25000.0, 10000.0, 1500.0))
        self.assertEqual(f['totalBalance'], 13500.0)                      # cash movement is NOT profit
        self.assertEqual((f['totalRevenue'], f['totalExpenses']), (70000.0, 56500.0))   # existing cash-basis figures are unchanged

    def test_previous_due_and_settlements_are_not_revenue_or_cost(self):
        client = self.party('/tasin-clients', {'name': 'C', 'contact_person': 'C', 'phone': '01700000021', 'opening_balance': 20000,
                                               'opening_balance_type': 'receivable', 'opening_balance_date': '2026-11-30'})
        inv = self.post('/tasin-invoices', {'client_id': client, 'issue_date': '2026-12-01', 'due_date': '2026-12-16', 'discount': 2000,
                                            'custom_items': [{'description': 'a', 'quantity': 1, 'unit_price': 92000}]}).json()
        self.post(f'/tasin-invoices/{inv["id"]}/payments', {'date': '2026-12-03', 'amount': 50000})
        ac = self.get('/dashboard/kpis')['financials']['accrual']
        self.assertEqual((ac['revenue'], ac['expenses']), (90000.0, 0.0))


class VehicleAgreementDateTests(AuditFixBase):
    def test_agreement_dates_are_saved_validated_and_drive_rent_accrual(self):
        owner = self.party('/tasin-owners', {'name': 'O', 'phone': '01700000031'})
        v = self.post('/tasin-vehicles', {'registration': 'DHAKA GA 5', 'model': 'X', 'owner_id': owner, 'monthly_rent': 30000,
                                          'agreement_start': '2026-10-01', 'agreement_end': '2027-09-30'}).json()
        row = [x for x in self.get('/tasin-vehicles') if x['id'] == v['id']][0]
        self.assertEqual((row['agreementStart'], row['agreementEnd']), ('2026-10-01', '2027-09-30'))
        bad = self.post('/tasin-vehicles', {'registration': 'DHAKA GA 6', 'model': 'X', 'owner_id': owner, 'agreement_start': '2026-10-01', 'agreement_end': '2026-09-01'}, ok=False)
        self.assertEqual(bad.status_code, 422)
        created = self.post('/rent-accruals', {'period': '2026-10'}).json()['created']
        self.assertEqual(len(created), 1)                                  # October is now accruable for a backdated agreement


class DriverEarningsTests(AuditFixBase):
    def test_bonus_food_overtime_raise_salary_payable_and_flow_through_payment(self):
        """salary 25,000 + bonus 2,000 + food 1,000 + overtime 2,000 = 30,000; advance 5,000 recovered; pay 20,000 -> remaining 5,000."""
        cash = self.account('QA Cash', 'Cash', 100000)
        d = self.party('/tasin-drivers', {'name': 'D', 'phone': '01900000051', 'monthly_salary': 25000})
        self.post(f'/drivers/{d}/advances', {'amount': 5000, 'date': '2026-12-01', 'account_id': cash})
        self.assertEqual(self.bal(cash), D('95000'))
        for kind, amt in (('bonus', 2000), ('food_allowance', 1000), ('overtime', 2000)):
            self.post(f'/drivers/{d}/earnings', {'kind': kind, 'amount': amt, 'date': '2026-12-03', 'note': 'QA'})
        bad = self.post(f'/drivers/{d}/earnings', {'kind': 'lottery', 'amount': 10, 'date': '2026-12-03'}, ok=False)
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(self.post(f'/drivers/{d}/earnings', {'kind': 'bonus', 'amount': -5, 'date': '2026-12-03'}, ok=False).status_code, 422)
        r = self.post(f'/drivers/{d}/salary-payments', {'salary_month': '2026-12', 'payment_date': '2026-12-05', 'advance_adjustment': 5000,
                                                         'amount_paid': 20000, 'account_id': cash}).json()
        self.assertEqual((r['netPayable'], r['amountPaid'], r['remainingSalaryDue'], r['remainingAdvance']), ('25000.00', '20000.00', '5000.00', '0.00'))
        self.assertEqual(self.bal(cash), D('75000'))                 # advance 5,000 + salary 20,000 = 25,000 out, advance NOT counted twice
        ac = self.get('/dashboard/kpis')['financials']['accrual']
        self.assertEqual(ac['driverSalary'], 30000.0)                # salary 25,000 + earnings 5,000 recognised; the advance is not a cost

    def test_earning_is_idempotent_and_reversible(self):
        d = self.party('/tasin-drivers', {'name': 'D', 'phone': '01900000052', 'monthly_salary': 10000})
        h = {'HTTP_IDEMPOTENCY_KEY': 'e1'}
        body = json.dumps({'kind': 'bonus', 'amount': 500, 'date': '2026-12-03'})
        r1 = self.c.post(f'{self.o}/drivers/{d}/earnings', data=body, content_type='application/json', **h).json()
        r2 = self.c.post(f'{self.o}/drivers/{d}/earnings', data=body, content_type='application/json', **h).json()
        self.assertEqual((r1['replayed'], r2['replayed'], r1['entryId'], r2['entryId'] == r1['entryId']), (False, True, r1['entryId'], True))
        rev = self.post(f'/drivers/{d}/earnings/{r1["entryId"]}/reverse', {'reason': 'entered by mistake'})
        self.assertEqual(rev.status_code, 200)
        self.assertEqual(self.get(f'/drivers/{d}/finance')['remainingSalaryDue'], '0.00')


class StatementAndTenantTests(AuditFixBase):
    def test_vehicle_statement_net_profit_includes_direct_expenses(self):
        owner = self.party('/tasin-owners', {'name': 'O2', 'phone': '01700000032'})
        v = self.post('/tasin-vehicles', {'registration': 'DHAKA GA 9', 'model': 'X', 'owner_id': owner, 'monthly_rent': 10000}).json()
        for cat, amt in (('Fuel', 5000), ('Toll', 1000), ('Parking', 500)):
            self.post('/tasin-expenses', {'date': '2026-12-05', 'category': cat, 'title': 't', 'amount': amt, 'vehicle_reg': 'DHAKA GA 9'})
        f = self.get(f'/tasin-vehicle-search/{v["id"]}/statement')['financials']
        self.assertEqual(f['directExpenses'], 6500.0)
        self.assertEqual((f['ownerRent'], f['netProfit']), (0.0, -6500.0))        # nothing accrued yet: a monthly rate alone is not a cost

    def test_user_list_never_shows_other_tenants_users(self):
        other = Organization.objects.create(name='Other tenant')
        stranger = User.objects.create_user('stranger', password='x')
        Membership.objects.create(organization=other, user=stranger, role='admin')
        names = [u['username'] for u in self.get('/tasin-settings/users')]
        self.assertIn('auditor', names)
        self.assertNotIn('stranger', names)

    def test_custom_income_goes_to_the_named_account(self):
        a1 = self.account('Cash A', 'Cash', 1000)
        a2 = self.account('Cash B', 'Cash', 1000)
        self.post('/transactions/custom', {'transaction_type': 'Income', 'title': 'Ad', 'amount': 700, 'date': '2026-12-04', 'payment_method': 'Cash', 'account_id': a2})
        self.assertEqual((self.bal(a1), self.bal(a2)), (D('1000'), D('1700')))


class FullHistoryAndSalaryOracleTests(AuditFixBase):
    def test_transaction_history_is_not_capped_and_pages(self):
        self.account('Cash', 'Cash', 100000)
        for i in range(55):
            self.post('/tasin-expenses', {'date': '2026-12-05', 'category': 'Toll', 'title': f't{i}', 'amount': 10})
        self.assertEqual(len(self.get('/tasin-transactions')), 55)
        self.assertEqual(len(self.get('/tasin-transactions?limit=20&offset=40')), 15)

    def test_salary_example_25000_bonus_food_overtime_previous_due_advance_fuel(self):
        """gross 32,000 + previous 2,000 - advance 5,000 - fuel 3,000 = 26,000; paid 20,000; remaining 6,000."""
        cash = self.account('Cash', 'Cash', 100000)
        d = self.party('/tasin-drivers', {'name': 'D', 'phone': '01900000041', 'monthly_salary': 25000, 'previous_salary_due': 2000})
        self.post(f'/drivers/{d}/advances', {'amount': 5000, 'date': '2026-12-01', 'payment_method': 'Cash'})
        self.post(f'/drivers/{d}/fuel-gas', {'amount': 3000, 'date': '2026-12-02', 'direction': 'driver_owes', 'payment_method': 'Cash'})
        for kind, amt in (('bonus', 2000), ('food_allowance', 1500), ('overtime', 3500)):
            self.post(f'/drivers/{d}/earnings', {'kind': kind, 'amount': amt, 'date': '2026-12-03'})
        before = self.bal(cash)
        r = self.post(f'/drivers/{d}/salary-payments', {'salary_month': '2026-12', 'payment_date': '2026-12-06', 'advance_adjustment': 5000, 'fuel_gas_settlement': 3000,
                                                        'fuel_gas_mode': 'salary_deduction', 'fuel_gas_direction': 'driver_owes', 'amount_paid': 20000, 'payment_method': 'Cash'}).json()
        self.assertEqual((D(str(r['netPayable'])), D(str(r['remainingSalaryDue']))), (D('26000'), D('6000')))
        self.assertEqual(self.bal(cash) - before, D('-20000'))


class VehicleStatusTests(AuditFixBase):
    def status(self, pk):
        return [x for x in self.get('/tasin-vehicles') if x['id'] == pk][0]['status']

    def test_running_duty_marks_vehicle_on_duty_and_old_maintenance_does_not_release_it(self):
        owner = self.party('/tasin-owners', {'name': 'O3', 'phone': '01700000033'})
        v = self.post('/tasin-vehicles', {'registration': 'DHAKA GA 7', 'model': 'X', 'owner_id': owner}).json()['id']
        d = self.post('/tasin-duties', {'date': '2026-12-06', 'client_name': 'C', 'vehicle_id': v, 'vehicle_reg': 'DHAKA GA 7', 'driver_name': 'D', 'start_time': '09:00', 'end_time': '17:00',
                                        'pickup_location': 'a', 'destination': 'b', 'agreed_rent': 100, 'status': 'Running'}).json()['id']
        self.assertEqual(self.status(v), 'On Duty')
        self.post('/tasin-maintenance', {'date': '2026-11-01', 'vehicle_reg': 'DHAKA GA 7', 'garage_name': 'G', 'service_type': 'Oil Change', 'problem_description': 'old', 'status': 'Completed'})
        self.assertEqual(self.status(v), 'On Duty')
        self.post(f'/tasin-duties/{d}/status', {'status': 'Completed'})
        self.assertEqual(self.status(v), 'Available')


class VehiclePeriodProfitTests(AuditFixBase):
    def test_every_figure_covers_the_same_period_and_matches_the_report(self):
        owner = self.party('/tasin-owners', {'name': 'O4', 'phone': '01700000034'})
        v = self.post('/tasin-vehicles', {'registration': 'DHAKA GA 8', 'model': 'X', 'owner_id': owner, 'monthly_rent': 10000, 'agreement_start': '2026-10-01'}).json()['id']
        for period in ('2026-10', '2026-11'):
            self.post('/rent-accruals', {'period': period})
        for day, amount in (('2026-10-05', 30000), ('2026-11-05', 8000)):
            d = self.post('/tasin-duties', {'date': day, 'client_name': 'C', 'vehicle_id': v, 'vehicle_reg': 'DHAKA GA 8', 'driver_name': 'D', 'pickup_location': 'a',
                                            'destination': 'b', 'start_time': '09:00', 'agreed_rent': amount}).json()['id']
            self.post(f'/tasin-duties/{d}/status', {'status': 'Completed'})
        self.post('/tasin-expenses', {'date': '2026-10-06', 'category': 'Fuel', 'title': 't', 'amount': 2000, 'vehicle_reg': 'DHAKA GA 8'})
        url = f'/tasin-vehicle-search/{v}/statement'
        everything = self.get(url)['financials']
        october = self.get(url + '?date_from=2026-10-01&date_to=2026-10-31')['financials']
        november = self.get(url + '?date_from=2026-11-01&date_to=2026-11-30')['financials']
        self.assertEqual((october['totalIncome'], october['ownerRent'], october['netProfit']), (30000.0, 10000.0, 18000.0))
        self.assertEqual((november['totalIncome'], november['ownerRent'], november['netProfit']), (8000.0, 10000.0, -2000.0))
        self.assertEqual((everything['rentMonths'], everything['netProfit']), (2, 16000.0))
        row = self.get('/tasin-reports/vehicle-profitability?start_date=2026-10-01&end_date=2026-10-31')['vehicles'][0]
        self.assertEqual(row['netProfit'], october['netProfit'])


class LoginHistoryTests(AuditFixBase):
    def test_successful_and_failed_logins_are_listed(self):
        c = Client()
        for password, status in (('wrong', 401), ('x', 200)):
            r = c.post(f'{B}/auth/login', data=json.dumps({'username': 'auditor', 'password': password}), content_type='application/json', HTTP_USER_AGENT='TestBrowser')
            self.assertEqual(r.status_code, status, r.content)
        items = self.get('/audit-events?action=auth.')['items']
        self.assertEqual([i['action'] for i in items], ['auth.login', 'auth.login_failed'])
        self.assertEqual(items[0]['after']['device'], 'TestBrowser')
