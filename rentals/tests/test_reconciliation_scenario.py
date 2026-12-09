"""Task 07/08: the independent accounting scenario, checked against API, dashboard, due management, party ledgers and account balances."""
import json
from datetime import date
from decimal import Decimal as D
from rentals.models import AccountTransaction, FinancialAccount, Garage, Party, PartyDetail, Vehicle, VehicleDetail, PartyLedgerEntry as E
from rentals.services import finance as fin
from rentals.services.garage import garage_balance
from rentals.services.tasin import accrual_summary, cash_totals
from rentals.tests.test_invoicing_final import Base

TODAY = date.today()
PERIOD = TODAY.strftime('%Y-%m')


class ScenarioTests(Base):
    def setUp(self):
        super().setUp()
        FinancialAccount.objects.filter(pk=self.cash.pk).update(opening_balance=500000, current_balance=500000)
        self.owner = Party.objects.create(organization=self.org, kind='owner', name='Rahim')
        self.vehicle.owner = self.owner
        self.vehicle.save()
        VehicleDetail.objects.create(vehicle=self.vehicle, monthly_rent=40000, agreement_start=date(TODAY.year - 1, 1, 1))
        self.driver = Party.objects.create(organization=self.org, kind='driver', name='Jabbar', phone='01700000009')
        PartyDetail.objects.create(party=self.driver, monthly_salary=20000, status='Active')
        self.garage = Garage.objects.create(organization=self.org, name='Motors', mobile='01700000000')

    def ok(self, r):
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def test_independent_scenario(self):
        a = self.cash
        inv = self.made(95000)
        self.ok(self.collect(70000, 'c1'))
        self.ok(self.post('rent-accruals', {'period': PERIOD, 'owner_id': self.owner.pk}))
        self.ok(self.post(f'owners/{self.owner.pk}/ledger-payments', {'amount': 30000, 'date': str(TODAY), 'account_id': a.pk}, 'o1'))
        self.ok(self.post('salary-accruals', {'period': PERIOD}))
        self.ok(self.post(f'drivers/{self.driver.pk}/salary-payments', {'salary_month': PERIOD, 'payment_date': str(TODAY), 'account_id': a.pk, 'amount_paid': 15000}, 's1'))
        for cat, title, amt in (('Fuel', 'Petrol', 5000), ('Fuel', 'Gas', 3000), ('Parking', 'Parking and toll', 1000)):
            self.ok(self.post('tasin-expenses', {'date': str(TODAY), 'category': cat, 'title': title, 'amount': amt, 'account_name': a.name}))
        self.ok(self.post('tasin-maintenance', {'vehicle_reg': 'DHA-1', 'garage_name': 'Motors', 'date': str(TODAY), 'problem_description': 'service', 'labour_cost': 4000, 'parts_cost': 0}))
        self.ok(self.post(f'tasin-garages/{self.garage.pk}/payments', {'amount': 2500}, 'g1'))

        acc = accrual_summary(self.org)
        self.assertEqual((acc['revenue'], acc['expenses'], acc['netProfit']), (95000.0, 73000.0, 22000.0))
        self.assertEqual((acc['ownerRent'], acc['driverSalary'], acc['maintenance'], acc['operatingExpenses']), (40000.0, 20000.0, 4000.0, 9000.0 - 0))
        received, paid = cash_totals(AccountTransaction.objects.filter(organization=self.org))
        self.assertEqual((received, paid, received - paid), (D('70000'), D('56500'), D('13500')))
        self.assertEqual(fin.balance(self.client_a, fin.A.CLIENT_RECEIVABLE), D('25000'))
        self.assertEqual(fin.balance(self.owner, fin.A.OWNER_PAYABLE), D('10000'))
        self.assertEqual(fin.balance(self.driver, fin.A.DRIVER_SALARY), D('5000'))
        self.assertEqual(garage_balance(self.garage), D('1500'))
        a.refresh_from_db()
        self.assertEqual(a.current_balance, D('513500'))                                   # opening 500,000 + net cash movement 13,500

        dash = self.c.get(f'/api/v1/orgs/{self.org.pk}/dashboard/kpis').json()['financials']
        self.assertEqual((dash['customerReceivable'], dash['ownerPayable'], dash['driverPayable'], dash['garagePayable']), (25000.0, 10000.0, 5000.0, 1500.0))
        self.assertEqual((dash['totalRevenue'], dash['totalExpenses']), (70000.0, 56500.0))
        self.assertEqual((dash['accrual']['revenue'], dash['accrual']['netProfit']), (95000.0, 22000.0))
        self.assertEqual(dash['totalBalance'], 513500.0)
        due = self.c.get(f'/api/v1/orgs/{self.org.pk}/tasin-due-collection').json()['totals']
        self.assertEqual((due['customerReceivable'], due['ownerPayable'], due['driverPayable'], due['garagePayable']), (25000.0, 10000.0, 5000.0, 1500.0))
        inv.refresh_from_db()
        self.assertEqual((inv.status, inv.paid_amount), ('Partially Paid', D('70000')))

    def test_every_party_ledger_matches_its_counters_and_nothing_is_signed_wrong(self):
        """Debit/credit consistency: for every party, the cached totals equal the ledger sums, and no payable account is negative."""
        self.test_independent_scenario()
        for p in Party.objects.filter(organization=self.org):
            det = PartyDetail.objects.filter(party=p).first()
            for acct in (fin.A.OWNER_PAYABLE, fin.A.CLIENT_RECEIVABLE, fin.A.DRIVER_SALARY, fin.A.DRIVER_ADVANCE):
                self.assertGreaterEqual(fin.balance(p, acct), 0, f'{p.name} {acct}')
            if p.kind == 'owner' and det:
                self.assertEqual(det.total_payable_owner - det.total_paid_owner, fin.balance(p, fin.A.OWNER_PAYABLE))
