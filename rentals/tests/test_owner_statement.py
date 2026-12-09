"""Task 02/01: owner with three vehicles — profile, statement, receipts agree with the ledger, accounts and due management."""
import json
from datetime import date
from decimal import Decimal as D
from rentals.models import FinancialAccount, Membership, Party, Vehicle, VehicleDetail, PartyDetail
from rentals.services import finance as fin
from rentals.tests.test_invoicing_final import Base

TODAY = date.today()
MONTH = TODAY.strftime('%Y-%m')


class OwnerStatementTests(Base):
    def setUp(self):
        super().setUp()
        self.owner = Party.objects.create(organization=self.org, kind='owner', name='Karim Owner', phone='01711111111')
        PartyDetail.objects.create(party=self.owner, bank_name='Brac Bank', account_number='123', account_name='Karim')
        self.bank = FinancialAccount.objects.create(organization=self.org, name='Main Bank', account_type='Bank', opening_balance=500000, current_balance=500000)
        self.veh = []
        for reg, rent in (('DHA-A', 40000), ('DHA-B', 35000), ('DHA-C', 45000)):
            v = Vehicle.objects.create(organization=self.org, registration=reg, model_name='Hiace', owner=self.owner)
            VehicleDetail.objects.create(vehicle=v, monthly_rent=rent, agreement_start=date(TODAY.year - 1, 1, 1))
            self.veh.append(v)
        fin.set_opening_balance(self.org, self.owner, None, 'payable', D('15000'), TODAY)
        self.assertEqual(self.post('rent-accruals', {'period': MONTH, 'owner_id': self.owner.pk}).status_code, 200)
        for amt, key in ((50000, 'k1'), (30000, 'k2')):
            r = self.post(f'owners/{self.owner.pk}/ledger-payments', {'amount': amt, 'date': str(TODAY), 'payment_method': 'Bank Transfer',
                                                                      'account_id': self.bank.pk, 'reference': f'REF-{key}'}, key)
            self.assertEqual(r.status_code, 200, r.content)

    def get(self, path):
        r = self.c.get(f'/api/v1/orgs/{self.org.pk}/owners/{self.owner.pk}/{path}')
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def test_three_vehicle_scenario_is_consistent_everywhere(self):
        st = self.get('statement')
        self.assertEqual((st['openingBalance'], st['totalCharged'], st['totalPaid'], st['closingBalance']), ('0.00', '135000.00', '80000.00', '55000.00'))
        self.assertEqual(st['remainingPayable'], '55000.00')
        by = {v['vehicle']: v for v in st['vehicles']}
        self.assertEqual([by[r]['charged'] for r in ('DHA-A', 'DHA-B', 'DHA-C')], ['40000.00', '35000.00', '45000.00'])
        self.assertEqual(st['lines'][-1]['balance'], '55000.00')
        pays = [l for l in st['lines'] if l['type'] == 'payment']
        self.assertEqual([p['account'].startswith('Main Bank') for p in pays], [True, True])
        self.assertEqual([p['reference'] for p in pays], ['REF-k1', 'REF-k2'])
        prof = self.get('profile')
        self.assertEqual((prof['previousOutstanding'], prof['totalAccruedRent'], prof['totalPayments'], prof['remainingPayable']), ('15000.00', '120000.00', '80000.00', '55000.00'))
        self.assertEqual(prof['totalMonthlyRent'], '120000.00')
        self.assertEqual(prof['bank']['bankName'], 'Brac Bank')
        self.assertEqual(len(prof['vehicles']), 3)
        self.bank.refresh_from_db()
        self.assertEqual(self.bank.current_balance, D('420000.00'))
        lst = self.c.get(f'/api/v1/orgs/{self.org.pk}/tasin-owners').json()
        row = next(o for o in lst if o['id'] == str(self.owner.pk))
        self.assertEqual(row['due'], 55000.0)

    def test_range_opening_balance_and_receipt(self):
        st = self.get(f'statement?date_from={TODAY + __import__("datetime").timedelta(days=1)}')
        self.assertEqual((st['openingBalance'], st['closingBalance'], st['lines']), ('55000.00', '55000.00', []))
        st = self.get(f'statement?month={MONTH}')
        self.assertEqual(st['closingBalance'], '55000.00')
        pay = next(l for l in self.get('statement')['lines'] if l['type'] == 'payment')
        rc = self.get(f"payments/{pay['id']}/receipt")
        self.assertEqual((rc['amount'], rc['payableAfterPayment']), ('50000.00', '85000.00'))
        self.assertTrue(rc['receiptNo'].startswith('OWN-RCT-'))
        bad = self.c.get(f'/api/v1/orgs/{self.org.pk}/owners/{self.owner.pk}/statement?month=2026-13')
        self.assertEqual(bad.status_code, 422)
        other = self.c.get(f'/api/v1/orgs/{self.org.pk}/owners/{self.owner.pk}/payments/999999/receipt')
        self.assertEqual(other.status_code, 404)

    def test_reversal_shows_in_statement(self):
        Membership.objects.filter(user_id=self.c.session['_auth_user_id']).update(is_super_admin=True)
        r = self.post(f'owners/{self.owner.pk}/charges', {'amount': 700, 'date': str(TODAY), 'description': 'Extra'})
        self.post(f"owners/{self.owner.pk}/charges/{r.json()['entryId']}/reverse", {'reason': 'wrong'})
        st = self.get('statement')
        self.assertEqual(st['closingBalance'], '55000.00')
        self.assertIn('reversal', [l['type'] for l in st['lines']])
