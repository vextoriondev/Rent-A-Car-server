"""Real parallel threads against PostgreSQL: claiming, the test SMS budget, idempotency and reference allocation.
Transports are mocked; nothing leaves the machine."""
import json
import threading
import time
from decimal import Decimal
from unittest import mock, skipUnless
from django.contrib.auth import get_user_model
from django.db import connection, connections
from django.test import TransactionTestCase, Client, override_settings
from django.utils import timezone
from ..models import (AccountTransaction, FinancialEvent, FinancialNotification as N, Membership, NotifySettings, Organization, Party,
                      PartyLedgerEntry, SmsConfig)
from ..services import finance as fin, finnotify, sms_alpha
from ..services.email_resend import EmailResult

IS_PG = connection.vendor == 'postgresql'


def parallel(n, fn):
    barrier, results, errors = threading.Barrier(n), [None] * n, []

    def run(i):
        try:
            barrier.wait(timeout=20)
            results[i] = fn(i)
        except Exception as e:       # collected and asserted by the test
            errors.append(repr(e))
        finally:
            connections.close_all()
    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    return results, errors


@skipUnless(IS_PG, 'needs PostgreSQL')
@override_settings(ALPHA_SMS_API_KEY='K', RESEND_API_KEY='re_test', EMAIL_FROM_ADDRESS='a@example.test', SMS_LIVE_ALLOWED=True)
class NotifyConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.calls, self.lock = [], threading.Lock()

        def sms(req, key):
            with self.lock:
                self.calls.append(('sms', req.data))
            time.sleep(0.02)
            return (200, {'error': 0, 'data': {'request_id': 1}}, '{}', '')

        def mail(to, subject, text, **kw):
            with self.lock:
                self.calls.append(('email', to))
            time.sleep(0.02)
            return EmailResult(True, 'resend', message_id='x')
        for p in (mock.patch.object(sms_alpha, '_call', sms), mock.patch.object(finnotify, 'send_email', mail)):
            p.start()
            self.addCleanup(p.stop)
        self.org = Organization.objects.create(name='PG')
        self.user = get_user_model().objects.create_user('pg_admin', password='x')
        Membership.objects.create(organization=self.org, user=self.user, role='admin', is_super_admin=True)
        self.driver = Party.objects.create(organization=self.org, kind='driver', name='D (DEMO)', phone='01711000001', email='d@example.test')
        cfg = sms_alpha.get_config(self.org)
        cfg.enabled, cfg.mode, cfg.test_recipient, cfg.live_confirmed_at = True, 'live', '8801700000999', timezone.now()
        cfg.save()
        NotifySettings.objects.create(organization=self.org, email_enabled=True, test_email='t@example.test', admin_phone='8801700000100', admin_email='adm@example.test', live_daily_limit=1000)

    def queue(self, n):
        with override_settings(NOTICE_DELIVERY='off'):
            for i in range(n):
                fin.issue_advance(self.org, self.driver, self.user, Decimal('10'), timezone.localdate(), key=f'q{i}')

    def test_worker_cycles_on_committed_records(self):
        from django.core.management import call_command
        from ..management.commands import process_notifications as worker
        self.queue(1)
        # Scope the clock patch to the command so the simulated transports still run normally.
        with mock.patch.object(worker, 'time') as clock, \
                mock.patch.object(finnotify, 'check_pending_deliveries', return_value=0) as reports, \
                self.assertRaises(KeyboardInterrupt):
            clock.sleep.side_effect = [None, KeyboardInterrupt]
            call_command('process_notifications', loop=True, org=self.org.pk)
        self.assertEqual(reports.call_count, 2)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(N.objects.filter(status='submitted', attempts=1).count(), 4)

    def test_only_one_of_many_claims_wins(self):
        self.queue(1)
        pk = N.objects.filter(channel='sms').first().pk
        results, errors = parallel(8, lambda i: finnotify.claim(pk))
        self.assertEqual(errors, [])
        self.assertEqual(len([r for r in results if r]), 1)

    def test_many_workers_send_every_row_exactly_once(self):
        self.queue(5)                                    # 5 payments x 4 messages
        _, errors = parallel(6, lambda i: finnotify.process_pending())
        self.assertEqual(errors, [])
        self.assertEqual(len(self.calls), 20)
        self.assertEqual(N.objects.filter(status='submitted', attempts=1).count(), 20)

    def test_six_request_budget_holds_under_concurrency(self):
        cfg = sms_alpha.get_config(self.org)
        cfg.mode = 'test'; cfg.save()
        self.queue(10)                                   # 20 SMS rows competing for 6 attempts
        ids = list(N.objects.filter(channel='sms').values_list('pk', flat=True))
        _, errors = parallel(len(ids), lambda i: finnotify.process_one(ids[i]))
        self.assertEqual(errors, [])
        self.assertEqual(len([c for c in self.calls if c[0] == 'sms']), 6)
        self.assertEqual(SmsConfig.objects.get(organization=self.org).requests_used, 6)

    def test_same_event_from_parallel_requests_is_recorded_once(self):
        def emit(i):
            return finnotify.emit(self.org, key='same:1', kind='k', module='drivers', title='t', direction='paid', amount=Decimal('5'), role='driver', party=self.driver)
        _, errors = parallel(8, emit)
        self.assertEqual(errors, [])
        self.assertEqual((FinancialEvent.objects.count(), N.objects.count()), (1, 4))
        self.assertEqual(len(self.calls), 4)

    def test_references_stay_unique_under_concurrency(self):
        def emit(i):
            e = finnotify.emit(self.org, key=f'seq:{i}', kind='k', module='drivers', title='t', direction='paid', amount=Decimal('5'), role='driver', party=self.driver)
            return e.reference if e else None
        with override_settings(NOTICE_DELIVERY='off'):
            results, errors = parallel(12, emit)
        self.assertEqual(errors, [])
        self.assertEqual(len({r for r in results if r}), 12, results)

    def test_concurrent_payments_each_get_their_own_notifications(self):
        results, errors = parallel(8, lambda i: fin.issue_advance(self.org, self.driver, self.user, Decimal('10'), timezone.localdate(), key=f'c{i}').pk)
        self.assertEqual(errors, [])
        self.assertEqual(FinancialEvent.objects.count(), 8)
        self.assertEqual(len({e.reference for e in FinancialEvent.objects.all()}), 8)

    def test_double_submitted_combined_payment_posts_once(self):
        body = json.dumps({'role': 'driver', 'party_id': self.driver.pk, 'date': timezone.localdate().isoformat(),
                           'items': [{'type': 'advance', 'amount': '100'}, {'type': 'fuel_gas', 'amount': '50'}]})
        clients = []
        for _ in range(5):
            c = Client(); c.force_login(self.user); clients.append(c)
        results, errors = parallel(5, lambda i: clients[i].post(f'/api/v1/orgs/{self.org.pk}/payment-batches', body, content_type='application/json', headers={'Idempotency-Key': 'DBL-1'}).status_code)
        self.assertEqual(errors, [])
        self.assertEqual(set(results) - {200, 409}, set(), results)
        self.assertIn(200, results)
        self.assertEqual(PartyLedgerEntry.objects.count(), 2)
        self.assertEqual(AccountTransaction.objects.count(), 2)
        self.assertEqual((FinancialEvent.objects.count(), len(self.calls)), (1, 4))
