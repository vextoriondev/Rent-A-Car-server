import json
import tempfile
import uuid
from urllib.parse import parse_qs, urlparse
from decimal import Decimal
from django.test import Client, override_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from ..models import (
    AccountTransaction,
    FinancialEvent,
    GarageLedgerEntry,
    PartyLedgerEntry,
    Membership,
    Organization,
    Party,
    Attachment,
    UserModulePermission,
)
from ..services import finance, garage
from .test_attachments import PDF, png_alpha
from .test_finnotify import Base, User


class Operations(Base):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = override_settings(PRIVATE_MEDIA_ROOT=tmp.name, FILE_STORAGE_BACKEND='filesystem')
        cfg.enable()
        self.addCleanup(cfg.disable)
        self.person = dict(
            name='Office employee',
            phone='01711000008',
            email='office@example.test',
            designation='Manager',
            department='Operations',
            monthly_salary='22000',
            joining_date='2025-01-01',
            address='Dhaka',
            emergency_contact='Community office',
        )
        self.worker = self.post('/office/directory/employee', self.person).json()['id']
        self.path = f'/office/employee/{self.worker}'
        self.day = '2026-11-05'

    def line(self, side='payable', amount='100'):
        return dict(amount=amount, side=side, date=self.day, reference=uuid.uuid4().hex, purpose='Balance')

    def entry(self, action, amount='100', side='payable', path=None, key=None, status=200, **values):
        data = dict(self.line(side, amount), action=action)
        data.update(values)
        return self.post(
            (path or self.path) + '/entries',
            data,
            status=status,
            **{'Idempotency-Key': key or uuid.uuid4().hex},
        ).json()

    def statement(self, path=None):
        return self.api('get', (path or self.path) + '/statement').json()

    def test_frontend_office_routes_and_session(self):
        # These are the exact paths after Next rewrites /backend to /api/v1.
        from django.urls import resolve

        employee = '/office/directory/employee?day=2026-12-22&month=2026-12'
        self.api('get', employee, client=Client(), status=401)
        directory = self.api('get', employee).json()
        self.assertEqual(directory['items'][0]['id'], self.worker)
        self.api('get', '/office/directory/supplier?day=2026-12-22&month=2026-12')
        for path in (
            '/office/directory/employee/1', '/office/directory/supplier/1',
            '/office/attendance/1', '/office/leave-types', '/office/leave/1',
            '/office/leave/1/decision', '/employees/1/files', '/suppliers/1/files',
            '/tasin-garages/1/files', '/tasin-garages/1/contact', '/tasin-garages/1/payments',
            '/tasin-maintenance/1/files', '/garages/1/statement', '/garages/1/payments',
        ):
            with self.subTest(path=path):
                resolve(self.base + path)
        for kind in ('employee', 'supplier', 'driver', 'owner', 'client', 'garage'):
            for action in ('statement', 'entries', 'entries/1/reverse'):
                with self.subTest(kind=kind, action=action):
                    resolve(f'{self.base}/office/{kind}/1/{action}')

    def test_payroll_and_balances(self):
        self.entry('opening', '3000')
        self.entry('salary', 0, period='2026-11')
        self.entry('salary', 0, period='2026-11', status=409)
        for a in ('bonus', 'allowance', 'overtime', 'deduction'):
            self.entry(a, period='2026-11')
        self.assertFalse(AccountTransaction.objects.exists())
        self.assertEqual((len(self.p.sms), len(self.p.mail)), (12, 12))
        self.assertEqual(FinancialEvent.objects.filter(direction='noncash').count(), 6)
        self.reset()
        self.entry('advance', 5000)
        self.assert_four('8801711000008', self.person['email'])
        self.reset()
        self.entry('pay', 9000, recovery=6000, status=409)
        key = uuid.uuid4().hex
        paid = self.entry('pay', 9000, key=key, recovery=2000, period='2026-11', reference='partial')
        self.assertTrue(
            self.entry('pay', 9000, key=key, recovery=2000, period='2026-11', reference='partial')['replayed']
        )
        self.entry('pay', 9000, recovery=2000, period='2026-11', reference='partial', status=409)
        self.assert_four('8801711000008', self.person['email'])
        st = self.statement()
        self.assertEqual((st['payable'], st['receivable']), ('14200.00', '3000.00'))
        self.cash.refresh_from_db()
        self.assertEqual(self.cash.current_balance, 86000)
        self.entry('recover', 3000)
        self.entry('pay', 11200, period='2026-11')
        self.assertEqual(self.statement()['payable'], '0.00')
        self.entry('custom_payment', 1, period='2026-11')
        directory = self.api('get', '/office/directory/employee?month=2026-11').json()['items'][0]
        self.assertEqual((directory['posted'], directory['paid']), ('22000.00', '20200.00'))
        self.cash.refresh_from_db()
        self.assertEqual(self.cash.current_balance, 74799)
        self.assertEqual(AccountTransaction.objects.count(), 4)
        self.assertEqual(FinancialEvent.objects.count(), 11)
        self.post(self.path + f"/entries/{paid['entryId']}/reverse", {'reason': 'mistake'})
        self.post(self.path + f"/entries/{paid['entryId']}/reverse", {'reason': 'mistake'}, status=409)
        self.assertEqual(self.statement()['receivable'], '2000.00')
        self.assertEqual(self.statement()['payable'], '11000.00')
        self.assertEqual(finance.reconcile_ledger(self.org), [])
        self.cash.refresh_from_db()
        self.assertEqual(self.cash.current_balance, 83799)
        self.assertEqual(finance.expense_summary(self.org)['net'], '16201.00')

    def test_employee_receipts_once_per_action(self):
        for action in ('salary', 'bonus', 'allowance', 'overtime', 'deduction', 'advance', 'recover',
                       'increase', 'decrease', 'custom_payment', 'custom_receipt', 'refund_sent', 'refund_received'):
            with self.subTest(action=action):
                self.reset()
                kwargs = dict(key=uuid.uuid4().hex, reference=action, period='2026-11')
                self.entry(action, **kwargs)
                self.assertTrue(self.entry(action, **kwargs)['replayed'])
                self.assert_four('8801711000008', self.person['email'])
                self.assertEqual(self.last().party_id, self.worker)
                self.assertEqual(self.last().amount, 22000 if action == 'salary' else 100)
                if action == 'recover':
                    self.assertEqual(self.last().direction, 'noncash')
        self.entry('advance', 150)
        self.reset()
        self.entry('pay', 0, recovery=150)
        self.assert_four('8801711000008', self.person['email'])
        self.assertEqual((self.last().amount, self.last().direction), (150, 'noncash'))
        self.categories(noncash=False)
        self.reset()
        self.entry('bonus')
        self.assertFalse(self.p.mail or self.p.sms)
        self.assertTrue(all('switched off' in n.reason for n in self.rows().values()))

    @override_settings(EMAIL_FROM_ADDRESS='office-test@gmail.com', GMAIL_CLIENT_ID='client',
                       GMAIL_CLIENT_SECRET='secret', GMAIL_REFRESH_TOKEN='offline')
    def test_employee_and_garage_gmail_transport(self):
        from base64 import urlsafe_b64decode
        from email import message_from_bytes
        import json
        from unittest.mock import patch
        from ..services import email_resend, finnotify
        from .test_finnotify import ADMIN_MAIL, ADMIN_SMS, GRG
        with (patch.object(finnotify, 'send_email', email_resend.send_email),
              patch.object(email_resend, '_access', return_value='access'),
              patch.object(email_resend, '_google_post', side_effect=[{'id': str(i)} for i in range(4)]) as api):
            self.entry('bonus')
            self.entry('increase', path=f'/office/garage/{self.garage.pk}')
            self.assertCountEqual(self.p.sms_to(), [ADMIN_SMS, '8801711000008', ADMIN_SMS, GRG])
            recipients = [message_from_bytes(urlsafe_b64decode(json.loads(c.args[1])['raw']))['To']
                          for c in api.call_args_list]
            self.assertCountEqual(recipients, [ADMIN_MAIL, self.person['email'], ADMIN_MAIL, self.garage.email])
            for event in FinancialEvent.objects.all():
                self.assertEqual(event.notifications.filter(
                    provider='gmail', status='submitted', provider_code='200',
                ).count(), 2)

    def test_employee_rollback_and_worker_replay(self):
        from django.db import transaction
        from ..services import finnotify
        with override_settings(NOTICE_DELIVERY='worker'):
            with transaction.atomic():
                self.entry('bonus')
                transaction.set_rollback(True)
            self.assertFalse(FinancialEvent.objects.exists())
            self.assertFalse(PartyLedgerEntry.objects.exists())
            self.entry('bonus')
            self.assertFalse(self.p.mail or self.p.sms)
            finnotify.process_pending(org=self.org.pk)
            finnotify.process_pending(org=self.org.pk)
            self.assert_four('8801711000008', self.person['email'])

    def test_missing_employee_email_does_not_block_other_channels(self):
        Party.directory.filter(pk=self.worker).update(email='')
        self.entry('allowance')
        self.assertEqual((len(self.p.sms), len(self.p.mail)), (2, 1))
        self.assertIn('No email address', self.rows()['party', 'email'].reason)

    def test_due_and_accrual_reports_follow_ledger(self):
        from ..services.tasin import accrual_summary, get_account_ledger_report
        starting_due = self.api('get', '/tasin-due-collection').json()['totals']['totalDue']
        self.entry('salary', 0, period='2026-11')
        self.entry('bonus', 100)
        self.entry('advance', 500)
        self.entry('pay', 9000, recovery=300)
        self.entry('collect', 100, 'receivable')
        self.entry('opening', 80, 'receivable', path=f'/office/garage/{self.garage.pk}')
        due = self.api('get', '/tasin-due-collection').json()
        self.assertEqual(due['totals']['employeePayable'], 12800)
        self.assertEqual(due['totals']['employeeReceivable'], 100)
        self.assertEqual(due['totals']['garageReceivable'], 80)
        self.assertEqual(due['totals']['totalDue'] - starting_due, 12980)
        self.assertEqual(accrual_summary(self.org)['netProfit'], -22100)
        self.assertEqual(get_account_ledger_report(self.org)['closingBalance'], 90600)
        self.assertEqual(AccountTransaction.objects.count(), 3)
        self.assertEqual(finance.reconcile_ledger(self.org), [])

    def test_bulk_register_atomic_and_editable(self):
        other = self.post('/office/directory/employee', dict(
            self.person, name='Second worker', phone='01711000007', email='two@example.test'
        )).json()['id']
        payload = dict(date=self.day, status='Present', check_in=self.day+'T09:00',
                       check_out=self.day+'T17:30', employees=[self.worker, other])
        url = '/office/attendance-batch'
        self.api('put', url, dict(payload, employees=[self.worker, other+500]), status=404)
        rows = self.api('put', url, payload).json()
        self.assertEqual(len(rows), 2)
        self.api('put', url, payload, status=409)
        self.api('put', '/office/attendance/'+str(other), dict(date=self.day, status='Absent'))
        data = self.api('get', '/office/directory/employee?month=2026-11').json()
        self.assertEqual({r['employee']: r['status'] for r in data['attendance']},
                         {self.worker: 'Present', other: 'Absent'})

    def test_directory_attendance_leave(self):
        path = f'/office/directory/employee/{self.worker}'
        self.api('put', path, dict(self.person, department='Legal', designation='Advisor'))
        self.assertEqual(len(self.statement()['changes']), 2)
        self.assertEqual(self.statement()['info']['department'], 'Legal')
        self.assertFalse(Party.objects.filter(pk=self.worker).exists())
        self.post('/office/directory/employee', self.person, status=409)
        url = f'/office/attendance/{self.worker}'
        day = dict(date=self.day, status='Late', check_in=self.day + 'T08:55', check_out=self.day + 'T18:00')
        self.api('put', url, dict(day, check_out=self.day + 'T03:00'), status=422)
        self.api('put', url, day)
        self.api('put', url, day)
        cat = self.post(
            '/office/leave-types', dict(name='Study', start='2026-01-01', end='2026-12-31', entitlement=1)
        ).json()['id']
        for date, decision, code in [
            ('06', 'Approved', 200),
            ('07', 'Rejected', 200),
            ('08', 'Approved', 409),
        ]:
            req = self.post(
                f'/office/leave/{self.worker}',
                dict(category_id=cat, dates=['2026-11-' + date], reason='Course'),
            ).json()
            self.post(
                f"/office/leave/{req['id']}/decision", dict(status=decision, reason='Reviewed'), status=code
            )
        data = self.api('get', '/office/directory/employee?month=2026-11&day=' + self.day).json()
        self.assertEqual([d['status'] for d in data['attendance']], ['Leave', 'Late'])
        self.assertEqual(data['items'][0]['attendance'], 'Late')
        self.assertFalse(PartyLedgerEntry.objects.exists())

    def upload(self, path, entry=None, expected=200):
        form = {
            'files': [
                SimpleUploadedFile('document.pdf', PDF, content_type='application/pdf'),
                SimpleUploadedFile('photo.png', png_alpha(), content_type='image/png'),
            ],
            'category': 'Salary certificate',
            'description': 'Original copy',
        }
        if entry:
            form['entry_id'] = entry
        r = self.c.post(self.base + path + '/files', form)
        self.assertEqual(r.status_code, expected, r.content)
        return r.json()

    def test_private_documents_and_isolation(self):
        eid = self.entry('opening')['entryId']
        path = f'/employees/{self.worker}'
        items = self.upload(path, eid)['items']
        self.assertEqual(len(items), 2)
        self.assertEqual(len(self.statement()['history'][0]['evidence']), 2)
        file = items[0]['id']
        member = User.objects.create_user('view')
        Membership.objects.create(organization=self.org, user=member, role='staff')
        other = Client()
        other.force_login(member)
        self.api('get', self.path + '/statement', client=other, status=403)
        UserModulePermission.objects.create(
            organization=self.org, user=member, module='employees', can_view=True
        )
        st = self.api('get', self.path + '/statement', client=other).json()
        self.assertNotIn('monthly_salary', st['info'])
        UserModulePermission.objects.create(
            organization=self.org, user=member, module='due_collection', can_view=True
        )
        dues = self.api('get', '/tasin-due-collection', client=other).json()
        self.assertIsNone(dues['employees'])
        self.assertIsNone(dues['totals']['employeePayable'])
        self.assertFalse(st['documents'] or st['history'])
        self.api('get', f'/files/{file}/content', client=other, status=403)
        self.api('delete', f'/files/{file}', client=other, status=403)
        self.api(
            'post',
            self.path + '/entries',
            dict(self.line(), action='pay'),
            client=other,
            status=403,
            **{'Idempotency-Key': 'someone'},
        )
        org = Organization.objects.create(name='Another')
        foreign = Party.directory.create(organization=org, kind='employee', name='Elsewhere')
        self.api('get', f'/office/employee/{foreign.pk}/statement', status=404)
        self.assertIn(self.c.get(f'/api/v1/orgs/{org.pk}/files/{file}/content').status_code, [403, 404])
        self.assertEqual(self.c.get(self.base + f'/files/{file}/content?download=1').status_code, 200)
        self.api('delete', f'/files/{file}')
        self.assertEqual(Attachment.objects.count(), 1)
        r = self.c.post(self.base + path + '/files', {'files': SimpleUploadedFile('bad.pdf', b'bad')})
        self.assertGreaterEqual(r.status_code, 400)

    def test_garage_bill_with_documents_and_payment(self):
        vendor = dict(
            name='Repair shop', phone='01711000009', email='repair@example.test', mechanic='Technician'
        )
        pk = self.post(
            '/tasin-garages',
            dict(vendor, mobile=vendor['phone'], openings=[self.line(), self.line('receivable', 50)]),
        ).json()['id']
        path = f'/office/garage/{pk}'
        self.upload(f'/tasin-garages/{pk}')
        self.assertFalse(AccountTransaction.objects.exists())
        self.assertEqual(FinancialEvent.objects.filter(direction='noncash').count(), 2)
        self.assertEqual((len(self.p.sms), len(self.p.mail)), (4, 4))
        self.reset()
        for endpoint in ['/tasin-garages', '/tasin-due-collection']:
            data = self.api('get', endpoint).json()
            rows = data['garages'] if isinstance(data, dict) else data
            self.assertTrue({str(self.garage.pk), pk}.issubset({r['id'] for r in rows}))
        body = dict(
            vehicle_reg=self.vehicle.registration,
            garage_name=vendor['name'],
            date=self.day,
            mechanic='Mechanic B',
            problem_description='Noisy',
            service_type='Custom',
            custom_purpose='Door lock',
            items=[
                dict(kind='Part', quantity=2, rate='450', name='Latch'),
                dict(kind='Labour', quantity=1, rate='100', name='Fit'),
            ],
        )
        retry = {'Idempotency-Key': uuid.uuid4().hex}
        job = self.post('/tasin-maintenance', body, **retry).json()
        self.assertEqual(self.post('/tasin-maintenance', body, **retry).json(), job)
        self.post('/tasin-maintenance', dict(body, mechanic='Other'), status=409, **retry)
        self.assertEqual(job['totalCost'], 1000)
        self.assert_four('8801711000009', vendor['email'])
        self.upload(f"/tasin-maintenance/{job['id']}")
        self.assertFalse(AccountTransaction.objects.exists())
        self.reset()
        pay = self.entry('pay', 600, path=path)
        self.assert_four('8801711000009', vendor['email'])
        self.upload(f'/tasin-garages/{pk}', pay['entryId'])
        st = self.statement(path)
        self.assertEqual(len(st['documents']), 4)
        self.assertEqual(st['jobs'][0]['items'][0]['name'], 'Latch')
        self.assertEqual(st['history'][-1]['amount'], '600.00')
        self.assertTrue(st['history'][-1]['transaction'])
        self.assertEqual((st['payable'], st['receivable']), ('500.00', '50.00'))
        self.entry('pay', 500, path=path)
        self.entry('collect', 50, 'receivable', path=path)
        self.assertEqual(AccountTransaction.objects.count(), 3)
        self.cash.refresh_from_db()
        self.assertEqual(self.cash.current_balance, 98950)
        self.entry('increase', 20, path=path)
        self.entry('decrease', 20, path=path)
        g = next(row for row in garage.partners(self.org) if str(row.pk) == pk)
        self.assertEqual((g.balance_due, g.billed_amount, g.paid_amount), (0, 1100, 1100))
        self.assertEqual(garage.reconcile_garages(self.org), [])

    def test_each_party_openings_cash_and_reversal(self):
        vendor = self.post('/office/directory/supplier', dict(self.person, designation='Mechanic')).json()
        for kind, pk in [
            ('supplier', vendor['id']),
            ('employee', self.worker),
            ('owner', self.owner.pk),
            ('driver', self.driver.pk),
            ('client', self.client_p.pk),
            ('garage', self.garage.pk),
        ]:
            path = f'/office/{kind}/{pk}'
            self.reset()
            self.entry('opening', 500, path=path)
            self.entry('opening', 250, 'receivable', path=path)
            key = self.entry('opening', 100, path=path)['entryId']
            self.post(path + f'/entries/{key}/reverse', dict(reason='wrong balance'))
            count = 8 if kind in ('employee', 'garage') else 0
            self.assertEqual((len(self.p.sms), len(self.p.mail)), (count, count))
            self.reset()
            self.entry('pay', 500, path=path)
            self.entry('collect', 250, 'receivable', path=path)
            for action in ('custom_payment', 'custom_receipt', 'refund_sent', 'refund_received'):
                self.entry(action, 25, path=path)
            st = self.statement(path)
            self.assertEqual((st['payable'], st['receivable']), ('0.00', '0.00'))
            self.assertEqual(len(self.p.sms), 12)
            self.assertEqual(len(self.p.mail), 12)
        self.cash.refresh_from_db()
        self.assertEqual(self.cash.current_balance, 98500)
        self.assertEqual(finance.reconcile_ledger(self.org), [])
        self.assertEqual(garage.reconcile_garages(self.org), [])

    def test_whatsapp_link_uses_current_assignment(self):
        from ..models import Duty

        duty = Duty.objects.create(
            organization=self.org,
            duty_id='T1',
            date=self.day,
            driver=self.driver,
            driver_name=self.driver.name,
            driver_phone='01711000009',
            vehicle_reg=self.vehicle.registration,
        )
        msg = 'Pickup A & B + test'
        result = self.post(f'/duties/{duty.pk}/dispatch', dict(channel='WhatsApp', notes=msg)).json()
        url = urlparse(result['link'])
        self.assertEqual((url.netloc, url.path), ('wa.me', '/8801711000001'))
        self.assertEqual(parse_qs(url.query)['text'], [msg])
        self.assertFalse(self.p.sms or self.p.mail)


from unittest import skipUnless
from django.db import connection
from django.test import TransactionTestCase
from .test_pg_concurrency_notify import parallel


@skipUnless(connection.vendor == 'postgresql', 'requires PostgreSQL row locks')
class ConcurrentPayroll(TransactionTestCase):
    def test_simultaneous_salary_requests(self):
        org = Organization.objects.create(name='Payroll lock test')
        admin = User.objects.create_user('payroll_admin')
        Membership.objects.create(organization=org, user=admin, role='admin', is_super_admin=True)
        base = f'/api/v1/orgs/{org.pk}/office/'
        c = Client()
        c.force_login(admin)
        created = c.post(
            base + 'directory/employee',
            json.dumps(
                dict(name='Test', phone='01711000008', joining_date='2025-03-01', monthly_salary='18000')
            ),
            content_type='application/json',
        )
        self.assertEqual(created.status_code, 200, created.content)
        pk = created.json()['id']

        def submit(i):
            client = Client()
            client.force_login(User.objects.get(pk=admin.pk))
            body = dict(
                action='salary',
                side='payable',
                date='2026-11-30',
                period='2026-11',
                amount='0',
                purpose='November salary',
                reference=str(i),
            )
            return client.post(
                base + f'employee/{pk}/entries',
                json.dumps(body),
                content_type='application/json',
                HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
            ).status_code

        results, errors = parallel(4, submit)
        self.assertFalse(errors)
        self.assertCountEqual(results, [200, 409, 409, 409])
        self.assertEqual(PartyLedgerEntry.objects.get(party_id=pk).delta, Decimal(18000))
        self.assertFalse(AccountTransaction.objects.exists())
        event = FinancialEvent.objects.get()
        self.assertEqual((event.party_id, event.amount, event.direction), (pk, 18000, 'noncash'))
        self.assertEqual(event.notifications.count(), 4)
