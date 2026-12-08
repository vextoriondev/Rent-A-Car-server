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
