"""Financial notification engine, end to end through the real HTTP API. Only the SMS and email transports are mocked:
no real message can leave. Every person, number and address here is synthetic."""
import json
import logging
from datetime import timedelta
from decimal import Decimal as D
from unittest import mock
from urllib.parse import unquote_plus
from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase, Client, override_settings
from django.utils import timezone
from ..models import (AccountTransaction, FinancialAccount, FinancialEvent as Ev, FinancialNotification as N, Garage, GarageLedgerEntry,
                      Membership, NotifySettings, Organization, Party, PartyDetail, PartyLedgerEntry, SmsConfig, SmsLog, Vehicle)
from ..services import finance as fin, finnotify, sms_alpha
from ..services.email_resend import EmailResult

User = get_user_model()
KEY = 'TESTKEY-abcdef-123456'
TEST_SMS, TEST_MAIL, ADMIN_SMS, ADMIN_MAIL = '8801700000999', 'tester@example.test', '8801700000100', 'admin@example.test'
DRV, OWN, CLI, GRG = '8801711000001', '8801711000002', '8801711000003', '8801711000004'
DAY = '2026-11-20'


class Providers:
    """Fake Alpha + fake Resend. Records everything that would have left the server."""
    def __init__(self):
        self.sms, self.mail, self.sms_reply, self.mail_reply, self.n = [], [], None, None, 7000
        self.destinations = {}

    def call(self, req, key):
        if req.get_method() == 'POST':
            self.sms.append({k: unquote_plus(v) for k, v in (x.split('=', 1) for x in req.data.decode().split('&'))})
            if self.sms_reply:
                return self.sms_reply
            self.n += 1
            self.destinations[str(self.n)] = self.sms[-1]['to']
            return (200, {'error': 0, 'msg': 'ok', 'data': {'request_id': self.n}}, '{"error":0}', '')
        rid = req.full_url.split('?')[0].rstrip('/').split('/')[-1]
        recipients = [{'status': 'Delivered', 'number': self.destinations.get(rid)}]
        return (200, {'error': 0, 'msg': 'Success', 'data': {'request_id': rid, 'request_status': 'Complete',
                                                          'recipients': recipients}}, '{}', '')

    def email(self, to, subject, text, html='', reply_to='', from_name=''):
        self.mail.append({'to': to, 'subject': subject, 'text': text, 'html': html, 'reply_to': reply_to, 'from_name': from_name})
        return self.mail_reply or EmailResult(True, 'resend', message_id=f'em-{len(self.mail)}')

    def sms_to(self):
        return [s['to'] for s in self.sms]


@override_settings(ALPHA_SMS_API_KEY=KEY, RESEND_API_KEY='re_test', EMAIL_FROM_ADDRESS='noreply@example.test', SMS_LIVE_ALLOWED=True)
class Base(TestCase):
    MODE = 'live'    # semantic tests use Live with mocked transports so recipient resolution is visible; no cap applies

    def setUp(self):
        self.p = Providers()
        for patcher in (mock.patch.object(sms_alpha, '_call', self.p.call), mock.patch.object(finnotify, 'send_email', self.p.email)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.org = Organization.objects.create(name='Fin Org')
        self.admin = User.objects.create_user('fin_admin', password='x')
        Membership.objects.create(organization=self.org, user=self.admin, role='admin', is_super_admin=True)
        self.c = Client()
        self.c.force_login(self.admin)
        self.base = f'/api/v1/orgs/{self.org.pk}'
        self.driver = self.party('driver', 'Karim Mia (DEMO)', '01711000001', 'karim@example.test')
        PartyDetail.objects.update_or_create(party=self.driver, defaults={'monthly_salary': D('18000')})
        self.owner = self.party('owner', 'Abdul Owner (DEMO)', '+8801711000002', 'owner@example.test')
        self.client_p = self.party('customer', 'Rahim Traders (DEMO)', '01711000003', 'billing@example.test')
        self.garage = Garage.objects.create(organization=self.org, garage_id='GRG-1', name='Dhaka Motors (DEMO)', mobile='01711000004', email='garage@example.test')
        self.vehicle = Vehicle.objects.create(organization=self.org, owner=self.owner, registration='DHAKA METRO GA 11-2233')
        self.cash = FinancialAccount.objects.create(organization=self.org, account_id='ACC-001', name='Cash', account_type='Cash', opening_balance=100000, current_balance=100000)
        cfg = sms_alpha.get_config(self.org)
        cfg.enabled, cfg.mode, cfg.test_recipient = True, self.MODE, TEST_SMS
        cfg.live_confirmed_at = timezone.now() if self.MODE == 'live' else None
        cfg.save()
        NotifySettings.objects.update_or_create(organization=self.org, defaults=dict(
            email_enabled=True, test_email=TEST_MAIL, admin_phone=ADMIN_SMS, admin_email=ADMIN_MAIL, driver_contact='01800000001',
            owner_contact='01800000002', client_contact='01800000003', vendor_contact='01800000004'))

    def party(self, kind, name, phone, email, org=None):
        return Party.objects.create(organization=org or self.org, kind=kind, name=name, phone=phone, email=email)

    def api(self, method, path, body=None, status=200, client=None, **headers):
        with self.captureOnCommitCallbacks(execute=True):
            r = getattr(client or self.c, method)(self.base + path, json.dumps(body) if body is not None else None, content_type='application/json', headers=headers) \
                if body is not None else getattr(client or self.c, method)(self.base + path, headers=headers)
        if status:
            self.assertEqual(r.status_code, status, r.content)
        return r

    def post(self, path, body, **kw):
        return self.api('post', path, body, **kw)

    def categories(self, **kw):
        self.api('put', '/tasin-settings/notify', {'categories': kw})

    def last(self):
        return Ev.objects.filter(organization=self.org).order_by('-id').first()

    def rows(self, ev=None, **kw):
        return {(n.audience, n.channel): n for n in (ev or self.last()).notifications.filter(**kw)}

    def party_sms(self, ev=None):
        return self.rows(ev)[('party', 'sms')]

    def reset(self):
        self.p.sms.clear(); self.p.mail.clear()

    def assert_clean(self, text):
        for bad in ('None', 'undefined', 'null', '{', '}', 'N/A'):
            self.assertNotIn(bad, text, text)

    def assert_four(self, phone, mail):
        """party SMS + admin SMS + party email + admin email, each to the right registered contact, once."""
        self.assertEqual(sorted(self.p.sms_to()), sorted([phone, ADMIN_SMS]))
        self.assertEqual(sorted(m['to'] for m in self.p.mail), sorted([mail, ADMIN_MAIL]))
        ev = self.last()
        for n in ev.notifications.all():
            self.assertEqual(n.status, 'submitted', n.reason)
            self.assert_clean(n.message)
            self.assertIn(ev.reference, n.message)

    # ── financial operations through the public API ─────────────────────────
    def advance(self, amount=5000, **kw):
        return self.post(f'/drivers/{self.driver.pk}/advances', {'amount': amount, 'date': DAY}, **kw)

    def fuel(self, amount=2500, direction=None):
        body = {'amount': amount, 'date': DAY, 'vehicle_id': self.vehicle.pk}
        if direction:
            body['direction'] = direction
        return self.post(f'/drivers/{self.driver.pk}/fuel-gas', body)

    def salary(self, **kw):
        body = {'salary_month': '2026-11', 'payment_date': DAY}
        body.update(kw)
        return self.post(f'/drivers/{self.driver.pk}/salary-payments', body)

    def invoice(self, amount=30000):
        r = self.post('/tasin-invoices', {'client_id': self.client_p.pk, 'issue_date': DAY, 'due_date': '2026-12-05',
                                          'custom_items': [{'description': 'Monthly service', 'quantity': 1, 'unit_price': amount}]})
        return r.json()['id']

    def pay_invoice(self, inv, amount):
        return self.post(f'/tasin-invoices/{inv}/payments', {'date': DAY, 'amount': amount, 'payment_method': 'Cash'})

    def maintenance(self, cost=8500):
        return self.post('/tasin-maintenance', {'vehicle_reg': self.vehicle.registration, 'garage_name': self.garage.name, 'date': DAY,
                                                'problem_description': 'Oil', 'service_type': 'Oil Change', 'labour_cost': cost}).json()


# ── driver ───────────────────────────────────────────────────────────────────
class DriverEventTests(Base):
    def test_full_salary_payment(self):
        self.salary()
        self.assert_four(DRV, 'karim@example.test')
        ev = self.last()
        self.assertEqual((ev.kind, ev.direction, ev.amount, ev.period, ev.balance), ('driver_salary', 'paid', D('18000'), 'Nov 2026', D('0')))
        self.assertEqual(ev.reference, AccountTransaction.objects.get(category='Driver Salary').transaction_id)
        msg = self.party_sms().message
        self.assertEqual(msg, f'Tasin Enterprise: Salary BDT 18,000.00 paid to you for Nov 2026. Remaining salary due BDT 0.00. 20 Nov 2026. Ref: {ev.reference}.')
        admin = self.rows()[('admin', 'sms')].message
        self.assertEqual(admin, f'Tasin Enterprise: Salary payment. Driver: Karim Mia (DEMO). Paid: BDT 18,000.00. 20 Nov 2026. Ref: {ev.reference}.')

    def test_partial_salary_with_advance_and_fuel_is_one_combined_breakdown(self):
        self.advance(3000); self.fuel(1000); self.reset()
        before = Ev.objects.count()
        self.salary(advance_adjustment=3000, fuel_gas_settlement=1000, fuel_gas_mode='salary_deduction', amount_paid=10000)
        self.assertEqual(Ev.objects.count(), before + 1)           # one business payment, many ledger rows
        ev = self.last()
        self.assertEqual((ev.amount, ev.balance), (D('10000'), D('4000')))
        self.assertEqual(len(self.p.sms), 2)
        msg = self.party_sms().message
        self.assertIn('Salary BDT 10,000.00 paid to you for Nov 2026. Deducted BDT 4,000.00. Remaining salary due BDT 4,000.00.', msg)
        mail = next(m for m in self.p.mail if m['to'] == 'karim@example.test')
        for piece in ('Salary paid', 'Advance deducted (no cash)', 'Fuel/Gas deducted (no cash)', 'Total: BDT 10,000.00', ev.reference, 'Accounts contact: 01800000001'):
            self.assertIn(piece, mail['html'])
        cash = AccountTransaction.objects.filter(organization=self.org, category='Driver Salary')
        self.assertEqual(sum(t.amount for t in cash), ev.amount)    # reconciles with the books

    def test_advance_and_advance_recovery_only(self):
        self.advance(5000)
        self.assert_four(DRV, 'karim@example.test')
        self.assertIn('Advance BDT 5,000.00 paid to you.', self.party_sms().message)
        self.assertEqual(self.last().balance, D('5000'))
        self.categories(noncash=True); self.reset()
        self.salary(advance_adjustment=5000, amount_paid=0)          # recovery without cash
        ev = self.last()
        self.assertEqual((ev.direction, ev.kind), ('noncash', 'driver_salary_settlement'))
        self.assertIn('No money was transferred', self.party_sms().message)
        self.assertNotIn(' paid', self.party_sms().message)

    def test_petrol_gas_money_paid(self):
        self.fuel(2500)
        self.assert_four(DRV, 'karim@example.test')
        self.assertIn('Fuel/gas BDT 2,500.00 paid to you. Vehicle: DHAKA METRO GA 11-2233.', self.party_sms().message)

    def test_driver_paid_fuel_himself_is_only_a_payable_and_can_be_disabled(self):
        self.categories(noncash=False)
        self.fuel(900, direction='company_owes')
        ev = self.last()
        self.assertEqual(ev.direction, 'noncash')
        self.assertEqual({n.status for n in ev.notifications.all()}, {'skipped'})
        self.assertIn('Non-cash posting notifications are switched off', self.party_sms().reason)
        self.assertEqual((self.p.sms, self.p.mail), ([], []))
        self.categories(noncash=True)
        self.fuel(950, direction='company_owes')
        self.assertIn('Fuel/Gas reimbursement recorded: BDT 950.00. No money was transferred. Reimbursement due to you BDT 1,850.00.', self.party_sms().message)

    def test_ad_hoc_payout(self):
        self.post(f'/tasin-drivers/{self.driver.pk}/payments', {'amount': 4000, 'date': DAY})
        self.assert_four(DRV, 'karim@example.test')
        self.assertIn('BDT 4,000.00 paid to you. Remaining salary due BDT 14,000.00.', self.party_sms().message)

    def test_salary_reversal_is_a_correction_not_a_payment(self):
        sid = self.salary().json()
        original = self.last()
        self.reset()
        pk = fin.SalaryPayment.objects.get(organization=self.org).pk
        self.post(f'/salary-payments/{pk}/reverse', {'reason': 'wrong month'})
        ev = self.last()
        self.assertEqual((ev.direction, ev.original_id, ev.original_reference), ('reversed', original.pk, original.reference))
        self.assertNotEqual(ev.reference, original.reference)
        msg = self.party_sms().message
        self.assertIn(f'Transaction {original.reference} for BDT 18,000.00 has been reversed.', msg)
        self.assertNotIn(' paid', msg)
        self.assertEqual(len(self.p.sms), 2)

    def test_advance_reversal(self):
        self.advance(1000)
        entry = PartyLedgerEntry.objects.get(organization=self.org, account='driver_advance')
        original = self.last(); self.reset()
        self.post(f'/ledger-entries/{entry.pk}/reverse', {'reason': 'mistake'})
        self.assertEqual(self.last().original_id, original.pk)
        self.assertIn('has been reversed', self.party_sms().message)

    def test_custom_driver_expense_is_admin_only_because_payee_is_typed_text(self):
        self.post('/transactions/custom', {'transaction_type': 'Expense', 'title': 'Driver allowance', 'amount': 500, 'date': DAY, 'related_party': self.driver.name})
        ev = self.last()
        self.assertIn('No linked party record', self.party_sms(ev).reason)
        self.assertEqual(self.rows(ev)[('party', 'email')].status, 'skipped')
        self.assertEqual(self.p.sms_to(), [ADMIN_SMS])
        self.assertIn('Custom debit: Driver allowance. Payee: Karim Mia (DEMO). Expense paid: BDT 500.00.', self.rows()[('admin', 'sms')].message)


# ── owner ────────────────────────────────────────────────────────────────────
class OwnerEventTests(Base):
    def charge(self, amount=75000):
        self.post(f'/owners/{self.owner.pk}/charges', {'amount': amount, 'date': DAY, 'description': 'Rent top-up (DEMO)'})

    def test_charge_and_rent_accrual_never_claim_a_payment(self):
        self.categories(noncash=False)
        self.charge()
        ev = self.last()
        self.assertEqual((ev.direction, ev.kind), ('noncash', 'owner_charge'))
        self.assertEqual((self.p.sms, self.p.mail), ([], []))
        from ..models import VehicleDetail
        VehicleDetail.objects.update_or_create(vehicle=self.vehicle, defaults={'monthly_rent': D('40000')})
        self.reset()
        self.post('/rent-accruals', {'period': '2026-11'})
        ev = self.last()
        self.assertEqual((ev.kind, ev.direction, ev.amount, ev.period), ('rent_accrual', 'noncash', D('40000'), 'Nov 2026'))
        self.assertEqual({n.status for n in ev.notifications.all()}, {'skipped'})
        self.assertEqual((self.p.sms, self.p.mail), ([], []))
        accrual = ev.event_key.split(':')[1]
        self.categories(noncash=True)
        self.post(f'/rent-accruals/{accrual}/reverse', {'reason': 'wrong'})
        self.assertEqual(self.last().original_reference, ev.reference)
        self.assertIn('has been reversed', self.party_sms().message)
        self.categories(noncash=True); self.charge(1200)
        self.assertIn('No money was transferred', self.party_sms().message)

    def test_partial_and_full_owner_payment(self):
        self.charge(); self.reset()
        self.post(f'/tasin-owners/{self.owner.pk}/payments', {'amount': 50000, 'date': DAY})
        self.assert_four(OWN, 'owner@example.test')
        ev = self.last()
        self.assertEqual(self.party_sms().message, f'Tasin Enterprise: Owner payment: BDT 50,000.00 paid to you. Remaining payable BDT 25,000.00. 20 Nov 2026. Ref: {ev.reference}.')
        self.reset()
        self.post(f'/owners/{self.owner.pk}/ledger-payments', {'amount': 25000, 'date': DAY})
        self.assert_four(OWN, 'owner@example.test')
        self.assertEqual(self.last().balance, D('0'))

    def test_vehicle_payment_to_owner(self):
        self.post(f'/vehicles/{self.vehicle.pk}/payments', {'direction': 'make', 'amount': 700, 'date': DAY, 'party_id': self.owner.pk, 'reference': 'VP-1'})
        self.assert_four(OWN, 'owner@example.test')

    def test_overpayment_fails_and_sends_nothing(self):
        before = Ev.objects.count()
        self.post(f'/tasin-owners/{self.owner.pk}/payments', {'amount': 10, 'date': DAY}, status=422)
        self.assertEqual((Ev.objects.count(), N.objects.count(), self.p.sms), (before, 0, []))


# ── client ───────────────────────────────────────────────────────────────────
class ClientEventTests(Base):
    def test_unpaid_invoice_is_not_a_payment(self):
        self.categories(noncash=False)
        self.invoice()
        ev = self.last()
        self.assertEqual((ev.kind, ev.direction), ('invoice_raised', 'noncash'))
        self.assertEqual((self.p.sms, self.p.mail), ([], []))

    def test_partial_then_full_invoice_payment_with_remaining_due(self):
        inv = self.invoice(30000); self.reset()
        self.pay_invoice(inv, 20000)
        self.assert_four(CLI, 'billing@example.test')
        ev = self.last()
        number = ev.invoice_number
        self.assertEqual(self.party_sms().message,
                         f'Tasin Enterprise: Payment received from you: BDT 20,000.00 for invoice {number}. Remaining due BDT 10,000.00. 20 Nov 2026. Ref: {ev.reference}.')
        self.assertIn('Received: BDT 20,000.00', self.rows()[('admin', 'sms')].message)
        self.reset(); self.pay_invoice(inv, 10000)
        self.assertEqual(self.last().balance, D('0'))
        self.assertEqual(len(self.p.sms), 2)

    def test_due_collection_without_invoice(self):
        self.invoice(5000); self.reset()
        self.post(f'/tasin-clients/{self.client_p.pk}/collections', {'amount': 2000, 'date': DAY})
        self.assert_four(CLI, 'billing@example.test')
        self.assertIn('Payment received from you: BDT 2,000.00. Remaining due BDT 3,000.00.', self.party_sms().message)

    def test_money_paid_to_a_client_is_described_as_paid_to_you(self):
        self.post(f'/vehicles/{self.vehicle.pk}/payments', {'direction': 'make', 'amount': 800, 'date': DAY, 'party_id': self.client_p.pk, 'reference': 'RF-1'})
        msg = self.party_sms().message
        self.assertIn('BDT 800.00 paid to you.', msg)
        self.assertNotIn('received', msg)


# ── garage, expenses, internal ───────────────────────────────────────────────
class OtherEventTests(Base):
    def test_bill_is_noncash_then_payment_and_reversal(self):
        self.categories(noncash=False)
        self.maintenance(8500)
        self.assertEqual((self.last().kind, self.last().direction), ('garage_bill', 'noncash'))
        self.assertEqual(self.p.sms, [])
        self.post(f'/tasin-garages/{self.garage.pk}/payments', {'amount': 3000, 'date': DAY})
        self.assert_four(GRG, 'garage@example.test')
        self.assertIn('BDT 3,000.00 paid to you. Remaining payable BDT 5,500.00.', self.party_sms().message)
        original = self.last(); self.reset()
        entry = GarageLedgerEntry.objects.get(organization=self.org, entry_type='payment')
        self.post(f'/garage-payments/{entry.pk}/reverse', {'reason': 'x'})
        self.assertEqual(self.last().original_id, original.pk)
        self.assertEqual(len(self.p.sms), 2)

    def test_garage_without_contact_still_alerts_admin(self):
        self.maintenance(); self.reset(); Garage.objects.filter(pk=self.garage.pk).update(mobile='', email='')
        self.post(f'/tasin-garages/{self.garage.pk}/payments', {'amount': 100, 'date': DAY})
        r = self.rows()
        self.assertEqual((r[('party', 'sms')].status, r[('party', 'email')].status), ('skipped', 'skipped'))
        self.assertEqual(self.p.sms_to(), [ADMIN_SMS])

    def test_expense_on_a_vehicle_never_notifies_its_driver(self):
        self.post('/tasin-expenses', {'date': DAY, 'category': 'Petrol', 'title': 'Fuel', 'amount': 1500, 'vehicle_reg': self.vehicle.registration, 'paid_to': 'Pump'})
        ev = self.last()
        self.assertIn('No linked party record', self.party_sms(ev).reason)
        self.assertEqual(self.rows(ev)[('party', 'email')].status, 'skipped')
        self.assertIn('fuel', ev.flags)
        self.assertEqual(self.p.sms_to(), [ADMIN_SMS])
        self.categories(fuel=False); self.reset()
        self.post('/tasin-expenses', {'date': DAY, 'category': 'Gas', 'title': 'CNG', 'amount': 300})
        self.assertEqual(self.p.sms, [])
        self.assertIn('Fuel and gas', self.rows()[('admin', 'sms')].reason)

    def test_internal_transfer_only_alerts_admin(self):
        bank = FinancialAccount.objects.create(organization=self.org, account_id='ACC-002', name='Bank', account_type='Bank', opening_balance=0, current_balance=0)
        self.post('/tasin-accounts/transfer', {'from_account_id': self.cash.pk, 'to_account_id': bank.pk, 'amount': 100})
        self.assertEqual(self.last().direction, 'transfer')
        self.assertEqual(self.p.sms_to(), [ADMIN_SMS])
        self.assertEqual([m['to'] for m in self.p.mail], [ADMIN_MAIL])

    def test_opening_balances_and_duties_and_reports_send_nothing(self):
        self.post(f'/parties/{self.owner.pk}/opening-balance', {'balance_type': 'payable', 'amount': 999, 'date': DAY})
        for date_, driver in (('2026-12-01', self.driver), ('2026-12-02', None)):
            pk = self.post('/tasin-duties', {'date': date_, 'client_id': str(self.client_p.pk), 'client_name': 'x', 'vehicle_id': str(self.vehicle.pk),
                                             'vehicle_reg': self.vehicle.registration, 'driver_id': str(driver.pk) if driver else '', 'driver_name': 'd',
                                             'pickup_location': 'a', 'destination': 'b', 'start_time': '09:00'}).json()['id']
        other = self.party('driver', 'Second (DEMO)', '01711000055', '')
        self.api('put', f'/tasin-duties/{pk}', {'date': '2026-12-02', 'client_name': 'x', 'vehicle_reg': self.vehicle.registration, 'driver_id': str(other.pk),
                                               'driver_name': 'd', 'pickup_location': 'a', 'destination': 'b', 'start_time': '09:00'})
        for path in ('/tasin-duties', f'/drivers/{self.driver.pk}/finance', '/daily-report?date_val=2026-11-20', '/tasin-transactions'):
            self.api('get', path, status=None)
        self.assertEqual((Ev.objects.count(), N.objects.count(), SmsLog.objects.count(), self.p.sms, self.p.mail), (0, 0, 0, [], []))


class GarageBillChangeTests(Base):
    def test_bill_adjustment_and_cancellation_are_noncash(self):
        self.categories(noncash=True)
        m = self.maintenance(1000)
        self.assertIn('Garage bill recorded: BDT 1,000.00. No money was transferred. Remaining payable BDT 1,000.00.', self.party_sms().message)
        self.api('put', f"/tasin-maintenance/{m['id']}", {'vehicle_reg': self.vehicle.registration, 'garage_name': self.garage.name, 'date': DAY,
                 'problem_description': 'Oil', 'service_type': 'Oil Change', 'labour_cost': 1500})
        self.assertEqual((self.last().kind, self.last().amount), ('garage_adjustment', D('500')))
        self.api('delete', f"/tasin-maintenance/{m['id']}")
        self.assertEqual((self.last().kind, self.last().direction), ('garage_cancel', 'noncash'))
        self.assertNotIn(' paid to you', self.party_sms().message)


# ── combined payment ─────────────────────────────────────────────────────────
class CombinedPaymentTests(Base):
    def batch(self, items, key='BATCH-1', status=200, role='driver', party=None):
        return self.post('/payment-batches', {'role': role, 'party_id': (party or self.driver).pk, 'date': DAY, 'items': items}, status=status, **{'Idempotency-Key': key})

    ITEMS = [{'type': 'salary_payout', 'amount': '18000'}, {'type': 'fuel_gas', 'amount': '2500', 'label': 'Petrol'},
             {'type': 'advance', 'amount': '1000'}, {'type': 'other_expense', 'amount': '500', 'label': 'Allowance'}]

    def test_one_message_per_recipient_with_exact_breakdown_and_total(self):
        r = self.batch(self.ITEMS).json()
        self.assertEqual((r['total'], r['replayed']), ('22000.00', False))
        self.assertEqual(Ev.objects.count(), 1)
        self.assert_four(DRV, 'karim@example.test')
        ev = self.last()
        self.assertEqual((ev.kind, ev.amount, ev.reference), ('combined', D('22000'), r['reference']))
        self.assertEqual(self.party_sms().message,
                         f'Tasin Enterprise: BDT 22,000.00 paid. Salary 18,000.00; Petrol 2,500.00; Advance 1,000.00; Allowance 500.00. 20 Nov 2026. Ref: {ev.reference}.')
        self.assertIn('Salary 18,000.00; Petrol 2,500.00; Advance 1,000.00; Allowance 500.00', self.rows()[('admin', 'sms')].message)
        mail = next(m for m in self.p.mail if m['to'] == 'karim@example.test')
        for piece in ('Salary', 'Petrol', 'Allowance', 'Total: BDT 22,000.00'):
            self.assertIn(piece, mail['html'])
        cash_out = sum(t.amount for t in AccountTransaction.objects.filter(organization=self.org, transaction_type='Expense'))
        self.assertEqual(cash_out, D('22000'))                       # reconciles exactly with the accounts

    def test_repeating_the_request_posts_and_sends_nothing_twice(self):
        self.batch(self.ITEMS)
        counts = (AccountTransaction.objects.count(), PartyLedgerEntry.objects.count(), N.objects.count(), len(self.p.sms))
        r = self.batch(self.ITEMS).json()
        self.assertTrue(r['replayed'])
        self.assertEqual(counts, (AccountTransaction.objects.count(), PartyLedgerEntry.objects.count(), N.objects.count(), len(self.p.sms)))
        self.batch(self.ITEMS[:2], status=409)                        # same key, different payment

    def test_all_or_nothing(self):
        before = (AccountTransaction.objects.count(), PartyLedgerEntry.objects.count())
        self.batch([{'type': 'advance', 'amount': '10'}, {'type': 'salary_payout', 'amount': '999999'}], status=422)
        self.assertEqual((AccountTransaction.objects.count(), PartyLedgerEntry.objects.count(), Ev.objects.count(), self.p.sms), (*before, 0, []))

    def test_owner_combined_and_privacy(self):
        fin.owner_charge(self.org, self.owner.pk, self.admin, D('9000'), DAY and timezone.localdate(), 'due')
        self.reset()
        self.batch([{'type': 'owner_payment', 'amount': '9000'}, {'type': 'other_expense', 'amount': '100', 'label': 'Parking'}], role='owner', party=self.owner)
        self.assert_four(OWN, 'owner@example.test')
        blob = json.dumps(self.p.sms) + json.dumps([m['text'] for m in self.p.mail if m['to'] != ADMIN_MAIL])
        self.assertNotIn('Karim', blob)
        self.assertNotIn(DRV, self.p.sms_to())

    def test_invalid_batches(self):
        self.batch([{'type': 'advance', 'amount': '10'}], status=422)
        self.batch([{'type': 'owner_payment', 'amount': '10'}, {'type': 'advance', 'amount': '10'}], status=422)
        foreign = self.party('driver', 'Foreign', '01799999999', '', org=Organization.objects.create(name='Other'))
        self.batch(self.ITEMS, party=foreign, status=404)

    def test_unrelated_payments_are_never_grouped(self):
        self.advance(100); self.advance(100)
        self.assertEqual(Ev.objects.filter(kind='driver_advance').count(), 2)

    def test_reversing_one_item_links_to_the_combined_reference(self):
        self.batch(self.ITEMS)
        combined = self.last()
        entry = PartyLedgerEntry.objects.get(organization=self.org, account='driver_advance')
        self.post(f'/ledger-entries/{entry.pk}/reverse', {'reason': 'x'})
        self.assertEqual(self.last().original_reference, combined.reference)


# ── recipients and channels ──────────────────────────────────────────────────
class RecipientTests(Base):
    def test_missing_and_invalid_contacts_never_block_or_fall_back(self):
        for phone, email, why in (('', 'k@example.test', 'No phone number'), ('12345', 'k@example.test', 'not a valid Bangladesh')):
            Party.objects.filter(pk=self.driver.pk).update(phone=phone, email=email)
            self.reset(); self.advance(10)
            r = self.rows()
            self.assertEqual(r[('party', 'sms')].status, 'skipped'); self.assertIn(why, r[('party', 'sms')].reason)
            self.assertEqual(r[('party', 'email')].status, 'submitted')
            self.assertEqual(self.p.sms_to(), [ADMIN_SMS])
        for email, why in (('', 'No email address'), ('not-an-email', 'not valid')):
            Party.objects.filter(pk=self.driver.pk).update(phone='01711000001', email=email)
            self.reset(); self.advance(10)
            r = self.rows()
            self.assertEqual((r[('party', 'sms')].status, r[('party', 'email')].status), ('submitted', 'skipped'))
            self.assertIn(why, r[('party', 'email')].reason)
            self.assertEqual([m['to'] for m in self.p.mail], [ADMIN_MAIL])

    def test_explicit_opt_out_is_respected(self):
        Party.objects.filter(pk=self.driver.pk).update(consent_sms=False, consent_email=True, consent_updated_at=timezone.now())
        self.advance(10)
        self.assertIn('opted out', self.party_sms().reason)

    def test_shared_address_receives_one_copy_per_role(self):
        NotifySettings.objects.filter(organization=self.org).update(admin_phone=DRV, admin_email=self.driver.email)
        self.advance(10)
        self.assertEqual(self.p.sms_to(), [DRV, DRV])
        self.assertEqual([m['to'] for m in self.p.mail], [self.driver.email] * 2)
        self.assertNotEqual(self.p.sms[0]['msg'], self.p.sms[1]['msg'])
        self.assertEqual(self.last().notifications.count(), 4)

    def test_channel_and_role_controls(self):
        self.api('put', '/tasin-settings/notify', {'channels': {'driver': {'sms': False}, 'admin': {'email': False}}})
        self.advance(10)
        self.assertEqual(self.p.sms_to(), [ADMIN_SMS])
        self.assertEqual([m['to'] for m in self.p.mail], ['karim@example.test'])

    def test_each_party_sees_only_their_own_data(self):
        self.advance(777)
        for m in self.p.mail:
            self.assertNotIn('Rahim Traders', m['html']); self.assertNotIn('Abdul Owner', m['html'])

    def test_cross_organization_party_is_refused_by_the_engine(self):
        foreign = self.party('driver', 'Foreign', '01799999999', '', org=Organization.objects.create(name='Other'))
        with self.assertLogs('rentals.services.finnotify', level='ERROR'):
            self.assertIsNone(finnotify.emit(self.org, key='x:1', kind='k', module='m', title='t', direction='paid', amount=1, role='driver', party=foreign))
        self.assertEqual((Ev.objects.count(), self.p.sms), (0, []))


# ── modes, test budget, providers, reliability ───────────────────────────────
class TestModeTests(Base):
    MODE = 'test'

    def used(self):
        return SmsConfig.objects.get(organization=self.org).requests_used

    def test_everything_is_redirected_and_labelled(self):
        self.advance(100)
        self.assertEqual(self.p.sms_to(), [TEST_SMS, TEST_SMS])
        self.assertEqual({m['to'] for m in self.p.mail}, {TEST_MAIL})
        for n in self.last().notifications.all():
            self.assertTrue(n.message.startswith('[TEST] '), n.message)
            self.assertIn(n.destination, (TEST_SMS, TEST_MAIL))
        self.assertTrue(all(m['subject'].startswith('[TEST] ') and 'TEST NOTIFICATION' in m['html'] for m in self.p.mail))
        self.assertEqual((self.party_sms().intended, self.used()), (DRV, 2))

    def test_six_request_limit_is_shared_counted_and_never_reset(self):
        SmsConfig.objects.filter(organization=self.org).update(requests_used=5)
        self.advance(100)
        self.assertEqual((len(self.p.sms), self.used()), (1, 6))
        self.assertEqual(sorted(n.status for n in self.last().notifications.filter(channel='sms')), ['skipped', 'submitted'])
        self.assertEqual(len(self.p.mail), 2)                        # email is independent of the SMS budget
        self.reset(); self.advance(100)
        self.assertEqual((self.p.sms, self.used()), ([], 6))
        self.assertIn('limit', self.party_sms().reason)
        self.api('put', '/tasin-settings/sms', {'mode': 'disabled'}); self.api('put', '/tasin-settings/sms', {'mode': 'test'})
        self.assertEqual(self.used(), 6)

    def test_no_test_destination_means_nothing_goes_to_real_contacts(self):
        SmsConfig.objects.filter(organization=self.org).update(test_recipient='')
        NotifySettings.objects.filter(organization=self.org).update(test_email='')
        self.advance(100)
        self.assertEqual((self.p.sms, self.p.mail), ([], []))

    def test_mode_change_before_sending_cancels_instead_of_redirecting(self):
        with override_settings(NOTICE_DELIVERY='off'):
            self.advance(100)
        cfg = sms_alpha.get_config(self.org)
        cfg.mode, cfg.live_confirmed_at = 'live', timezone.now(); cfg.save()
        finnotify.process_pending()
        self.assertEqual({n.status for n in N.objects.all()}, {'cancelled'})
        self.assertEqual((self.p.sms, self.p.mail), ([], []))


class DisabledAndLiveTests(Base):
    def test_disabled_mode_records_but_sends_nothing_and_never_replays(self):
        cfg = sms_alpha.get_config(self.org); cfg.mode = 'disabled'; cfg.save()
        self.advance(100)
        self.assertEqual({n.status for n in self.last().notifications.all()}, {'skipped'})
        cfg.mode = 'test'; cfg.save()
        self.assertEqual(finnotify.process_pending(), 0)
        self.assertEqual((self.p.sms, self.p.mail), ([], []))

    def test_fresh_organization_is_disabled(self):
        self.assertEqual(sms_alpha.effective_mode_for_notify(sms_alpha.get_config(Organization.objects.create(name='New'))), 'disabled')

    def test_live_without_server_unlock_sends_nothing(self):
        with override_settings(SMS_LIVE_ALLOWED=False):
            self.advance(100)
        self.assertEqual((self.p.sms, self.p.mail), ([], []))

    def test_live_activation_needs_server_flag_phrase_and_super_admin_and_is_audited(self):
        from ..models import AuditEvent
        self.api('put', '/tasin-settings/sms', {'mode': 'test'})
        with override_settings(SMS_LIVE_ALLOWED=False):
            self.api('put', '/tasin-settings/sms', {'mode': 'live', 'confirm_live': sms_alpha.LIVE_PHRASE}, status=403)
        self.api('put', '/tasin-settings/sms', {'mode': 'live', 'confirm_live': 'yes'}, status=422)
        u = User.objects.create_user('plain', password='x'); Membership.objects.create(organization=self.org, user=u, role='admin')
        c = Client(); c.force_login(u)
        self.api('put', '/tasin-settings/sms', {'mode': 'live', 'confirm_live': sms_alpha.LIVE_PHRASE}, status=403, client=c)
        self.api('put', '/tasin-settings/sms', {'mode': 'live', 'confirm_live': sms_alpha.LIVE_PHRASE})
        self.assertTrue(AuditEvent.objects.filter(organization=self.org, action='notify.live.activate').exists())

    def test_live_delivery_has_no_application_quota(self):
        NotifySettings.objects.filter(organization=self.org).update(live_daily_limit=1, live_monthly_limit=2)
        for _ in range(4):
            self.advance(10)
        self.assertEqual(len(self.p.sms), 8)
        self.assertEqual(len(self.p.mail), 8)

    def test_masking_required_never_falls_back_to_non_masking(self):
        NotifySettings.objects.filter(organization=self.org).update(masking_required=True)
        self.api('put', '/tasin-settings/sms', {'sender_id': 'TASIN'})
        self.advance(10)
        self.assertEqual(self.p.sms, [])
        self.assertIn('Masking is required', self.party_sms().reason)
        self.assertEqual(len(self.p.mail), 2)
        self.api('put', '/tasin-settings/notify', {'sender_id_approved': True})
        self.advance(10)
        self.assertEqual({s['sender_id'] for s in self.p.sms}, {'TASIN'})
        self.api('put', '/tasin-settings/sms', {'sender_id': 'OTHER'})
        self.assertFalse(NotifySettings.objects.get(organization=self.org).sender_id_approved)

    def test_sms_failure_does_not_stop_email_or_the_payment(self):
        self.p.sms_reply = (200, {'error': 417, 'msg': 'Insufficient balance'}, '{"error":417}', '')
        self.advance(100)
        r = self.rows()
        self.assertEqual((r[('party', 'sms')].status, r[('party', 'email')].status), ('failed', 'submitted'))
        self.assertIn('Insufficient balance', r[('party', 'sms')].reason)
        self.assertEqual(PartyLedgerEntry.objects.filter(account='driver_advance').count(), 1)
        self.assertEqual(len(self.p.sms), 2)                          # no automatic retry

    def test_unapproved_sender_id_error_is_recorded(self):
        self.p.sms_reply = (200, {'error': 413, 'msg': 'Invalid Sender ID'}, '{"error":413}', '')
        self.advance(100)
        self.assertIn('Invalid Sender ID', self.party_sms().reason)

    def test_email_failure_does_not_stop_sms(self):
        self.p.mail_reply = EmailResult(False, 'resend', error='Resend rejected the email (HTTP 403): domain not verified')
        self.advance(100)
        r = self.rows()
        self.assertEqual((r[('party', 'sms')].status, r[('party', 'email')].status), ('submitted', 'failed'))

    def test_email_accepted_is_not_delivered(self):
        self.advance(100)
        row = self.rows()[('party', 'email')]
        self.assertEqual((row.status, row.delivered_at), ('submitted', None))

    def test_timeout_is_unknown_and_cannot_be_retried(self):
        self.p.sms_reply = (None, None, '', 'Could not reach Alpha SMS: timed out')
        self.p.mail_reply = EmailResult(False, 'resend', error='Could not reach Resend: timed out')
        self.advance(100)
        rows = list(self.last().notifications.all())
        self.assertEqual({n.status for n in rows}, {'unknown'})
        self.api('post', f'/tasin-settings/notify/history/{rows[0].pk}/retry', status=409)
        self.assertEqual(finnotify.process_pending(), 0)
        self.assertEqual(len(self.p.sms), 2)

    def test_manual_retry_only_after_a_definite_refusal_and_only_once(self):
        self.p.sms_reply = (200, {'error': 417, 'msg': 'Insufficient balance'}, '{}', '')
        self.advance(100)
        row = self.party_sms()
        self.p.sms_reply = None; self.reset()
        self.api('post', f'/tasin-settings/notify/history/{row.pk}/retry')
        self.api('post', f'/tasin-settings/notify/history/{row.pk}/retry', status=409)
        self.assertEqual(self.p.sms_to(), [DRV])
        row.refresh_from_db()
        self.assertEqual((row.status, row.attempts), ('submitted', 2))

    def test_delivery_check(self):
        self.advance(100)
        row = self.party_sms()
        j = self.api('post', f'/tasin-settings/notify/history/{row.pk}/check').json()
        self.assertEqual((j['status'], bool(j['deliveredAt'])), ('delivered', True))

    def test_rollback_leaves_no_event_and_sends_nothing(self):
        with self.captureOnCommitCallbacks(execute=True):
            try:
                with transaction.atomic():
                    fin.issue_advance(self.org, self.driver, self.admin, D('50'), timezone.localdate())
                    raise RuntimeError('boom after posting')
            except RuntimeError:
                pass
        self.assertEqual((Ev.objects.count(), N.objects.count(), self.p.sms, self.p.mail), (0, 0, [], []))

    def test_engine_bug_never_blocks_the_payment(self):
        with mock.patch.object(finnotify, '_plan', side_effect=RuntimeError('template bug')), self.assertLogs('rentals.services.finnotify', level='ERROR'):
            self.advance(100)
        self.assertEqual(PartyLedgerEntry.objects.filter(account='driver_advance').count(), 1)
        self.assertEqual((Ev.objects.count(), self.p.sms), (0, []))

    def test_rows_survive_a_restart_and_the_worker_sends_them_once(self):
        with override_settings(NOTICE_DELIVERY='off'):                # the process "dies" before sending
            self.advance(100)
        self.assertEqual(N.objects.filter(status='pending').count(), 4)
        from django.core.management import call_command
        call_command('process_notifications', stdout=mock.Mock())
        call_command('process_notifications', stdout=mock.Mock())      # a second worker / restart
        self.assertEqual((len(self.p.sms), len(self.p.mail)), (2, 2))

    def test_crash_during_sending(self):
        with override_settings(NOTICE_DELIVERY='off'):
            self.advance(100)
        a, b = list(N.objects.filter(channel='sms'))
        old = timezone.now() - timedelta(minutes=10)
        N.objects.filter(pk=a.pk).update(status='processing', claimed_at=old)                          # died before calling the provider
        N.objects.filter(pk=b.pk).update(status='processing', claimed_at=old, provider_called_at=old)  # died after
        finnotify.process_pending()
        a.refresh_from_db(); b.refresh_from_db()
        self.assertEqual((a.status, b.status), ('submitted', 'unknown'))
        self.assertEqual(len(self.p.sms), 1)

    def test_one_claim_per_row(self):
        with override_settings(NOTICE_DELIVERY='off'):
            self.advance(100)
        pk = N.objects.filter(channel='sms').first().pk
        self.assertIsNotNone(finnotify.claim(pk)); self.assertIsNone(finnotify.claim(pk))
        self.assertIsNone(finnotify.process_one(pk))

    def test_replayed_request_creates_one_event(self):
        body = {'amount': 100, 'date': DAY}
        for _ in range(3):
            self.post(f'/drivers/{self.driver.pk}/advances', body, **{'Idempotency-Key': 'ADV-KEY-1'})
        self.assertEqual((Ev.objects.count(), len(self.p.sms), len(self.p.mail)), (1, 2, 2))

    def test_notifications_do_not_change_any_financial_record(self):
        def scenario(mode):
            sid = transaction.savepoint()
            cfg = sms_alpha.get_config(self.org); cfg.mode = mode; cfg.save()
            self.advance(3000); self.fuel(1000)
            self.salary(advance_adjustment=3000, fuel_gas_settlement=1000, fuel_gas_mode='salary_deduction')
            inv = self.invoice(5000); self.pay_invoice(inv, 2000)
            self.maintenance(800); self.post(f'/tasin-garages/{self.garage.pk}/payments', {'amount': 300, 'date': DAY})
            snap = (sorted(PartyLedgerEntry.objects.values_list('account', 'entry_type', 'delta')),
                    sorted(AccountTransaction.objects.values_list('transaction_type', 'category', 'amount')),
                    sorted(GarageLedgerEntry.objects.values_list('entry_type', 'delta')),
                    FinancialAccount.objects.get(pk=self.cash.pk).current_balance)
            transaction.savepoint_rollback(sid)
            return snap
        self.assertEqual(scenario('disabled'), scenario('live'))


# ── settings, templates, history, security ───────────────────────────────────
class SettingsAndSecurityTests(Base):
    def test_settings_validation(self):
        for body in ({'admin_phone': '123'}, {'test_email': 'x'}, {'driver_contact': '<b>'}, {'channels': {'ceo': {'sms': True}}},
                     {'categories': {'nope': True}}, {'email_sender_name': 'a<b>'}, {'live_daily_limit': -1}):
            self.api('put', '/tasin-settings/notify', body, status=422)
        j = self.api('put', '/tasin-settings/notify', {'admin_phone': '+880 1700-000100', 'driver_contact': '+880 1800-000009'}).json()
        self.assertEqual((j['adminPhone'], j['driverContact']), (ADMIN_SMS, '+880 1800-000009'))

    def test_templates_validation_version_and_use(self):
        path = '/tasin-settings/notify/templates/driver.advance'
        self.api('put', path, {'sms': 'Hi {party_name} {amount} {reference} {salary_secret}'}, status=422)
        self.api('put', path, {'sms': 'Advance {amount}'}, status=422)            # no reference
        j = self.api('put', path, {'sms': 'TASIN: প্রিয় {party_name}, অগ্রিম Tk {amount}। Ref {reference}[ ({period})]'}).json()
        self.assertEqual(j['version'], 1)
        pv = self.post(path + '/preview', {'sms': j['sms']}).json()
        self.assertEqual(pv['encoding'], 'Unicode')
        self.advance(100)
        row = self.party_sms()
        self.assertEqual((row.template_version, row.message), (1, f'TASIN: প্রিয় Karim Mia (DEMO), অগ্রিম Tk 100.00। Ref {self.last().reference}'))
        self.assertEqual(self.api('put', path, {'sms': ''}).json()['sms'], j['defaults']['sms'])
        self.assertIn('{{ 7*7 }}', sms_alpha.render('{{ 7*7 }}', {}))           # no expression is ever evaluated

    def test_email_html_is_escaped(self):
        Party.objects.filter(pk=self.driver.pk).update(name='<script>alert(1)</script>')
        self.advance(10)
        html = next(m['html'] for m in self.p.mail if m['to'] == 'karim@example.test')
        self.assertNotIn('<script>', html)

    def test_history_filters_and_pagination(self):
        self.advance(100); self.fuel(200)
        get = lambda q: self.api('get', '/tasin-settings/notify/history?' + q).json()
        self.assertEqual(get('')['total'], 8)
        self.assertEqual(get('channel=sms&role=driver')['total'], 2)
        self.assertEqual(get('type=driver_fuel')['total'], 4)
        self.assertEqual(get('module=drivers&status=submitted')['total'], 8)
        self.assertEqual(get('recipient=Karim')['total'], 4)
        self.assertEqual(get('mode=test')['total'], 0)
        self.assertEqual(get('date_from=2999-01-01')['total'], 0)
        ref = self.last().reference
        self.assertEqual(get(f'reference={ref}')['total'], 4)
        page = get('page_size=3&page=3')
        self.assertEqual((len(page['rows']), page['total']), (2, 8))

    def test_overview_uses_real_counts(self):
        self.advance(100)
        j = self.api('get', '/tasin-settings/notify/overview').json()
        self.assertEqual((j['today']['submitted'], j['today']['failed'], j['mode']), (4, 0, 'live'))
        self.assertGreaterEqual(j['estimatedSegments']['today'], 2)

    def test_payment_response_header_status_and_preview(self):
        r = self.advance(100)
        ids = r.headers['X-Financial-Events']
        s = self.api('get', f'/notify-status?ids={ids}').json()
        self.assertEqual(len(s[0]['notifications']), 4)
        self.assertNotIn(DRV, json.dumps(s))
        pv = self.api('get', f'/notify-preview?role=driver&party_id={self.driver.pk}').json()
        self.assertTrue(all(x['willSend'] for x in pv['rows']))
        self.assertNotIn(DRV, json.dumps(pv))
        self.assertNotIn('X-Financial-Events', self.api('get', '/tasin-transactions').headers)

    def test_no_secret_or_key_leaks(self):
        with self.assertLogs(level=logging.DEBUG) as cm:
            logging.getLogger('rentals').info('probe')
            self.advance(100)
            blob = ''.join(self.api('get', p).content.decode() for p in ('/tasin-settings/sms', '/tasin-settings/notify', '/tasin-settings/notify/history'))
        for secret in (KEY, 're_test'):
            self.assertNotIn(secret, blob)
            self.assertFalse(any(secret in line for line in cm.output))
            for n in N.objects.all():
                self.assertNotIn(secret, n.message + n.reason + n.provider_response + n.html)

    def test_roles_and_organization_isolation(self):
        self.advance(100)
        row = N.objects.first()
        paths = [('get', '/tasin-settings/notify'), ('get', '/tasin-settings/notify/history'), ('get', '/tasin-settings/notify/templates'),
                 ('get', '/tasin-settings/notify/overview')]
        writes = [('put', '/tasin-settings/notify', {'admin_phone': ''}), ('put', '/tasin-settings/notify/templates/driver.advance', {'sms': ''}),
                  ('put', '/tasin-settings/sms', {'mode': 'live'}), ('post', f'/tasin-settings/notify/history/{row.pk}/retry', {}),
                  ('post', '/tasin-settings/notify/email-test', {}), ('post', '/tasin-settings/notify/process', {})]
        staff = User.objects.create_user('staffer', password='x'); Membership.objects.create(organization=self.org, user=staff, role='staff')
        other = Organization.objects.create(name='Other')
        outsider = User.objects.create_user('outsider', password='x'); Membership.objects.create(organization=other, user=outsider, role='admin', is_super_admin=True)
        for user, allowed in ((staff, (403,)), (outsider, (403, 404))):
            c = Client(); c.force_login(user)
            for method, path in paths:
                self.assertIn(self.api(method, path, status=None, client=c).status_code, allowed, path)
            for method, path, body in writes:
                self.assertIn(self.api(method, path, body, status=None, client=c).status_code, allowed, path)
        c = Client(); c.force_login(outsider)
        with self.captureOnCommitCallbacks():
            r = c.get(f'/api/v1/orgs/{other.pk}/tasin-settings/notify/history')
        self.assertEqual(r.json()['total'], 0)
        self.assertEqual(c.post(f'/api/v1/orgs/{other.pk}/tasin-settings/notify/history/{row.pk}/check').status_code, 404)
        self.assertEqual(c.get(f'/api/v1/orgs/{other.pk}/notify-status?ids={row.event_id}').json(), [])
        self.assertEqual(c.get(f'/api/v1/orgs/{other.pk}/notify-preview?role=driver&party_id={self.driver.pk}').status_code, 404)
        sc = Client(); sc.force_login(staff)
        self.assertEqual(self.api('get', f'/notify-status?ids={row.event_id}', client=sc).json(), [])
        self.api('post', '/payment-batches', {'role': 'driver', 'party_id': self.driver.pk, 'date': DAY, 'items': [{'type': 'advance', 'amount': 1}, {'type': 'fuel_gas', 'amount': 1}]},
                 status=403, client=sc, **{'Idempotency-Key': 'S-1'})

    def test_connection_test_and_sms_transport(self):
        cfg = sms_alpha.get_config(self.org); cfg.mode, cfg.live_confirmed_at = 'test', None; cfg.save()
        self.post('/tasin-settings/sms/test', {})
        self.assertEqual((self.p.sms_to(), self.p.sms[0]['api_key']), ([TEST_SMS], KEY))
        self.assertNotIn('sender_id', self.p.sms[0])

    def test_number_formats(self):
        n = sms_alpha.normalize_number
        for raw in ('01711000001', '8801711000001', '+8801711000001', '+880 1711-000001', '008801711000001'):
            self.assertEqual(n(raw), DRV)
        for raw in ('', '1711000001', '0171100000', '+8801011000001', 'abc'):
            self.assertEqual(n(raw), '')

    def test_stored_api_key_is_encrypted(self):
        with override_settings(ALPHA_SMS_API_KEY=''):
            r = self.api('put', '/tasin-settings/sms', {'api_key': 'SECRET-DB-KEY-999'})
            cfg = SmsConfig.objects.get(organization=self.org)
            self.assertNotIn('SECRET-DB-KEY-999', cfg.api_key_enc + r.content.decode())
            self.assertEqual(sms_alpha.get_api_key(cfg), ('SECRET-DB-KEY-999', 'database'))


@override_settings(ALPHA_SMS_API_KEY=KEY, SMS_LIVE_ALLOWED=True)
class AgreementEngineHookTests(TestCase):
    """The older agreements engine (Billing / Settlements pages) posts through the same notification engine."""
    def setUp(self):
        from .base import build_worked_fixture
        self.f = build_worked_fixture()
        self.org = self.f['org']
        Party.objects.filter(pk=self.f['customer'].pk).update(phone='01711000003')
        cfg = sms_alpha.get_config(self.org)
        cfg.enabled, cfg.mode, cfg.live_confirmed_at = True, 'live', timezone.now()
        cfg.save()

    def test_agreement_payment_creates_one_event_and_no_duplicate_legacy_notice(self):
        from datetime import date
        from .. import services
        from ..models import NotificationOutbox
        before = NotificationOutbox.objects.count()
        with override_settings(NOTICE_DELIVERY='off'), self.captureOnCommitCallbacks(execute=True):
            services.record_payment(self.org, self.f['user'], {'kind': 'customer_payment', 'amount': D('70000'), 'reference': 'AGR-1', 'method': 'bank',
                                    'event_date': date(2026, 9, 20), 'allocations': [{'obligation_id': self.f['ob']['customer_rent'].pk, 'amount': D('70000')}]}, 'agr-key-1')
        ev = Ev.objects.get(organization=self.org, kind='agreement_payment')
        self.assertEqual((ev.direction, ev.amount, ev.role), ('received', D('70000'), 'client'))
        self.assertEqual(N.objects.filter(event=ev, audience='party', channel='sms').get().status, 'pending')
        self.assertEqual(NotificationOutbox.objects.count(), before)     # one message path only while the engine is on

    def test_agreement_expense_and_its_reversal(self):
        from datetime import date
        from .. import services
        exp = services.record_expense(self.org, self.f['user'], {'period_id': self.f['period'].pk, 'category': 'fuel', 'amount': D('500'), 'event_date': date(2026, 9, 10),
                                      'description': 'x', 'receipt_reference': 'R-1', 'paid_by': 'operator', 'responsible': 'owner', 'reference': 'R-1', 'offset_owner': False, 'override_reason': ''}, 'exp-key-1')
        if exp.state == 'posted':
            self.assertEqual(Ev.objects.filter(kind='agreement_expense').count(), 1)
            services.reverse_expense(self.org, self.f['user'], exp.pk, 'wrong')
            self.assertTrue(Ev.objects.filter(event_key=f'agrexp-rev:{exp.pk}').exists())
        else:
            self.fail(f'expense did not post: {exp.state}')


class ApprovedNumberRoutingTests(Base):
    """Test Mode, 'approved' routing: the number on the record receives the SMS, and only if it was approved."""
    MODE = 'test'

    def route(self, *numbers):
        SmsConfig.objects.filter(organization=self.org).update(test_routing='approved', approved_numbers=list(numbers))

    def test_approved_record_numbers_receive_and_counter_moves(self):
        self.route(DRV, ADMIN_SMS)
        self.advance()
        self.assertEqual(sorted(self.p.sms_to()), sorted([DRV, ADMIN_SMS]))
        self.assertNotIn(TEST_SMS, self.p.sms_to())
        self.assertTrue(all(s['msg'].startswith('[TEST] ') for s in self.p.sms))
        self.assertEqual(sms_alpha.get_config(self.org).requests_used, 2)

    def test_unapproved_party_number_gets_nothing_and_is_not_redirected(self):
        self.route(ADMIN_SMS)
        self.advance()
        self.assertEqual(self.p.sms_to(), [ADMIN_SMS])
        row = self.party_sms()
        self.assertEqual(row.status, 'skipped')
        self.assertIn('not on the approved test numbers list', row.reason)
        self.assertNotIn(DRV, row.reason)
        self.assertEqual(sms_alpha.get_config(self.org).requests_used, 1)

    def test_empty_list_sends_nothing(self):
        self.route()
        self.advance()
        self.assertEqual(self.p.sms, [])
        self.assertEqual(sms_alpha.get_config(self.org).requests_used, 0)

    def test_limit_still_applies(self):
        self.route(DRV, ADMIN_SMS)
        SmsConfig.objects.filter(organization=self.org).update(requests_used=5)
        self.advance()
        self.assertEqual(len(self.p.sms), 1)
        self.assertEqual(sms_alpha.get_config(self.org).requests_used, 6)
        self.assertTrue(any('limit' in n.reason for n in self.rows().values() if n.channel == 'sms'))

    def test_number_removed_before_sending_cancels(self):
        self.route(DRV, ADMIN_SMS)
        with override_settings(NOTICE_DELIVERY='off'):
            self.advance()
        self.route(ADMIN_SMS)
        finnotify.process_pending()
        self.assertEqual(self.p.sms_to(), [ADMIN_SMS])
        self.assertEqual(self.party_sms().status, 'cancelled')

    def test_routing_switched_before_sending_cancels(self):
        self.route(DRV, ADMIN_SMS)
        with override_settings(NOTICE_DELIVERY='off'):
            self.advance()
        SmsConfig.objects.filter(organization=self.org).update(test_routing='redirect')
        finnotify.process_pending()
        self.assertEqual(self.p.sms, [])

    def test_worker_confirms_delivery_without_using_a_request(self):
        self.route(DRV, ADMIN_SMS)
        self.advance()
        self.assertEqual(self.party_sms().status, 'submitted')
        self.assertEqual(finnotify.check_pending_deliveries(), 2)
        self.assertEqual(self.party_sms().status, 'delivered')
        self.assertEqual(len(self.p.sms), 2)
        self.assertEqual(sms_alpha.get_config(self.org).requests_used, 2)

    def test_successful_delivery_check_clears_an_earlier_failed_lookup_note(self):
        self.route(DRV, ADMIN_SMS)
        self.advance()
        row = self.party_sms()
        N.objects.filter(pk=row.pk).update(reason='Delivery report: Could not reach Alpha SMS: offline')
        row.refresh_from_db()
        finnotify.check_delivery(row)
        row.refresh_from_db()
        self.assertEqual((row.status, row.reason), ('delivered', ''))

    def test_settings_api_normalizes_validates_and_needs_super_admin(self):
        url = '/tasin-settings/sms'
        r = self.api('put', url, {'test_routing': 'approved', 'approved_numbers': ['01711-000001', '+8801711000001', '']}).json()
        self.assertEqual((r['testRouting'], r['approvedNumbers']), ('approved', [DRV]))
        self.api('put', url, {'approved_numbers': ['12345']}, status=422)
        self.api('put', url, {'approved_numbers': [f'017110001{i:02d}' for i in range(11)]}, status=422)
        plain = User.objects.create_user('fin_plain_admin', password='x')
        Membership.objects.create(organization=self.org, user=plain, role='admin', is_super_admin=False)
        c = Client()
        c.force_login(plain)
        self.api('put', url, {'approved_numbers': ['01711000002']}, client=c, status=403)
        self.assertEqual(sms_alpha.get_config(self.org).approved_numbers, [DRV])
