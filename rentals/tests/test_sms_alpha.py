"""Alpha SMS test-phase integration. Only the HTTP transport is mocked; no real SMS is ever sent from these tests."""
import json
import logging
from unittest import mock
from django.contrib.auth import get_user_model
from django.test import TestCase, Client, override_settings
from ..models import Organization, Membership, SmsConfig, SmsLog, Party
from ..services import sms_alpha

User = get_user_model()
KEY = 'TESTKEY-abcdef-123456'
OK = (200, {'error': 0, 'msg': 'Request successfully submitted', 'data': {'request_id': 4242}}, '{"error":0,"msg":"Request successfully submitted","data":{"request_id":4242}}', '')


@override_settings(ALPHA_SMS_API_KEY=KEY)
class SmsTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name='SMS')
        u = User.objects.create_user('sms_admin', password='x')
        Membership.objects.create(organization=self.org, user=u, role='admin', is_super_admin=True)
        self.c = Client()
        self.c.force_login(u)
        self.base = f'/api/v1/orgs/{self.org.pk}'
        self.save_cfg('01712345678')

    def save_cfg(self, number, **kw):
        body = {'test_recipient': number, 'test_mode': True}
        body.update(kw)
        return self.c.put(self.base + '/tasin-settings/sms', json.dumps(body), content_type='application/json')

    def duty(self, **kw):
        body = {'date': '2026-12-01', 'client_name': 'Real Client', 'vehicle_reg': 'DHAKA-METRO-GA-11-1111', 'driver_name': 'Real Driver',
                'customer_contact': '01911111111', 'pickup_location': 'Gulshan', 'destination': 'Airport', 'start_time': '09:00', 'duty_type': 'Daily', 'status': 'Scheduled', 'agreed_rent': 1000}
        body.update(kw)
        with self.captureOnCommitCallbacks(execute=True):   # TestCase never commits, so run the after-commit hook explicitly
            return self.c.post(self.base + '/tasin-duties', json.dumps(body), content_type='application/json')

    def used(self):
        return SmsConfig.objects.get(organization=self.org).requests_used

    # ---- config
    def test_config_never_returns_key(self):
        r = self.c.get(self.base + '/tasin-settings/sms')
        self.assertNotIn(KEY, r.content.decode())
        j = r.json()
        self.assertTrue(j['keyConfigured']); self.assertEqual(j['keySource'], 'environment')
        self.assertEqual((j['maxRequests'], j['requestsUsed'], j['remaining'], j['testMode']), (6, 0, 6, True))
        self.assertEqual(j['testRecipient'], '8801712345678')

    @override_settings(ALPHA_SMS_API_KEY='')
    def test_saved_key_is_encrypted_and_hidden(self):
        r = self.save_cfg('01712345678', api_key='SECRET-DB-KEY-999')
        self.assertNotIn('SECRET-DB-KEY-999', r.content.decode())
        cfg = SmsConfig.objects.get(organization=self.org)
        self.assertNotIn('SECRET-DB-KEY-999', cfg.api_key_enc)
        self.assertEqual(sms_alpha.get_api_key(cfg), ('SECRET-DB-KEY-999', 'database'))
        self.assertNotIn('SECRET-DB-KEY-999', self.c.get(self.base + '/tasin-settings/sms').content.decode())

    def test_invalid_recipient_rejected(self):
        self.assertEqual(self.save_cfg('12345').status_code, 422)

    # ---- sending
    def test_documented_request_format(self):
        with mock.patch.object(sms_alpha, '_call', return_value=OK) as m:
            r = self.c.post(self.base + '/tasin-settings/sms/test')
        self.assertEqual(r.status_code, 200)
        req = m.call_args[0][0]
        self.assertEqual((req.full_url, req.get_method()), ('https://api.sms.net.bd/sendsms', 'POST'))
        body = req.data.decode()
        self.assertIn('api_key=' + KEY, body); self.assertIn('to=8801712345678', body); self.assertNotIn('sender_id', body)
        self.assertNotIn(KEY, req.full_url)
        self.assertEqual(self.used(), 1)
        self.assertNotIn(KEY, r.content.decode())

    def test_duty_creation_sends_exactly_one_to_test_number_only(self):
        with mock.patch.object(sms_alpha, '_call', return_value=OK) as m:
            r = self.duty()
            self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(m.call_count, 1)
        body = m.call_args[0][0].data.decode()
        self.assertIn('to=8801712345678', body)
        self.assertNotIn('01911111111', body); self.assertNotIn('8801911111111', body)
        row = SmsLog.objects.get()
        self.assertEqual((row.event, row.state, row.request_id, row.recipient), ('duty_created', 'submitted', '4242', '8801712345678'))
        self.assertIn('Vehicle: DHAKA-METRO-GA-11-1111. Driver: Real Driver. Booking Date: 2026-12-01.', row.message)
        self.assertEqual(row.delivery_state, 'unknown')   # submitted is not delivered

    def test_edit_and_list_do_not_send(self):
        with mock.patch.object(sms_alpha, '_call', return_value=OK) as m:
            did = self.duty().json()['id']
            self.c.get(self.base + '/tasin-duties')
            self.c.get(self.base + '/tasin-settings/sms/history')
            body = {'date': '2026-12-01', 'client_name': 'X', 'vehicle_reg': 'V', 'driver_name': 'D', 'duty_type': 'Daily', 'status': 'Scheduled', 'agreed_rent': 5, 'pickup_location': 'A', 'destination': 'B', 'start_time': '10:00'}
            self.c.put(self.base + f'/tasin-duties/{did}', json.dumps(body), content_type='application/json')
        self.assertEqual(m.call_count, 1)
        self.assertEqual(SmsLog.objects.count(), 1)

    def test_same_duty_never_gets_second_decision(self):
        with mock.patch.object(sms_alpha, '_call', return_value=OK) as m:
            did = self.duty().json()['id']
            self.assertIsNone(sms_alpha.on_duty_created(int(did)))
        self.assertEqual(m.call_count, 1)

    def test_six_request_limit_counts_failures_and_blocks_further(self):
        fail = (200, {'error': 417, 'msg': 'Insufficient balance'}, '{"error":417}', '')
        with mock.patch.object(sms_alpha, '_call', side_effect=[fail, fail, OK, OK, OK, OK, OK, OK]) as m:
            for _ in range(6):
                self.assertEqual(self.c.post(self.base + '/tasin-settings/sms/test').status_code, 200)
            self.assertEqual(self.c.post(self.base + '/tasin-settings/sms/test').status_code, 422)
            self.duty()   # 7th decision: recorded as not sent
        self.assertEqual(m.call_count, 6)
        self.assertEqual(self.used(), 6)
        j = self.c.get(self.base + '/tasin-settings/sms').json()
        self.assertEqual((j['requestsUsed'], j['remaining']), (6, 0))
        self.assertEqual(SmsLog.objects.filter(counted=True).count(), 6)
        self.assertEqual(SmsLog.objects.filter(state='rejected').count(), 2)
        self.assertEqual(SmsLog.objects.get(event='duty_created').state, 'skipped')

    def test_cap_cannot_be_raised_by_editing_max(self):
        SmsConfig.objects.filter(organization=self.org).update(max_requests=100, requests_used=6)
        with mock.patch.object(sms_alpha, '_call', return_value=OK) as m:
            self.assertEqual(self.c.post(self.base + '/tasin-settings/sms/test').status_code, 422)
        self.assertEqual(m.call_count, 0)

    def test_failure_modes_are_recorded_without_retry(self):
        for resp, expect in [((200, {'error': 405, 'msg': 'Authorization required'}, '{}', ''), 'error 405'),
                             ((None, None, '', 'Could not reach Alpha SMS: timed out'), 'timed out'),
                             ((500, None, '<html>', ''), 'Unreadable')]:
            SmsConfig.objects.filter(organization=self.org).update(requests_used=0)
            with mock.patch.object(sms_alpha, '_call', return_value=resp) as m:
                j = self.c.post(self.base + '/tasin-settings/sms/test').json()
            self.assertEqual(m.call_count, 1)
            self.assertEqual(j['sms']['state'], 'rejected'); self.assertIn(expect, j['sms']['error'])

    def test_duty_still_created_when_sms_blows_up(self):
        with mock.patch.object(sms_alpha, '_call', side_effect=RuntimeError('boom')):
            r = self.duty()
        self.assertEqual(r.status_code, 200)

    def test_not_configured_is_recorded_not_silent(self):
        SmsConfig.objects.filter(organization=self.org).update(test_recipient='')
        with mock.patch.object(sms_alpha, '_call') as m:
            self.assertEqual(self.duty().status_code, 200)
        self.assertEqual(m.call_count, 0)
        row = SmsLog.objects.get(); self.assertEqual(row.state, 'skipped'); self.assertIn('Test Recipient', row.error)
        self.assertEqual(self.used(), 0)

    def test_test_mode_off_blocks_sending_on_backend(self):
        self.save_cfg('01712345678', test_mode=False)
        with mock.patch.object(sms_alpha, '_call') as m:
            self.assertEqual(self.c.post(self.base + '/tasin-settings/sms/test').status_code, 422)
            self.duty()
        self.assertEqual(m.call_count, 0)

    # ---- delivery report
    def test_delivery_states(self):
        with mock.patch.object(sms_alpha, '_call', return_value=OK):
            self.c.post(self.base + '/tasin-settings/sms/test')
        row = SmsLog.objects.get()
        for raw, expect in [('Delivered', 'delivered'), ('Failed', 'failed'), ('Sent', 'sent'), ('weird', 'unknown')]:
            rep = (200, {'error': 0, 'msg': 'Success', 'data': {'request_id': 4242, 'request_status': 'Complete', 'recipients': [{'number': '8801712345678', 'status': raw}]}}, '{}', '')
            with mock.patch.object(sms_alpha, '_call', return_value=rep) as m:
                j = self.c.post(self.base + f'/tasin-settings/sms/history/{row.pk}/refresh').json()
            self.assertEqual(j['deliveryState'], expect)
            self.assertEqual(m.call_args[0][0].get_method(), 'GET')
        self.assertEqual(self.used(), 1)   # reports do not use the SMS budget

    def test_connection_check_sends_nothing(self):
        bal = (200, {'error': 0, 'msg': 'Success', 'data': {'balance': '10.0'}}, '{}', '')
        with mock.patch.object(sms_alpha, '_call', return_value=bal):
            j = self.c.post(self.base + '/tasin-settings/sms/check').json()
        self.assertEqual(j['connection']['status'], 'connected'); self.assertEqual(self.used(), 0)

    # ---- secrecy / isolation
    def test_key_not_in_logs_or_stored_rows(self):
        leaky = (200, {'error': 400, 'msg': 'bad'}, f'{{"error":400,"echo":"{KEY}"}}'.replace(KEY, '***'), '')
        with self.assertLogs(level=logging.DEBUG) as cm, mock.patch.object(sms_alpha, '_call', return_value=leaky):
            logging.getLogger('rentals').info('probe')
            self.c.post(self.base + '/tasin-settings/sms/test')
        self.assertFalse(any(KEY in line for line in cm.output))
        row = SmsLog.objects.get()
        self.assertNotIn(KEY, row.api_response + row.error + row.message + row.api_msg)

    def test_scrub_removes_key_from_transport_errors(self):
        self.assertNotIn(KEY, sms_alpha._scrub(f'failed for {KEY}', KEY))

    def test_other_org_cannot_see_history(self):
        with mock.patch.object(sms_alpha, '_call', return_value=OK):
            self.c.post(self.base + '/tasin-settings/sms/test')
        org2 = Organization.objects.create(name='Other')
        u2 = User.objects.create_user('other_admin', password='x')
        Membership.objects.create(organization=org2, user=u2, role='admin')
        c2 = Client(); c2.force_login(u2)
        r = c2.get(f'/api/v1/orgs/{self.org.pk}/tasin-settings/sms/history')
        self.assertIn(r.status_code, (403, 404))

    def test_number_normalisation(self):
        n = sms_alpha.normalize_number
        self.assertEqual([n('01712345678'), n('+8801712345678'), n('8801712345678'), n('017 1234-5678')], ['8801712345678'] * 4)
        self.assertEqual([n('0212345678'), n(''), n('01212345678')], ['', '', ''])
