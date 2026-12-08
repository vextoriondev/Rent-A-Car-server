"""Regression tests for the money defects reproduced in the 2026-12-08 audit (invoices, collections, vehicle receipts)."""
import json
from datetime import date, timedelta
from decimal import Decimal as D
from django.contrib.auth import get_user_model
from django.test import TestCase, Client
from rentals.models import (Organization, Branch, Membership, Party, PartyDetail, Vehicle, Duty, TasinInvoice, FinancialAccount,
                            AccountTransaction, PartyLedgerEntry)
from rentals.services import finance as fin
from rentals.services.tasin import accrual_summary


class Base(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name='A')
        Branch.objects.create(organization=self.org, name='Main')
        user = get_user_model().objects.create_user('acc', password='x')
        Membership.objects.create(organization=self.org, user=user, role='admin')
        self.c = Client()
        self.c.force_login(user)
        self.client_a = Party.objects.create(organization=self.org, kind='customer', name='Alpha Ltd')
        self.client_b = Party.objects.create(organization=self.org, kind='customer', name='Beta Ltd')
        owner = Party.objects.create(organization=self.org, kind='owner', name='Owner')
        self.vehicle = Vehicle.objects.create(organization=self.org, registration='DHA-1', model_name='Hiace', owner=owner)
        self.cash = FinancialAccount.objects.create(organization=self.org, name='Cash', account_type='Cash', opening_balance=0, current_balance=0)

    def post(self, path, body, key=None):
        extra = {'HTTP_IDEMPOTENCY_KEY': key} if key else {}
        return self.c.post(f'/api/v1/orgs/{self.org.pk}/{path}', data=json.dumps(body), content_type='application/json', **extra)

    def invoice(self, amount=10000, key=None, client=None, due_in=15, **extra):
        body = {'client_id': (client or self.client_a).pk, 'issue_date': str(date.today()), 'due_date': str(date.today() + timedelta(days=due_in)),
                'custom_items': [{'description': 'Rent', 'unit_price': amount}] if amount else [], **extra}
        return self.post('tasin-invoices', body, key)

    def made(self, amount=10000, **kw):
        r = self.invoice(amount, **kw)
        self.assertEqual(r.status_code, 200, r.content)
        return TasinInvoice.objects.get(pk=r.json()['id'])

    def pay(self, inv, amount, key=None):
        return self.post(f'tasin-invoices/{inv.pk}/payments', {'date': str(date.today()), 'amount': amount}, key)

    def collect(self, amount, key=None):
        return self.post(f'tasin-clients/{self.client_a.pk}/collections', {'amount': amount}, key)

    def owed(self):
        return fin.balance(self.client_a, fin.A.CLIENT_RECEIVABLE)

    def money(self):
        self.cash.refresh_from_db()
        return self.cash.current_balance

    def duty(self, client, status='Completed', total=3000):
        return Duty.objects.create(organization=self.org, duty_id=f'DTY-{Duty.objects.count() + 1}', date=date.today(), client=client, client_name=client.name,
                                   vehicle=self.vehicle, vehicle_reg='DHA-1', driver_name='D', pickup_location='a', destination='b',
                                   agreed_rent=total, total_amount=total, status=status)


class DoubleCountTests(Base):
    def test_vehicle_receipt_against_invoice_does_not_add_revenue_again(self):
        inv = self.made(10000)
        r = self.post(f'vehicles/{self.vehicle.pk}/payments', {'direction': 'receive', 'amount': 10000, 'date': str(date.today()), 'reference': 'V1', 'invoice_id': inv.pk})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(accrual_summary(self.org)['revenue'], 10000.0)
        self.assertEqual((self.owed(), self.money()), (0, 10000))

    def test_client_collection_settles_the_invoice_and_cannot_be_taken_again(self):
        inv = self.made(8000)
        self.assertEqual(self.collect(8000).status_code, 200)
        inv.refresh_from_db()
        self.assertEqual((inv.status, inv.paid_amount), ('Paid', D('8000')))
        self.assertEqual(self.pay(inv, 8000).status_code, 422)
        self.assertEqual((self.owed(), self.money()), (0, 8000))

    def test_collection_pays_older_uninvoiced_due_before_invoices(self):
        fin.set_opening_balance(self.org, self.client_a, None, 'receivable', D('2000'), date.today() - timedelta(days=90))
        first = self.made(3000, due_in=1)
        second = self.made(4000, due_in=30)
        self.assertEqual(self.collect(6000).status_code, 200)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.paid_amount, second.paid_amount), (D('3000'), D('1000')))
        self.assertEqual(self.owed(), D('3000'))
        self.assertEqual(self.pay(second, 3000).status_code, 200)
        self.assertEqual(self.owed(), 0)


class IdempotencyTests(Base):
    def test_same_invoice_payment_sent_twice_is_recorded_once(self):
        inv = self.made(10000)
        for _ in range(2):
            r = self.pay(inv, 3000, key='k1')
            self.assertEqual(r.status_code, 200, r.content)
        inv.refresh_from_db()
        self.assertEqual((inv.paid_amount, inv.payments.count(), self.money(), self.owed()), (D('3000'), 1, 3000, 7000))
        self.assertEqual(self.pay(inv, 4000, key='k1').status_code, 409)

    def test_same_client_collection_sent_twice_is_recorded_once(self):
        self.made(10000)
        self.collect(3000, key='c1')
        self.collect(3000, key='c1')
        self.assertEqual((self.money(), self.owed()), (3000, 7000))

    def test_same_invoice_request_creates_one_invoice(self):
        a = self.invoice(500, key='i1').json()
        b = self.invoice(500, key='i1').json()
        self.assertEqual(a['id'], b['id'])
        self.assertTrue(b['replayed'])
        self.assertEqual((TasinInvoice.objects.count(), self.owed()), (1, 500))


class ValidationTests(Base):
    def test_empty_negative_and_foreign_or_cancelled_duties_are_refused(self):
        self.assertEqual(self.invoice(0).status_code, 422)
        self.assertEqual(self.invoice(-5).status_code, 422)
        for d in (self.duty(self.client_b), self.duty(self.client_a, status='Cancelled')):
            r = self.invoice(0, duty_ids=[d.pk])
            self.assertEqual(r.status_code, 422, r.content)
        self.assertEqual(TasinInvoice.objects.count(), 0)

    def test_duty_cannot_be_billed_twice_or_cancelled_while_billed(self):
        d = self.duty(self.client_a)
        self.made(0, duty_ids=[d.pk])
        self.assertEqual(self.invoice(0, duty_ids=[d.pk]).status_code, 409)
        self.assertEqual(self.post(f'tasin-duties/{d.pk}/status', {'status': 'Cancelled'}).status_code, 409)


class VoidAndReverseTests(Base):
    def test_void_reverses_the_receivable_and_frees_the_duty(self):
        d = self.duty(self.client_a)
        inv = self.made(0, duty_ids=[d.pk])
        r = self.post(f'tasin-invoices/{inv.pk}/void', {'reason': 'wrong client'})
        self.assertEqual(r.status_code, 200, r.content)
        d.refresh_from_db()
        self.assertEqual((self.owed(), d.is_invoiced, accrual_summary(self.org)['revenue']), (0, False, 0.0))
        self.assertEqual(self.post(f'tasin-invoices/{inv.pk}/void', {'reason': 'x'}).status_code, 409)
        self.assertEqual(self.pay(inv, 100).status_code, 409)

    def test_paid_invoice_needs_its_payment_reversed_first(self):
        inv = self.made(5000)
        self.pay(inv, 5000)
        self.assertEqual(self.post(f'tasin-invoices/{inv.pk}/void', {'reason': 'x'}).status_code, 409)
        payment = inv.payments.get()
        r = self.post(f'tasin-invoices/{inv.pk}/payments/{payment.pk}/reverse', {'reason': 'bounced'})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((self.owed(), self.money()), (5000, 0))
        self.assertEqual(self.post(f'tasin-invoices/{inv.pk}/payments/{payment.pk}/reverse', {'reason': 'again'}).status_code, 409)
        self.assertEqual(self.post(f'tasin-invoices/{inv.pk}/void', {'reason': 'x'}).status_code, 200)
        self.assertEqual(self.owed(), 0)


class ClientEditTests(Base):
    def test_editing_a_client_keeps_the_billing_address(self):
        PartyDetail.objects.update_or_create(party=self.client_a, defaults={'billing_address': 'Billing Road'})
        r = self.c.put(f'/api/v1/orgs/{self.org.pk}/tasin-clients/{self.client_a.pk}', data=json.dumps({'name': 'Alpha Ltd', 'contact_person': 'Rahim', 'phone': '01700000000', 'address': 'Office'}),
                       content_type='application/json')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(PartyDetail.objects.get(party=self.client_a).billing_address, 'Billing Road')


class OtherPaymentIdempotencyTests(Base):
    def twice(self, path, body):
        for _ in range(2):
            r = self.post(path, body, key='same-key')
            self.assertEqual(r.status_code, 200, (path, r.content))

    def test_expense_and_transfer_are_recorded_once(self):
        FinancialAccount.objects.filter(pk=self.cash.pk).update(current_balance=1000, opening_balance=1000)
        bank = FinancialAccount.objects.create(organization=self.org, name='Bank', account_type='Bank', opening_balance=0, current_balance=0)
        self.twice('tasin-expenses', {'date': str(date.today()), 'category': 'Parking', 'title': 'Gate', 'amount': 100, 'payment_method': 'Cash'})
        self.twice('tasin-accounts/transfer', {'from_account_id': self.cash.pk, 'to_account_id': bank.pk, 'amount': 200})
        self.assertEqual(self.money(), 700)
        self.assertEqual(AccountTransaction.objects.count(), 2)

    def test_owner_payment_is_recorded_once(self):
        owner = Party.objects.get(name='Owner')
        fin.set_opening_balance(self.org, owner, None, 'payable', D('900'), date.today())
        self.twice(f'tasin-owners/{owner.pk}/payments', {'amount': 900})
        self.assertEqual((fin.balance(owner, fin.A.OWNER_PAYABLE), self.money()), (0, -900))
