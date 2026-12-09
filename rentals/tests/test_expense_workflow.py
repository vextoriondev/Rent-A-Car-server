"""Tasks 05/06: expense approval, payment, rejection, permissions, adjustment (cash 100,000 -> 95,000 -> 93,000), reversal, receipts."""
import json
from datetime import date
from decimal import Decimal as D
from django.contrib.auth import get_user_model
from django.test import Client
from rentals.models import AccountTransaction, ExpenseRequest, FinancialAccount, Membership
from rentals.services.tasin import cash_totals
from rentals.tests.test_invoicing_final import Base

TODAY = date.today()


class ExpenseWorkflowTests(Base):
    def setUp(self):
        super().setUp()
        FinancialAccount.objects.filter(pk=self.cash.pk).update(opening_balance=100000, current_balance=100000)

    def req(self, amount=5000, submit=True, key=None, **kw):
        body = {'date': str(TODAY), 'category': 'Fuel', 'title': 'Diesel', 'amount': amount, 'account_id': self.cash.pk, 'submit': submit, **kw}
        r = self.post('expense-requests', body, key)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def act(self, rid, what, body=None):
        return self.post(f'expense-requests/{rid}/{what}', body or {})

    def cash_now(self):
        self.cash.refresh_from_db()
        return self.cash.current_balance

    def test_nothing_moves_cash_until_paid_and_paid_once(self):
        draft = self.req(submit=False)
        self.assertEqual((draft['status'], self.cash_now()), ('draft', D('100000')))
        self.assertEqual(self.act(draft['id'], 'approve').status_code, 409)                 # a draft cannot be approved
        self.assertEqual(self.act(draft['id'], 'submit').json()['status'], 'pending')
        self.assertEqual(self.cash_now(), D('100000'))
        self.assertEqual(self.act(draft['id'], 'pay').status_code, 409)                     # not approved yet
        a = self.act(draft['id'], 'approve').json()
        self.assertEqual((a['status'], a['approvedBy']), ('approved', 'acc'))
        self.assertEqual(self.cash_now(), D('100000'))                                      # approval is recognition, not payment
        self.assertEqual(self.act(draft['id'], 'pay', {'account_id': self.cash.pk}).json()['status'], 'paid')
        self.assertEqual(self.cash_now(), D('95000'))
        again = self.act(draft['id'], 'pay', {'account_id': self.cash.pk})
        self.assertEqual((again.status_code, again.json()['replayed'], self.cash_now()), (200, True, D('95000')))
        self.assertEqual(AccountTransaction.objects.filter(source='expense_request').count(), 1)

    def test_rejection_needs_reason_and_never_moves_cash(self):
        r = self.req()
        self.assertNotEqual(self.act(r['id'], 'reject', {'reason': ' '}).status_code, 200)
        self.assertNotEqual(self.act(r['id'], 'reject', {'reason': ''}).status_code, 200)
        rej = self.act(r['id'], 'reject', {'reason': 'no receipt'}).json()
        self.assertEqual((rej['status'], rej['rejectionReason'], self.cash_now()), ('rejected', 'no receipt', D('100000')))
        self.assertEqual(self.act(r['id'], 'pay').status_code, 409)
        h = self.c.get(f"/api/v1/orgs/{self.org.pk}/expense-requests/{r['id']}").json()['history']
        self.assertEqual([e['action'] for e in h], ['created', 'submitted', 'rejected'])

    def test_edit_rules_and_resubmission(self):
        r = self.req()
        self.act(r['id'], 'approve')
        body = {'date': str(TODAY), 'category': 'Fuel', 'title': 'Diesel', 'amount': 6000, 'account_id': self.cash.pk}
        e = self.c.put(f"/api/v1/orgs/{self.org.pk}/expense-requests/{r['id']}", data=json.dumps(body), content_type='application/json')
        self.assertEqual((e.status_code, e.json()['status'], e.json()['amount']), (200, 'pending', '6000.00'))    # edit after approval needs re-approval
        self.act(r['id'], 'approve'); self.act(r['id'], 'pay')
        locked = self.c.put(f"/api/v1/orgs/{self.org.pk}/expense-requests/{r['id']}", data=json.dumps(body), content_type='application/json')
        self.assertEqual(locked.status_code, 409)                                           # paid: only adjust or reverse

    def test_task06_adjustment_93000_without_double_count(self):
        r = self.req(5000)
        self.act(r['id'], 'approve'); self.act(r['id'], 'pay')
        self.assertEqual(self.cash_now(), D('95000'))
        corrected = {'date': str(TODAY), 'category': 'Fuel', 'title': 'Diesel (corrected)', 'amount': 7000, 'account_id': self.cash.pk, 'reason': 'wrong amount typed'}
        self.assertNotEqual(self.post(f"expense-requests/{r['id']}/adjust", {**corrected, 'reason': ''}).status_code, 200)
        j = self.post(f"expense-requests/{r['id']}/adjust", corrected)
        self.assertEqual(j.status_code, 200, j.content)
        self.assertEqual(self.cash_now(), D('93000'))
        received, paid = cash_totals(AccountTransaction.objects.filter(organization=self.org))
        self.assertEqual((paid, received), (D('7000'), D('0')))                                                    # reversal nets the 5,000 out: counted once
        hist = self.c.get(f"/api/v1/orgs/{self.org.pk}/expense-requests/{r['id']}").json()['history']
        self.assertEqual(hist[-1]['action'], 'adjusted')
        self.assertEqual(hist[-1]['detail']['before']['amount'], '5000.00')
        self.assertEqual(self.post(f"expense-requests/{r['id']}/reverse", {'reason': 'cancel'}).json()['status'], 'reversed')
        self.assertEqual(self.cash_now(), D('100000'))
        self.assertEqual(self.post(f"expense-requests/{r['id']}/reverse", {'reason': 'again'}).status_code, 409)

    def test_duplicate_submission_is_idempotent(self):
        a = self.req(key='same-key'); b = self.req(key='same-key')
        self.assertEqual((a['id'], b['replayed']), (b['id'], True))
        self.assertEqual(ExpenseRequest.objects.count(), 1)

    def test_unauthorised_user_cannot_approve_or_pay(self):
        r = self.req()
        clerk = get_user_model().objects.create_user('clerk', password='x')
        Membership.objects.create(organization=self.org, user=clerk, role='viewer')
        c2 = Client(); c2.force_login(clerk)
        for what in ('approve', 'reject', 'pay'):
            resp = c2.post(f"/api/v1/orgs/{self.org.pk}/expense-requests/{r['id']}/{what}", data=json.dumps({'reason': 'x'}), content_type='application/json')
            self.assertEqual(resp.status_code, 403, what)
        self.assertEqual(ExpenseRequest.objects.get(pk=r['id']).status, 'pending')

    def test_receipt_can_be_attached_to_a_pending_request(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        r = self.req()
        pdf = SimpleUploadedFile('receipt.pdf', b'%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF', content_type='application/pdf')
        up = self.c.post(f"/api/v1/orgs/{self.org.pk}/expense-requests/{r['id']}/files", {'files': pdf, 'kind': 'document', 'category': 'receipt'})
        self.assertEqual(up.status_code, 200, up.content)
        listed = self.c.get(f"/api/v1/orgs/{self.org.pk}/expense-requests/{r['id']}/files").json()
        self.assertEqual(len(listed), 1)


class DirectExpenseAdjustTests(Base):
    def test_posted_expense_is_corrected_by_reversal_and_replacement(self):
        FinancialAccount.objects.filter(pk=self.cash.pk).update(opening_balance=100000, current_balance=100000)
        r = self.post('tasin-expenses', {'date': str(TODAY), 'category': 'Fuel', 'title': 'Gas', 'amount': 5000, 'account_name': self.cash.name})
        self.assertEqual(r.status_code, 200, r.content)
        self.cash.refresh_from_db()
        self.assertEqual(self.cash.current_balance, D('95000'))
        Membership.objects.filter(user_id=self.c.session['_auth_user_id']).update(is_super_admin=True)
        body = {'date': str(TODAY), 'category': 'Fuel', 'title': 'Gas', 'amount': 7000, 'account_name': self.cash.name, 'reason': 'typo'}
        j = self.post(f"tasin-expenses/{r.json()['id']}/adjust", body)
        self.assertEqual(j.status_code, 200, j.content)
        self.cash.refresh_from_db()
        self.assertEqual(self.cash.current_balance, D('93000'))
        self.assertEqual(self.post(f"tasin-expenses/{r.json()['id']}/adjust", body).status_code, 409)     # the original cannot be corrected twice
        listed = self.c.get(f'/api/v1/orgs/{self.org.pk}/tasin-expenses').json()
        self.assertEqual(sorted((e['amount'], e['reversed']) for e in listed), [(5000.0, True), (7000.0, False)])
        received, paid = cash_totals(AccountTransaction.objects.filter(organization=self.org))
        self.assertEqual((received, paid), (D('0'), D('7000')))
