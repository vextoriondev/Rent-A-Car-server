"""Regression tests: account ledger, attendance, dispatch, renewal, reconciliation, report builder, company defaults."""
import json
from datetime import date, timedelta
from decimal import Decimal as D
from rentals.models import FinancialAccount, TasinAgreement, TripDispatch, CompanyProfile, Party
from rentals.tests.test_invoicing_final import Base

TODAY = date.today()


class LedgerTests(Base):
    def setUp(self):
        super().setUp()
        FinancialAccount.objects.filter(pk=self.cash.pk).update(opening_balance=1000, current_balance=1000)
        self.bank = FinancialAccount.objects.create(organization=self.org, name='Bank', account_type='Bank', opening_balance=5000, current_balance=5000)
        old = str(TODAY - timedelta(days=10))
        self.post('tasin-expenses', {'date': old, 'category': 'Parking', 'title': 'p', 'amount': 100, 'payment_method': 'Cash'})
        self.post('tasin-accounts/transfer', {'from_account_id': self.bank.pk, 'to_account_id': self.cash.pk, 'amount': 300, 'date': str(TODAY)})

    def ledger(self, query=''):
        return self.c.get(f'/api/v1/orgs/{self.org.pk}/tasin-reports/account-ledger{query}').json()

    def test_one_account_closes_at_its_own_balance(self):
        for acc in (self.cash, self.bank):
            r = self.ledger(f'?account_id={acc.pk}')
            acc.refresh_from_db()
            self.assertEqual(D(str(r['closingBalance'])), acc.current_balance, acc.name)

    def test_start_date_carries_the_earlier_balance(self):
        r = self.ledger(f'?account_id={self.cash.pk}&start_date={TODAY}')
        self.assertEqual((r['openingBalance'], r['closingBalance'], len(r['transactions'])), (900.0, 1200.0, 1))

    def test_all_accounts_ignore_transfers_in_the_total(self):
        self.assertEqual(self.ledger()['closingBalance'], 5900.0)

    def test_reconciliation_uses_each_transaction_once_on_the_right_account_and_direction(self):
        rows = [{'date': str(TODAY), 'amount': 300, 'type': 'Debit'}] * 2 + [{'date': str(TODAY), 'amount': 100, 'type': 'Debit'}]
        r = self.post('bank-reconciliation/match', {'account_id': self.bank.pk, 'rows': rows})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()['matched_count'], r.json()['unmatched_count']), (1, 2))


class AttendanceTests(Base):
    def test_unrecorded_days_are_not_counted_present(self):
        Party.objects.create(organization=self.org, kind='driver', name='D1')
        r = self.c.get(f'/api/v1/orgs/{self.org.pk}/driver-attendance').json()['drivers'][0]
        self.assertEqual(r['total_present'], 0)
        self.assertGreaterEqual(r['summary']['Not recorded'], 28)


class DispatchTests(Base):
    def test_dispatch_prepares_a_link_and_never_claims_sent(self):
        duty = self.duty(self.client_a)
        duty.driver = Party.objects.create(organization=self.org, kind='driver', name='D1', phone='01711000000')
        duty.save()
        for channel in ('whatsapp', 'sms'):
            r = self.post(f'duties/{duty.pk}/dispatch', {'channel': channel})
            self.assertEqual(r.status_code, 200, r.content)
            self.assertEqual(r.json()['status'], 'Prepared')
        self.assertEqual(set(TripDispatch.objects.values_list('status', flat=True)), {'Queued'})

    def test_driver_without_a_phone_is_refused(self):
        duty = self.duty(self.client_a)
        r = self.post(f'duties/{duty.pk}/dispatch', {'channel': 'SMS'})
        self.assertEqual(r.status_code, 422, r.content)
        self.assertFalse(TripDispatch.objects.exists())


class RenewalTests(Base):
    def test_renewal_keeps_history_and_happens_once(self):
        old = TasinAgreement.objects.create(organization=self.org, agreement_type='client', party=self.client_a, title='Rent', start_date=date(2026, 1, 1),
                                            end_date=date(2026, 12, 31), monthly_amount=1000, status='final')
        body = {'new_start_date': '2027-01-01', 'new_end_date': '2027-12-31', 'new_monthly_rent': 1200}
        r = self.post(f'agreements/{old.pk}/renew', body)
        self.assertEqual(r.status_code, 200, r.content)
        old.refresh_from_db()
        new = TasinAgreement.objects.get(renewed_from=old)
        self.assertEqual((old.status, new.status, new.monthly_amount), ('ended', 'draft', D('1200')))
        self.assertEqual(self.post(f'agreements/{old.pk}/renew', body).status_code, 409)


class ReportAndCompanyTests(Base):
    def test_every_builder_module_returns_its_records(self):
        self.made(700)
        for module, expected in (('invoices', 1), ('clients', 2), ('owners', 1), ('parties', 3), ('maintenance', 0), ('drivers', 0)):
            r = self.post('custom-report-builder', {'module': module, 'fields': []}).json()
            self.assertEqual(r['total_count'], expected, module)

    def test_new_company_profile_has_no_invented_numbers(self):
        r = self.c.get(f'/api/v1/orgs/{self.org.pk}/tasin-settings/company')
        self.assertEqual(r.status_code, 200)
        p = CompanyProfile.objects.get(organization=self.org)
        self.assertEqual((p.bin, p.tin, p.phone, p.address), ('', '', '', ''))


class MaintenanceTests(Base):
    def setUp(self):
        super().setUp()
        from rentals.models import Garage
        self.garage = Garage.objects.create(organization=self.org, name='Motors', mobile='01700000000')
        self.part = self.post('spare-parts', {'part_code': 'OIL', 'name': 'Oil', 'quantity': 5, 'cost_per_unit': 500}).json()['id']

    def body(self, labour=4000, garage='Motors', parts=0):
        return {'vehicle_reg': 'DHA-1', 'garage_name': garage, 'date': str(TODAY), 'problem_description': 'x', 'labour_cost': labour, 'parts_cost': parts}

    def job(self, **kw):
        r = self.post('tasin-maintenance', self.body(**kw))
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()['id']

    def put(self, pk, **kw):
        return self.c.put(f'/api/v1/orgs/{self.org.pk}/tasin-maintenance/{pk}', data=json.dumps(self.body(**kw)), content_type='application/json')

    def due(self):
        from rentals.services.garage import garage_balance
        return garage_balance(self.garage)

    def pay(self, amount):
        self.assertEqual(self.post(f'tasin-garages/{self.garage.pk}/payments', {'amount': amount}).status_code, 200)

    def test_correcting_an_unknown_garage_name_bills_the_garage(self):
        pk = self.job(garage='Motrs')
        self.assertEqual(self.due(), 0)
        self.assertEqual(self.put(pk).status_code, 200)
        self.assertEqual(self.due(), 4000)

    def test_paid_job_cannot_be_deleted_or_reduced(self):
        pk = self.job()
        self.pay(4000)
        boss = self.c.session['_auth_user_id']
        from rentals.models import Membership
        Membership.objects.filter(user_id=boss).update(is_super_admin=True)
        self.assertEqual(self.c.delete(f'/api/v1/orgs/{self.org.pk}/tasin-maintenance/{pk}').status_code, 409)
        self.assertEqual(self.put(pk, labour=1000).status_code, 409)
        self.assertEqual(self.due(), 0)

    def test_stock_cannot_go_negative_and_own_parts_are_not_billed_to_the_garage(self):
        pk = self.job(labour=1000)
        self.assertEqual(self.post(f'spare-parts/{self.part}/consume', {'maintenance_id': int(pk), 'quantity': 9}).status_code, 422)
        self.assertEqual(self.post(f'spare-parts/{self.part}/consume', {'maintenance_id': int(pk), 'quantity': 5}).status_code, 200)
        from rentals.models import MaintenanceRecord, SparePart
        m = MaintenanceRecord.objects.get(pk=pk)
        self.assertEqual((m.total_cost, self.due(), SparePart.objects.get(pk=self.part).quantity), (3500, 1000, 0))
        self.assertEqual(self.put(pk, labour=1200, parts=2500).status_code, 200)
        self.assertEqual(self.due(), 1200)


class DueAndCashTests(Base):
    def test_aging_comes_from_real_dates(self):
        from datetime import timedelta
        from rentals.services import finance as fin
        client = self.clients[0] if hasattr(self, 'clients') else None
        from rentals.models import Party
        client = client or Party.objects.filter(organization=self.org, kind=Party.Kind.CUSTOMER).first()
        fin.set_opening_balance(self.org, client, None, 'receivable', 5000, TODAY - timedelta(days=75))
        row = next(r for r in self.c.get(f'/api/v1/orgs/{self.org.pk}/tasin-due-collection').json()['clients'] if r['id'] == str(client.pk))
        self.assertEqual((row['overdueDays'], row['aging']['61-90'], row['status']), (75, 5000, 'overdue'))

    def test_a_reversal_cancels_its_original_instead_of_counting_twice(self):
        from rentals.models import AccountTransaction
        from rentals.services.tasin import cash_totals, accrual_summary
        for i, (kind, category, amount) in enumerate([('Expense', 'Fuel', 900), ('Income', 'Reversal: Fuel', 900),
                                                     ('Income', 'Customer Collection', 400), ('Expense', 'Reversal: Customer Collection', 400)]):
            AccountTransaction.objects.create(organization=self.org, transaction_id=f'T{i}', date=TODAY, transaction_type=kind, category=category, amount=amount)
        self.assertEqual(cash_totals(AccountTransaction.objects.filter(organization=self.org)), (0, 0))
        self.assertEqual(accrual_summary(self.org)['operatingExpenses'], 0)


class FormFieldTests(Base):
    def test_vehicle_edit_saves_identity_fields(self):
        from rentals.models import Vehicle
        v = Vehicle.objects.filter(organization=self.org).first()
        r = self.c.put(f'/api/v1/orgs/{self.org.pk}/tasin-vehicles/{v.pk}', data=json.dumps({'registration': v.registration, 'chassis_no': 'CH1', 'engine_no': 'EN1', 'color': 'Red'}), content_type='application/json')
        self.assertEqual(r.status_code, 200, r.content)
        v.detail.refresh_from_db()
        self.assertEqual((v.detail.chassis_no, v.detail.engine_no, v.detail.color), ('CH1', 'EN1', 'Red'))


class BackupTests(Base):
    def test_only_a_super_admin_gets_a_complete_backup_without_passwords(self):
        from rentals.models import Membership
        url = f'/api/v1/orgs/{self.org.pk}/backup/download'
        self.assertEqual(self.c.get(url).status_code, 403)
        Membership.objects.filter(user_id=self.c.session['_auth_user_id']).update(is_super_admin=True)
        data = self.c.get(url).json()
        self.assertEqual((data['format'], len(data['records'])), ('tasin-org-backup/1', data['recordCount']))
        self.assertTrue(data['counts']['rentals.party'] >= 1 and data['counts']['rentals.vehicle'] >= 1)
        self.assertTrue(all(r['fields']['password'].startswith('!') for r in data['records'] if r['model'] == 'auth.user'))


class SalaryRunTests(Base):
    def test_a_month_is_generated_once(self):
        from rentals.models import Party, PartyDetail
        from rentals.services import finance as fin
        d = Party.objects.create(organization=self.org, kind=Party.Kind.DRIVER, name='Karim', phone='01700000001')
        PartyDetail.objects.create(party=d, monthly_salary=20000)
        body = {'period': TODAY.strftime('%Y-%m')}
        r = self.post('salary-accruals', {**body, 'dry_run': True})
        self.assertEqual((r.status_code, len(r.json().get('created', []))), (200, 1), r.content)
        self.assertEqual(fin.balance(d, fin.A.DRIVER_SALARY), 0)
        self.assertEqual(self.post('salary-accruals', body).status_code, 200)
        self.assertEqual(self.post('salary-accruals', body).json()['created'], [])
        self.assertEqual(fin.balance(d, fin.A.DRIVER_SALARY), 20000)


class AccountValidationTests(Base):
    def test_negative_opening_and_duplicate_accounts_are_refused(self):
        body = {'name': 'Petty', 'account_type': 'Cash', 'opening_balance': -1}
        self.assertEqual(self.post('tasin-accounts', body).status_code, 422)
        self.assertEqual(self.post('tasin-accounts', {**body, 'opening_balance': 0}).status_code, 200)
        self.assertEqual(self.post('tasin-accounts', {**body, 'opening_balance': 0}).status_code, 409)


class OwnerChargeReversalTests(Base):
    def test_a_charge_can_be_added_and_reversed_once(self):
        from rentals.models import Party, Membership
        from rentals.services import finance as fin
        owner = Party.objects.create(organization=self.org, kind=Party.Kind.OWNER, name='Rahim', phone='01700000002')
        r = self.post(f'owners/{owner.pk}/charges', {'amount': 500, 'date': str(TODAY), 'description': 'Parking'})
        self.assertEqual(r.status_code, 200, r.content)
        Membership.objects.filter(user_id=self.c.session['_auth_user_id']).update(is_super_admin=True)
        url = f"owners/{owner.pk}/charges/{r.json()['entryId']}/reverse"
        self.assertEqual(self.post(url, {'reason': 'wrong'}).status_code, 200)
        self.assertEqual(self.post(url, {'reason': 'wrong'}).status_code, 409)
        self.assertEqual(fin.balance(owner, fin.A.OWNER_PAYABLE), 0)


class ExpenseReversalTests(Base):
    def test_reversal_returns_the_money_once(self):
        from rentals.models import FinancialAccount, Membership
        from rentals.services.tasin import cash_totals
        from rentals.models import AccountTransaction
        acct = FinancialAccount.objects.filter(organization=self.org).first()
        before = acct.current_balance
        r = self.post('tasin-expenses', {'date': str(TODAY), 'category': 'Fuel', 'title': 'Diesel', 'amount': 300, 'account_name': acct.name})
        self.assertEqual(r.status_code, 200, r.content)
        Membership.objects.filter(user_id=self.c.session['_auth_user_id']).update(is_super_admin=True)
        url = f"tasin-expenses/{r.json()['id']}/reverse"
        self.assertEqual(self.post(url, {'reason': 'typed twice'}).status_code, 200)
        self.assertEqual(self.post(url, {'reason': 'again'}).status_code, 409)
        acct.refresh_from_db()
        self.assertEqual(acct.current_balance, before)
        self.assertEqual(cash_totals(AccountTransaction.objects.filter(organization=self.org)), (0, 0))
