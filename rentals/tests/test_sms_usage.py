from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone

from ..models import FinancialNotification, NotifySettings, Organization, SmsLog
from ..models.sms import SmsCharge
from ..services import sms_alpha
from .test_finnotify import Base


class UsageTests(Base):
    def stats(self, balance=None):
        reply = (200, {'error': 0, 'data': {'balance': balance}}, '', '') if balance is not None else (
            None, None, '', 'offline')
        with patch.object(sms_alpha, '_get', return_value=reply) as get:
            result = self.api('get', '/tasin-settings/sms/usage?refresh=true').json()
            self.assertEqual(get.call_args.args[0], sms_alpha.BALANCE_URL)
        return result

    def log(self, rid, text='Hello', state='submitted', org=None, delivery='unknown'):
        return SmsLog.objects.create(organization=org or self.org, event='test', state=state, message=text,
                                     request_id=rid, delivery_state=delivery)

    def test_transactions_and_rate_snapshot(self):
        self.advance()
        first = self.stats('1496.5000')
        self.assertEqual(first['total']['sent'], 2)
        self.assertEqual(first['total']['delivered'], 0)
        self.assertEqual(Decimal(first['total']['cost']), first['total']['segments'] * Decimal('0.40'))
        self.assertEqual(first['balanceSource'], 'verified')
        self.assertEqual(Decimal(first['balance']), Decimal('1496.50'))
        cfg = sms_alpha.get_config(self.org)
        cfg.sender_id = 'TASIN'
        cfg.save()
        self.assertEqual(self.stats()['masking'], 'pending')
        NotifySettings.objects.filter(organization=self.org).update(sender_id_approved=True)
        self.advance(700)
        new = self.stats()
        self.assertEqual(new['total']['sent'], 4)
        self.assertEqual(Decimal(new['rate']), Decimal('0.64'))
        delta = (new['total']['segments'] - first['total']['segments']) * Decimal('0.64')
        self.assertEqual(Decimal(new['total']['cost']), Decimal(first['total']['cost']) + delta)
        self.assertEqual(Decimal(new['balance']), Decimal('1496.50') - delta)
        self.assertEqual(new['balanceSource'], 'estimated')
        with override_settings(ALPHA_MASKING_RATE_BDT='0.71'):
            self.assertEqual(self.stats()['total'], new['total'])
            self.assertEqual(Decimal(self.stats()['rate']), Decimal('0.71'))
        self.assertEqual(Decimal(self.stats('1492')['balance']), 1492)
        self.assertEqual(Decimal(self.stats()['balance']), 1492)
        self.assertEqual(len(self.p.sms), 4)

    def test_old_logs_dedup_status_workspace_and_multipart(self):
        self.log('A', 'x' * 161)
        self.log('A', delivery='delivered')
        self.log('B', '\u0995' * 71)
        self.log('C', '\U0001f600' * 36)
        self.log('D', state='rejected')
        self.log('E', state='skipped')
        self.log('F', state='queued')
        self.log('')
        self.log('G', org=Organization.objects.create(name='Other'))
        report = self.stats()
        self.assertIsNone(report['balance'])
        self.assertEqual(report['total']['sent'], 3)
        self.assertEqual(report['total']['delivered'], 1)
        self.assertEqual(report['total']['segments'], 6)
        self.assertEqual(Decimal(report['total']['cost']), Decimal('2.40'))
        self.assertEqual(report['total'], self.stats()['total'])
        self.assertFalse(self.p.sms)

    def test_dhaka_boundaries_and_last_verified_balance(self):
        now = datetime(2026, 12, 2, 0, 1, tzinfo=timezone.get_default_timezone())
        cfg = sms_alpha.get_config(self.org)
        cfg.last_check_at, cfg.last_check_ok, cfg.last_balance = now - timedelta(hours=1), True, '100'
        cfg.save()
        for i, at in enumerate([now, now - timedelta(minutes=2), now - timedelta(days=3)]):
            row = self.log(str(i))
            SmsLog.objects.filter(pk=row.pk).update(created_at=at)
        with patch.object(timezone, 'now', return_value=now):
            result = self.stats()
        self.assertEqual([result[x]['sent'] for x in ('today','month','total')], [1,2,3])
        self.assertEqual(Decimal(result['balance']), Decimal('99.20'))

    def test_matched_report_actual_charge_and_delivery(self):
        self.advance()
        sms = self.party_sms()
        self.log(sms.provider_id)
        from ..services import finnotify
        with patch.object(sms_alpha, '_get') as get:
            data = {'request_charge': '0.53', 'request_id': sms.provider_id,
                    'recipients': [{'number': '01711000001', 'status': 'Delivered'}]}
            get.return_value = (200, {'error': 0, 'data': data}, '', '')
            sms_alpha.delivery_report(self.org, sms.provider_id, '01711000009')
            self.assertFalse(SmsCharge.objects.filter(actual_cost__isnull=False).exists())
            finnotify.check_delivery(sms)
        result = self.stats('0')['total']
        self.assertEqual((result['sent'], result['delivered'], result['estimated']), (2, 1, 1))
        self.assertEqual(Decimal(result['cost']), Decimal('0.53') + (result['segments'] - sms.segments)*Decimal('0.40'))

    def test_uncertain_and_cancelled_never_count(self):
        self.p.sms_reply = (None, None, '', 'Timeout')
        self.advance()
        self.assertEqual(self.stats()['total']['sent'], 0)
        FinancialNotification.objects.filter(channel='sms').update(
            provider_id='123', submitted_at=timezone.now(), status='cancelled')
        self.assertEqual(self.stats()['total']['sent'], 0)

    def test_report_before_settings_uses_actual_charge(self):
        old = self.log('980')
        old.recipient = '8801711000001'
        old.save()
        report = {'request_charge': '0.48', 'request_id': old.request_id,
                  'recipients': [{'number': old.recipient, 'status': 'Delivered'}]}
        with patch.object(sms_alpha, '_get', return_value=(200, {'error': 0, 'data': report}, '', '')):
            sms_alpha.refresh_delivery(old)
        total = self.stats('10')['total']
        self.assertEqual((total['sent'], total['delivered'], total['estimated']), (1, 1, 0))
        self.assertEqual(Decimal(total['cost']), Decimal('0.48'))

    def test_card_refresh_and_mock_test_request(self):
        cfg = sms_alpha.get_config(self.org)
        cfg.mode = 'test'
        cfg.save()
        self.stats('10')
        with patch.object(sms_alpha, '_get') as get:
            data = self.api('get', '/tasin-settings/sms/usage').json()
            get.assert_not_called()
            self.assertEqual(data['balanceSource'], 'cached')
        sms_alpha.send_test(self.org)
        self.assertEqual(len(self.p.sms), 1)
        with patch.object(sms_alpha, '_get', return_value=(None, None, '', 'offline')):
            for _ in range(2):
                data = self.api('get', '/tasin-settings/sms/usage').json()
                self.assertEqual(data['total']['sent'], 1)
                self.assertEqual(Decimal(data['balance']), Decimal('9.60'))
        self.assertEqual(len(self.p.sms), 1)

    def test_history_uses_sender_at_acceptance(self):
        now = timezone.now()
        old = self.log('older')
        SmsLog.objects.filter(pk=old.pk).update(created_at=now - timedelta(days=1))
        self.org.audit_events.create(action='notify.sms.settings', before={'sender_id': ''},
                                      after={'sender_id': 'TASIN'})
        self.log('newer')
        with override_settings(ALPHA_MASKING_RATE_BDT='0.93'):
            total = self.stats('20')['total']
        self.assertEqual(Decimal(total['cost']), Decimal('1.04'))
