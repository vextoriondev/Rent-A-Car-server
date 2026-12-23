from datetime import timedelta
from decimal import Decimal
import smtplib
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from ..models import TasinInvoicePayment, FinancialNotification as N, Party
from ..services import email_resend, finnotify, sms_alpha
from . import test_finnotify as base, test_settlement


class WorkerStartup(SimpleTestCase):
    @override_settings(NOTICE_DELIVERY='thread')
    def test_local_worker_starts_only_in_server_child(self):
        from django.apps import apps
        from unittest.mock import patch
        import os
        config = apps.get_app_config('rentals')
        with patch('rentals.apps.Thread') as thread, patch.dict(os.environ, RUN_MAIN='false'):
            with patch('sys.argv', ['manage.py', 'runserver']):
                config.ready()
                thread.assert_not_called()
                os.environ['RUN_MAIN'] = 'true'
                config.ready()
            thread.return_value.start.assert_called_once()
            with patch('sys.argv', ['manage.py', 'migrate']):
                config.ready()
            thread.assert_called_once()

    def test_railway_web_and_worker_lifecycle(self):
        import os
        import serve
        with patch.dict(os.environ, PORT='8000', NOTICE_DELIVERY='worker'), patch.object(serve.signal, 'signal'), \
                patch.object(serve.subprocess, 'Popen') as launch:
            from unittest.mock import Mock
            web, worker = Mock(), Mock()
            web.poll.return_value = None
            worker.poll.return_value = 1
            launch.side_effect = [web, worker]
            self.assertEqual(serve.main(), 1)
            self.assertEqual(launch.call_args_list[0].args[0][0], 'gunicorn')
            self.assertEqual(launch.call_args_list[1].args[0][-2:], ['process_notifications', '--loop'])
            web.terminate.assert_called_once()


class TransactionCoverage(base.Base):
    def test_queue_failure_visible_and_payment_still_recorded(self):
        from django.db import ProgrammingError
        from ..models import AccountTransaction
        with self.assertLogs(finnotify.log, 'ERROR'), patch.object(N.objects, 'create', side_effect=ProgrammingError('missing column')):
            response = self.advance(121)
        self.assertEqual(response['X-Financial-Events'], 'unavailable')
        self.assertTrue(AccountTransaction.objects.filter(organization=self.org, amount=121).exists())
        self.assertIsNone(self.last())
        self.assertFalse(self.p.sms or self.p.mail)
        self.assertTrue(self.advance(122)['X-Financial-Events'].isdigit())
        self.assert_four(base.DRV, self.driver.email)

    @override_settings(NOTICE_DELIVERY='worker')
    def test_worker_recovers_after_interruption_and_does_not_resend(self):
        from django.core.management import call_command
        from ..management.commands import process_notifications as worker
        self.advance()
        call_command('process_notifications', org=self.org.pk + 1)
        self.assertFalse(self.p.sms or self.p.mail)
        real = finnotify.process_pending
        # This TestCase holds a transaction open. Exercise real connection cleanup in TransactionTestCase.
        with patch.object(worker, 'close_old_connections'), \
                patch.object(worker.time, 'sleep', side_effect=[None, KeyboardInterrupt]), \
                patch.object(finnotify, 'process_pending') as pending, \
                patch.object(finnotify, 'check_pending_deliveries') as reports, \
                self.assertLogs(worker.__name__, 'ERROR'), self.assertRaises(KeyboardInterrupt):
            attempts = iter([False, True])
            def process(**kwargs):
                if not next(attempts):
                    raise OSError()
                return real(**kwargs)
            pending.side_effect = process
            reports.return_value = 0
            call_command('process_notifications', loop=True, org=self.org.pk)
        reports.assert_called_once_with(org=self.org.pk)
        call_command('process_notifications', org=self.org.pk)
        self.assert_four(base.DRV, self.driver.email)

    def test_driver_email_round_trip_and_salary_receipt(self):
        data = dict(name='QA Driver', phone='01711000008', monthly_salary=22000)
        self.post('/tasin-drivers', dict(data, email='bad'), status=422)
        addr = 'driver8@example.test'
        pk = self.post('/tasin-drivers', dict(data, email=addr)).json()['id']
        self.api('put', f'/tasin-drivers/{pk}', data)
        row = next(r for r in self.api('get', '/tasin-drivers').json() if r['id'] == pk)
        self.assertEqual(row['email'], addr)
        self.post(f'/drivers/{pk}/salary-payments', {'salary_month': '2026-11', 'payment_date': base.DAY})
        self.assert_four('8801711000008', addr)
        self.assertEqual(self.last().amount, 22000)
        self.api('put', f'/tasin-drivers/{pk}', dict(data, email=''))
        self.assertFalse(Party.objects.get(pk=pk).email)

    def test_earnings_and_reversal(self):
        url = f'/drivers/{self.driver.pk}/earnings'
        for kind in ('bonus', 'overtime', 'food_allowance', 'other_allowance'):
            self.reset()
            body = {'date': base.DAY, 'kind': kind, 'amount': '0.01'}
            r = self.post(url, body, **{'Idempotency-Key': kind})
            self.post(url, body, **{'Idempotency-Key': kind})
            self.assert_four(base.DRV, self.driver.email)
            event = self.last()
            self.assertEqual((event.direction, event.amount), ('noncash', Decimal('0.01')))
            self.reset()
            self.post(f"{url}/{r.json()['entryId']}/reverse", {'reason': 'correction'})
            self.assert_four(base.DRV, self.driver.email)
            self.assertEqual(self.last().original_id, event.pk)

    def check_cash_fuel(self, direction, movement):
        self.fuel(500, direction)
        self.assert_four(base.DRV, self.driver.email)
        self.reset()
        self.salary(amount_paid=0, fuel_gas_mode='cash', fuel_gas_direction=direction, fuel_gas_settlement=500)
        self.assert_four(base.DRV, self.driver.email)
        self.assertEqual((self.last().direction, self.last().amount), (movement, 500))

    def test_cash_return_of_unspent_fuel(self):
        self.check_cash_fuel('driver_owes', 'received')

    def test_cash_fuel_reimbursement(self):
        self.check_cash_fuel('company_owes', 'paid')

    def test_vehicle_invoice_and_external_refund(self):
        path = f'/vehicles/{self.vehicle.pk}/payments'
        invoice = self.invoice(300)
        self.reset()
        self.post(path, dict(direction='receive', invoice_id=invoice, reference='RC-01', amount=130, date=base.DAY,
                             recipient_phone='01711000007', recipient_email='other@example.test'))
        self.assert_four(base.CLI, self.client_p.email)
        self.assertEqual(self.last().balance, 170)
        self.reset()
        self.post(path, dict(direction='make', counterparty='Supplier', reference='RF-02', amount=30, date=base.DAY,
                             recipient_phone='01711000007', recipient_email='other@example.test'))
        self.assert_four('8801711000007', 'other@example.test')

    def test_rent_and_reversal_reach_owner_and_admin(self):
        from ..models import VehicleDetail
        VehicleDetail.objects.update_or_create(vehicle=self.vehicle, defaults={'monthly_rent': Decimal('40000')})
        self.post('/rent-accruals', {'period': '2026-11'})
        self.assert_four(base.OWN, self.owner.email)
        accrual = self.last().event_key.split(':')[1]
        self.reset()
        self.post(f'/rent-accruals/{accrual}/reverse', {'reason': 'correction'})
        self.assert_four(base.OWN, self.owner.email)

    def test_refund_restores_due(self):
        inv = self.invoice(300)
        self.pay_invoice(inv, 150)
        original = self.last()
        self.reset()
        payment = TasinInvoicePayment.objects.get(invoice_id=inv)
        self.post(f'/tasin-invoices/{inv}/payments/{payment.pk}/reverse', {'reason': 'refund'})
        self.assert_four('8801711000003', self.client_p.email)
        event = self.last()
        self.assertEqual((event.amount, event.original_id, event.balance), (150, original.pk, 300))

    def test_expense_contact_and_cancellation(self):
        body = dict(date=base.DAY, category='Fuel', title='Oil', amount=50, paid_to='Supplier',
                    recipient_phone='০১৭১১০০০০০৫', recipient_email='seller@example.test')
        r = self.post('/tasin-expenses', body)
        self.assert_four('8801711000005', body['recipient_email'])
        self.assertEqual(self.last().direction, 'paid')
        self.reset()
        self.post(f"/tasin-expenses/{r.json()['id']}/reverse", {'reason': 'correction'})
        self.assert_four('8801711000005', body['recipient_email'])
        self.assertEqual(self.last().direction, 'reversed')

    def test_explicit_custom_contact(self):
        self.post('/transactions/custom', dict(transaction_type='Income', title='Trip', amount=20, date=base.DAY,
                  related_party=self.driver.name, recipient_phone='01711000006', recipient_email='external@example.test'))
        self.assert_four('8801711000006', 'external@example.test')
        self.assertEqual(self.last().direction, 'received')

    def test_registered_contact_wins_over_typed_details(self):
        self.post('/transactions/custom', dict(transaction_type='Expense', title='Trip', amount=20, date=base.DAY,
                  party_id=self.driver.pk, recipient_phone='01711000006', recipient_email='external@example.test'))
        self.assert_four(base.DRV, self.driver.email)
        self.assertEqual(self.last().party_id, self.driver.pk)
        self.assertEqual(self.last().direction, 'paid')

    def test_request_stays_silent_until_paid(self):
        body = dict(date=base.DAY, category='Repairs', title='Spare parts', amount=300, paid_to='Store',
                    recipient_phone='01711000007', recipient_email='store@example.test', account_id=self.cash.pk)
        req = self.post('/expense-requests', body).json()
        path = f"/expense-requests/{req['id']}"
        self.assertEqual(req['recipientPhone'], body['recipient_phone'])
        self.post(path + '/submit', {})
        self.post(path + '/approve', {})
        self.assertIsNone(self.last())
        self.post(path + '/pay', {})
        self.post(path + '/pay', {})
        self.assert_four('8801711000007', body['recipient_email'])
        original = self.last()
        self.reset()
        self.post(path + '/reverse', {'reason': 'mistake'})
        self.assert_four('8801711000007', body['recipient_email'])
        self.assertEqual(self.last().original_id, original.pk)

    def test_owner_adjustment_and_void(self):
        path = f'/owners/{self.owner.pk}/charges'
        entry = self.post(path, dict(date=base.DAY, description='Extra', amount=10)).json()['entryId']
        self.assert_four(base.OWN, self.owner.email)
        self.reset()
        original = self.last()
        self.post(f'{path}/{entry}/reverse', {'reason': 'error'})
        self.assert_four(base.OWN, self.owner.email)
        self.assertEqual(self.last().original_id, original.pk)

    def test_invoice_cancellation(self):
        inv = self.invoice(999)
        original = self.last()
        self.reset()
        self.post(f'/tasin-invoices/{inv}/void', {'reason': 'cancelled'})
        self.assert_four(base.CLI, self.client_p.email)
        self.assertEqual((self.last().amount, self.last().original_id), (999, original.pk))

    def test_cross_workspace_credentials_are_not_shared(self):
        with self.settings(NOTIFY_ORG_ID=str(self.org.pk + 1)):
            self.advance()
        self.assertFalse(self.p.sms or self.p.mail)
        for n in self.rows().values():
            self.assertIn('Provider not configured', n.reason)

    def test_alpha_confirmation_requires_request_and_destination(self):
        self.advance(100)
        row = self.party_sms()
        rid = row.provider_id
        def check(request_id, recipients):
            data = {'request_id': request_id, 'request_status': 'Complete', 'recipients': recipients}
            with patch.object(sms_alpha, '_get', return_value=(200, {'error': 0, 'data': data}, '', '')):
                finnotify.check_delivery(row)

        good = {'number': row.destination, 'status': 'Delivered'}
        other = {'number': base.ADMIN_SMS, 'status': 'Delivered'}
        for key, reports in [(rid, []), (rid, [other]), ('wrong', [good]), (rid, [good, good]),
                             (rid, [other, dict(good, status='Sent')])]:
            check(key, reports)
            self.assertEqual(row.status, 'submitted')
            self.assertIsNone(row.delivered_at)
            self.assertFalse(finnotify.retry(row))
        self.assertEqual(row.delivery_raw, 'Sent')
        check(rid, [other, good])
        self.assertEqual(row.status, 'delivered')
        self.assertEqual(len(self.p.sms), 2)

    def test_live_ignores_redirect_contacts_across_channels(self):
        cfg = sms_alpha.get_config(self.org)
        cfg.test_routing, cfg.test_recipient = 'redirect', base.ADMIN_SMS
        cfg.save()
        from ..models import NotifySettings
        NotifySettings.objects.filter(organization=self.org).update(test_email=base.ADMIN_MAIL)
        self.advance()
        self.assert_four(base.DRV, self.driver.email)
        for row in self.rows().values():
            self.assertEqual((row.mode, row.destination), ('live', row.intended))

    def test_unknown_report_does_not_count_as_delivery(self):
        self.assertEqual(sms_alpha._report_state('Complete'), 'sent')
        self.assertEqual(sms_alpha._report_state('Not delivered'), 'failed')
        self.assertEqual(sms_alpha._report_state('Delivered'), 'delivered')
        self.p.sms_reply = (200, {'error': 0, 'data': {}}, '{}', '')
        self.advance()
        self.assertEqual(self.party_sms().status, 'unknown')
        self.assertFalse(finnotify.retry(self.party_sms()))

    def test_trip_invoice_and_mileage_bill(self):
        duty = dict(date='2026-12-15', started_at='2026-12-15T22:00', ended_at='2026-12-17T06:00',
                    client_name='Guest', customer_address='Dhaka', customer_contact='01700000001',
                    driver_name='External', vehicle_reg='EXT', owner_name='Outside', pickup_location='A',
                    destination='B', agreed_rent=450)
        pk = self.post('/tasin-duties', duty).json()['id']
        self.post(f'/tasin-duties/{pk}/status', {'status': 'Completed'})
        self.assertIsNone(self.last())
        self.post(f'/tasin-duties/{pk}/walkin-invoice', {})
        self.assertEqual(self.last().direction, 'noncash')
        self.assertEqual(self.p.sms_to(), ['8801700000001', base.ADMIN_SMS])
        self.assertEqual([r['to'] for r in self.p.mail], [base.ADMIN_MAIL])
        self.reset()
        km = dict(driver_id=self.driver.pk, vehicle_id=self.vehicle.pk, started_at='2026-12-15T22:30',
                  ended_at='2026-12-16T00:10', start_km='10', end_km='42.5')
        pk = self.post('/kilometers', km).json()['id']
        self.post(f'/kilometers/{pk}/approve', {})
        self.assertFalse(self.p.sms)
        self.post(f'/kilometers/{pk}/bill', {'rate': 3})
        self.assert_four(base.DRV, self.driver.email)
        self.assertEqual((self.last().amount, self.last().direction), (Decimal('97.50'), 'noncash'))

    def test_generated_salary_and_attendance_allowance(self):
        from ..models import DriverAttendance, PartyDetail
        from .test_allowance import PREV, PERIOD
        self.post('/salary-accruals', {'period': PERIOD})
        self.assert_four(base.DRV, self.driver.email)
        self.reset()
        self.api('put', '/finance-settings', {'allowance_mode': 'per_attendance'})
        PartyDetail.objects.filter(party=self.driver).update(daily_allowance=300)
        DriverAttendance.objects.create(organization=self.org, driver=self.driver, date=PREV, status='Present')
        r = self.post('/allowance-runs', {'period': PERIOD}).json()
        self.post('/allowance-runs', {'period': PERIOD})
        self.assert_four(base.DRV, self.driver.email)
        self.assertEqual(self.last().amount, 300)
        self.reset()
        self.post(f"/allowance-runs/{r['created'][0]['entryId']}/reverse", {'reason': 'correction'})
        self.assert_four(base.DRV, self.driver.email)
        self.assertEqual(self.last().direction, 'reversed')

    @override_settings(NOTICE_DELIVERY='worker')
    def test_deleted_party_is_never_treated_as_a_custom_address(self):
        self.advance()
        self.org.financial_events.update(party=None)
        finnotify.process_pending()
        self.assertEqual(self.p.sms_to(), [base.ADMIN_SMS])
        self.assertEqual([m['to'] for m in self.p.mail], [base.ADMIN_MAIL])

    def test_rate_limit_and_restart(self):
        self.p.sms_reply = (429, {'error': 429}, '', '')
        self.advance(100)
        sms = N.objects.filter(channel='sms')
        self.assertEqual(sms.filter(status='pending', retry_at__isnull=False).count(), 2)
        self.assertEqual(finnotify.process_pending(), 0)
        sms.update(retry_at=timezone.now() - timedelta(seconds=1))
        self.p.sms_reply = None
        self.reset()
        self.assertEqual(finnotify.process_pending(), 2)
        self.assertEqual(finnotify.process_pending(), 0)
        self.assertEqual(len(self.p.sms), 2)
        self.assertFalse(self.p.mail)
        self.assertEqual(sms.filter(status='submitted', attempts=2).count(), 2)

    @override_settings(NOTICE_DELIVERY='worker')
    def test_contact_changed_before_worker(self):
        self.advance()
        self.assertFalse(self.p.sms)
        Party.objects.filter(pk=self.driver.pk).update(phone='01700000009')
        finnotify.process_pending()
        self.assertEqual(self.p.sms_to(), [base.ADMIN_SMS])
        self.assertEqual(self.party_sms().status, 'cancelled')

    def test_live_is_independent_of_test_cap(self):
        cfg = sms_alpha.get_config(self.org)
        cfg.requests_used = 6
        cfg.save()
        self.advance()
        self.assert_four(base.DRV, self.driver.email)
        cfg.refresh_from_db()
        self.assertEqual(cfg.requests_used, 6)


@override_settings(EMAIL_FROM_ADDRESS='sender@gmail.com', GMAIL_APP_PASSWORD='test-only')
class GmailTests(SimpleTestCase):
    @override_settings(GMAIL_SMTP_PORT=465)
    @patch('smtplib.SMTP')
    @patch('smtplib.SMTP_SSL')
    def test_alternate_port_still_requires_verified_tls(self, primary, alternate):
        import ssl
        primary.side_effect = ssl.SSLCertVerificationError('issuer unavailable')
        smtp = alternate.return_value
        smtp.starttls.side_effect = ssl.SSLCertVerificationError('issuer unavailable')
        result = email_resend.send_email('receiver@example.test', 'Notice', 'Text')
        self.assertFalse(result.sent)
        self.assertIn('certificate', result.error)
        context = smtp.starttls.call_args.kwargs['context']
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        smtp.login.assert_not_called()
        smtp.send_message.assert_not_called()

    @override_settings(GMAIL_SMTP_PORT=465)
    @patch('smtplib.SMTP')
    @patch('smtplib.SMTP_SSL', side_effect=TimeoutError('do-not-log'))
    def test_connect_timeout_uses_starttls_once(self, primary, alternate):
        with self.assertLogs(email_resend.__name__, 'WARNING') as logs:
            result = email_resend.send_email('receiver@example.test', 'Notice', 'Text')
        self.assertEqual((result.sent, result.code), (True, '250'))
        self.assertNotIn('do-not-log', str(logs.output))
        self.assertIn('port=465', str(logs.output))
        self.assertEqual(alternate.call_args.args, ('smtp.gmail.com', 587))
        smtp = alternate.return_value
        self.assertTrue(smtp.starttls.call_args.kwargs['context'].check_hostname)
        smtp.login.assert_called_once()
        smtp.send_message.assert_called_once()

    @override_settings(GMAIL_SMTP_PORT=587)
    @patch('smtplib.SMTP_SSL')
    @patch('smtplib.SMTP', side_effect=ConnectionRefusedError())
    def test_starttls_port_unreachable_uses_verified_tls(self, primary, alternate):
        self.assertTrue(email_resend.send_email('receiver@example.test', 'Notice', 'Text').sent)
        self.assertTrue(alternate.call_args.kwargs['context'].check_hostname)
        alternate.return_value.send_message.assert_called_once()

    @override_settings(GMAIL_SMTP_PORT=465)
    @patch('smtplib.SMTP', side_effect=TimeoutError())
    @patch('smtplib.SMTP_SSL', side_effect=TimeoutError())
    def test_both_ports_timeout_before_authentication(self, primary, alternate):
        result = email_resend.send_email('receiver@example.test', 'Notice', 'Text')
        self.assertTrue(result.temporary)
        self.assertFalse(result.uncertain)
        self.assertIn('timed out', result.error)
        self.assertEqual((primary.call_count, alternate.call_count), (1, 1))

    @override_settings(GMAIL_SMTP_PORT=465)
    @patch('smtplib.SMTP')
    @patch('smtplib.SMTP_SSL')
    def test_no_fallback_after_login_or_uncertain_submission(self, primary, alternate):
        smtp = primary.return_value
        smtp.login.side_effect = smtplib.SMTPAuthenticationError(535, b'private')
        result = email_resend.send_email('receiver@example.test', 'Notice', 'Text')
        self.assertFalse(result.temporary)
        self.assertEqual(result.code, '535')
        smtp.login.side_effect = None
        smtp.send_message.side_effect = TimeoutError()
        result = email_resend.send_email('receiver@example.test', 'Notice', 'Text')
        self.assertTrue(result.uncertain)
        self.assertFalse(result.temporary)
        smtp.send_message.assert_called_once()
        alternate.assert_not_called()

    @override_settings(GMAIL_SMTP_PORT=587)
    @patch('smtplib.SMTP')
    def test_starttls_before_login(self, connect):
        smtp = connect.return_value
        result = email_resend.send_email('receiver@example.test', 'Notice', 'Text')
        self.assertTrue(result.sent)
        self.assertEqual(connect.call_args.args, ('smtp.gmail.com', 587))
        self.assertTrue(smtp.starttls.call_args.kwargs['context'].check_hostname)
        self.assertEqual([call[0] for call in smtp.method_calls][:4], ['ehlo', 'starttls', 'login', 'send_message'])
        smtp.reset_mock()
        smtp.starttls.side_effect = smtplib.SMTPNotSupportedError('Unavailable')
        self.assertFalse(email_resend.send_email('receiver@example.test', 'Notice', 'Text').sent)
        smtp.login.assert_not_called()
        smtp.send_message.assert_not_called()

    @override_settings(GMAIL_SMTP_PORT=465)
    @patch('smtplib.SMTP_SSL')
    def test_multipart_single_recipient_and_failures(self, connect):
        smtp = connect.return_value
        def send():
            return email_resend.send_email('receiver@example.test', 'Notice', 'Text', '<b>Text</b>')
        self.assertTrue(send().sent)
        self.assertEqual(connect.call_args.args, ('smtp.gmail.com', 465))
        self.assertTrue(connect.call_args.kwargs['context'].check_hostname)
        self.assertEqual(smtp.send_message.call_args.kwargs['to_addrs'], ['receiver@example.test'])
        self.assertEqual([p.get_content_type() for p in smtp.send_message.call_args.args[0].iter_parts()],
                         ['text/plain', 'text/html'])
        smtp.send_message.side_effect = TimeoutError()
        self.assertTrue(send().uncertain)
        smtp.send_message.side_effect = smtplib.SMTPDataError(451, b'Temporary')
        self.assertTrue(send().temporary)
        smtp.login.side_effect = smtplib.SMTPAuthenticationError(535, b'test-only')
        error = send()
        self.assertFalse(error.sent)
        self.assertNotIn('test-only', error.error)


@override_settings(NOTICE_DELIVERY='off')
class AgreementNotices(test_settlement.SettlementBase):
    @override_settings(NOTICE_DELIVERY='worker', SMS_LIVE_ALLOWED=True, ALPHA_SMS_API_KEY=base.KEY,
                       RESEND_API_KEY='re_test', EMAIL_FROM_ADDRESS='sender@example.test')
    def test_agreement_payments_and_settlements_worker(self):
        from .. import services
        from ..models import NotifySettings, NotificationOutbox
        from datetime import date
        parties = [self.driver, self.owner, self.customer]
        for i, party in enumerate(parties, 1):
            party.phone, party.email = f'0171100000{i}', f'person{i}@example.test'
            party.save()
        cfg = sms_alpha.get_config(self.org)
        cfg.enabled, cfg.mode, cfg.live_confirmed_at = True, 'live', timezone.now()
        cfg.save()
        NotifySettings.objects.filter(organization=self.org).update(
            email_enabled=True, admin_phone=base.ADMIN_SMS, admin_email=base.ADMIN_MAIL)
        before = NotificationOutbox.objects.count()
        self.pay_all_but()
        services.record_payment(self.org, self.user, dict(kind='salary_advance', amount=Decimal(100),
                event_date=date(2026, 9, 20), reference='A1', method='bank',
                allocations=[dict(obligation_id=self.ob['driver_salary'].pk, amount=Decimal(100))]), 'advance1')
        settlement = self.settle()
        services.reopen_settlement(self.org, self.admin, settlement.pk, 'correction')
        self.assertEqual(NotificationOutbox.objects.count(), before)
        provider = base.Providers()
        with patch.object(sms_alpha, '_call', provider.call), patch.object(finnotify, 'send_email', provider.email):
            self.assertEqual(finnotify.process_pending(), 40)
            self.assertEqual(finnotify.process_pending(), 0)
        self.assertEqual(len(provider.sms), 20)
        self.assertEqual(len(provider.mail), 20)
        events = self.org.financial_events.exclude(kind='obligation')
        self.assertEqual(events.count(), 10)
        for event in events:
            self.assertCountEqual(event.notifications.filter(status='submitted').values_list('destination', flat=True),
                [base.ADMIN_SMS, base.ADMIN_MAIL, sms_alpha.normalize_number(event.party.phone), event.party.email])

    def test_adjustments_bills_and_closing(self):
        from .. import services
        from ..services import invoices
        events = self.org.financial_events
        self.assertEqual(events.filter(kind='obligation').count(), 3)
        invoice = invoices.issue_invoice(self.org, self.user, {'period_id': self.period.pk}, 'i')
        self.assertEqual(events.get(kind='invoice_raised').party_id, self.customer.pk)
        invoices.void_invoice(self.org, self.user, invoice.pk, 'error')
        self.assertEqual(events.get(kind='reversal').original_id, events.get(kind='invoice_raised').pk)
        services.post_charge(self.org, self.user, {'period_id': self.period.pk, 'side': 'owner', 'kind': 'adjustment',
                             'direction': 'increase', 'amount': Decimal(10)}, 'adj')
        self.assertEqual(events.get(kind='adjustment').party_id, self.owner.pk)
        self.pay_all_but()
        settlement = self.settle()
        self.assertEqual(events.filter(kind='settlement').count(), 3)
        services.reopen_settlement(self.org, self.admin, settlement.pk, 'correction')
        self.assertEqual(events.filter(kind='settlement', original__isnull=False).count(), 3)
        for event in events.all():
            self.assertEqual(event.notifications.count(), 4)
