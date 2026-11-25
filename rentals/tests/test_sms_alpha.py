"""Client booking + driver assignment SMS (Alpha). Only the HTTP transport is mocked; no real SMS is ever sent from these tests.
All people and numbers below are synthetic."""
import json
import logging
from unittest import mock
from urllib.parse import unquote_plus
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase, Client, override_settings
from ..models import Duty, Organization, Membership, Party, SmsConfig, SmsLog, Vehicle
from ..services import sms_alpha

User = get_user_model()
KEY = 'TESTKEY-abcdef-123456'
TEST_NO, CLIENT_NO, DRV1_NO, DRV2_NO = '8801700000999', '8801711000001', '8801711000002', '8801711000003'


class Alpha:
    """Stand-in for the Alpha HTTP call. Records every send as its form fields."""
    def __init__(self, reply=None):
        self.sends, self.gets, self.reply, self.n = [], [], reply, 4000

    def __call__(self, req, key):
        if req.get_method() == 'POST':
            self.sends.append({k: unquote_plus(v) for k, v in (x.split('=', 1) for x in req.data.decode().split('&'))})
            if self.reply:
                return self.reply
            self.n += 1
            return (200, {'error': 0, 'msg': 'Request successfully submitted', 'data': {'request_id': self.n}}, '{"error":0}', '')
        self.gets.append(req.full_url)
        return self.reply or (200, {'error': 0, 'msg': 'Success', 'data': {'balance': '25.5000'}}, '{}', '')

    def to(self):
        return [s['to'] for s in self.sends]


@override_settings(ALPHA_SMS_API_KEY=KEY)
class SmsBase(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name='SMS Org')
        self.admin = User.objects.create_user('sms_admin', password='x')
        Membership.objects.create(organization=self.org, user=self.admin, role='admin', is_super_admin=True)
        self.c = Client()
        self.c.force_login(self.admin)
        self.base = f'/api/v1/orgs/{self.org.pk}'
        self.client_p = Party.objects.create(organization=self.org, kind='customer', name='Rahim Uddin (DEMO)', phone='01711000001')
        self.drv1 = Party.objects.create(organization=self.org, kind='driver', name='Karim Mia (DEMO)', phone='01711000002')
        self.drv2 = Party.objects.create(organization=self.org, kind='driver', name='Jabbar Ali (DEMO)', phone='+8801711000003')
        owner = Party.objects.create(organization=self.org, kind='owner', name='Demo Owner', phone='01788880000')
        self.veh = str(Vehicle.objects.create(organization=self.org, owner=owner, registration='DHAKA METRO GA 11-2233').pk)
        self.cfg(enabled=True, mode='test', test_recipient='01700000999')
        self.alpha = Alpha()

    def cfg(self, **kw):
        r = self.c.put(self.base + '/tasin-settings/sms', json.dumps(kw), content_type='application/json')
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def duty(self, driver=None, client='default', date='2026-12-25', check=True, **kw):
        body = {'date': date, 'client_id': str(self.client_p.pk) if client == 'default' else (client or ''), 'client_name': 'Rahim Uddin (DEMO)',
                'vehicle_id': self.veh, 'vehicle_reg': 'DHAKA METRO GA 11-2233', 'driver_id': str(driver.pk) if driver else '',
                'driver_name': driver.name if driver else '', 'pickup_location': 'Gulshan 2', 'destination': 'Airport', 'start_time': '09:30',
                'duty_type': 'Daily', 'status': 'Scheduled', 'agreed_rent': 1000}
        body.update(kw)
        with mock.patch.object(sms_alpha, '_call', self.alpha), self.captureOnCommitCallbacks(execute=True):
            r = self.c.post(self.base + '/tasin-duties', json.dumps(body), content_type='application/json')
        if check:
            self.assertEqual(r.status_code, 200, r.content)
        return r

    def edit(self, duty_pk, driver=None, **kw):
        d = next(x for x in self.c.get(self.base + '/tasin-duties').json() if x['id'] == str(duty_pk))
        body = {'date': d['date'], 'client_id': d['clientId'], 'client_name': d['clientName'], 'vehicle_id': d['vehicleId'], 'vehicle_reg': d['vehicleReg'],
                'driver_id': str(driver.pk) if driver else d['driverId'], 'driver_name': driver.name if driver else d['driverName'],
                'pickup_location': d['pickupLocation'], 'destination': d['destination'], 'start_time': d['startTime'], 'duty_type': d['dutyType'],
                'status': d['status'], 'agreed_rent': d['agreedRent']}
        body.update(kw)
        with mock.patch.object(sms_alpha, '_call', self.alpha), self.captureOnCommitCallbacks(execute=True):
            r = self.c.put(self.base + f'/tasin-duties/{duty_pk}', json.dumps(body), content_type='application/json')
        self.assertEqual(r.status_code, 200, r.content)
        return r

    def used(self):
        return SmsConfig.objects.get(organization=self.org).requests_used

    def logs(self, **kw):
        return SmsLog.objects.filter(organization=self.org, **kw)


# ── event rules (scenarios 1-5, 9) ───────────────────────────────────────────
class EventRuleTests(SmsBase):
    def test_1_booking_without_driver_sends_client_only(self):
        self.duty()
        self.assertEqual(len(self.alpha.sends), 1)
        row = self.logs().get()
        self.assertEqual((row.event, row.recipient_type, row.state, row.mode), ('client_booking', 'client', 'submitted', 'test'))
        msg = row.message
        self.assertEqual(msg, 'TASIN ENTERPRISE: Dear Rahim Uddin (DEMO), your booking DTY-001 is confirmed. Vehicle: DHAKA METRO GA 11-2233. Date: 25 Dec 2026, Time: 09:30. Thank you.')
        for bad in ('Driver', 'None', 'undefined', 'null', 'N/A', '{', '}', '[', ']'):
            self.assertNotIn(bad, msg)

    def test_2_booking_with_driver_sends_exactly_one_client_and_one_driver(self):
        self.duty(driver=self.drv1)
        self.assertEqual(len(self.alpha.sends), 2)
        c, d = self.logs(event='client_booking').get(), self.logs(event='driver_assignment').get()
        self.assertIn('Vehicle: DHAKA METRO GA 11-2233. Driver: Karim Mia (DEMO), 01711000002. Date: 25 Dec 2026', c.message)
        self.assertEqual(d.message, 'TASIN ENTERPRISE: Dear Karim Mia (DEMO), new duty DTY-001 assigned. Client: Rahim Uddin (DEMO). Vehicle: DHAKA METRO GA 11-2233. '
                                    'Date: 25 Dec 2026, Time: 09:30. Pickup: Gulshan 2. Destination: Airport.')
        self.assertEqual((d.recipient_type, d.recipient_name, d.intended_number), ('driver', 'Karim Mia (DEMO)', DRV1_NO))
        self.assertEqual((c.intended_number, c.recipient_name), (CLIENT_NO, 'Rahim Uddin (DEMO)'))
        self.assertEqual(self.used(), 2)

    def test_3_driver_assigned_after_creation_notifies_driver_only(self):
        pk = self.duty().json()['id']
        self.assertEqual(len(self.alpha.sends), 1)
        self.edit(pk, driver=self.drv1)
        self.assertEqual(len(self.alpha.sends), 2)
        self.assertEqual(self.logs(event='driver_assignment').get().intended_number, DRV1_NO)
        self.assertEqual(self.logs(event='client_booking').count(), 1)    # the client was not messaged again

    def test_4_replaced_driver_notifies_only_the_new_driver(self):
        pk = self.duty(driver=self.drv1).json()['id']
        self.alpha.sends.clear()
        self.edit(pk, driver=self.drv2)
        self.assertEqual(len(self.alpha.sends), 1)
        row = self.logs(event='driver_assignment').order_by('-id').first()
        self.assertEqual((row.recipient_name, row.intended_number), ('Jabbar Ali (DEMO)', DRV2_NO))
        self.assertEqual(self.logs(event='client_booking').count(), 1)

    def test_5_same_driver_or_other_edits_send_nothing(self):
        pk = self.duty(driver=self.drv1).json()['id']
        self.alpha.sends.clear()
        self.edit(pk, driver=self.drv1)                              # same driver saved again
        self.edit(pk, pickup_location='Banani', agreed_rent=1200)    # unrelated fields
        self.c.get(self.base + '/tasin-duties'); self.c.get(self.base + '/tasin-settings/sms/history')   # views
        self.assertEqual(self.alpha.sends, [])
        self.assertEqual(self.logs().count(), 2)

    def test_9_failed_booking_sends_nothing(self):
        self.duty(driver=self.drv1)
        before = (len(self.alpha.sends), self.logs().count())
        r = self.duty(driver=self.drv1, check=False)                 # same vehicle + driver + date: 409 conflict
        self.assertEqual(r.status_code, 409)
        r = self.duty(check=False, agreed_rent=-5, date='2026-12-26')
        self.assertNotEqual(r.status_code, 200)
        self.assertEqual((len(self.alpha.sends), self.logs().count()), before)

    def test_unconfirmed_duty_is_not_a_confirmed_booking(self):
        self.duty(status='Cancelled'); self.duty(status='Completed', date='2026-12-26')
        self.assertEqual((self.alpha.sends, self.logs().count()), ([], 0))


# ── recipients (6-8, 13, 20) ─────────────────────────────────────────────────
class RecipientTests(SmsBase):
    def test_6_client_without_number_is_skipped_with_reason_duty_still_created(self):
        Party.objects.filter(pk=self.client_p.pk).update(phone='')
        r = self.duty(driver=self.drv1)
        self.assertEqual(r.status_code, 200)
        c = self.logs(event='client_booking').get()
        self.assertEqual(c.state, 'skipped'); self.assertIn('no mobile number', c.error)
        self.assertEqual(len(self.alpha.sends), 1)            # the driver still got theirs

    def test_7_driver_without_number_is_skipped(self):
        Party.objects.filter(pk=self.drv1.pk).update(phone='')
        self.duty(driver=self.drv1)
        d = self.logs(event='driver_assignment').get()
        self.assertEqual(d.state, 'skipped'); self.assertIn('no mobile number', d.error)
        self.assertEqual(len(self.alpha.sends), 1)

    def test_8_invalid_numbers_are_skipped_never_replaced(self):
        for i, bad in enumerate(('12345', '01212345678', 'abc', '0171100')):
            SmsLog.objects.all().delete()
            Party.objects.filter(pk=self.client_p.pk).update(phone=bad)
            self.alpha.sends.clear()
            self.duty(date=f'2027-01-{10 + i:02d}')
            row = self.logs().get()
            self.assertEqual(row.state, 'skipped', bad); self.assertIn('not a valid', row.error)
            self.assertEqual(self.alpha.sends, [])

    def test_number_formats(self):
        n = sms_alpha.normalize_number
        for raw in ('01711000001', '8801711000001', '+8801711000001', '+880 1711-000001', '008801711000001', ' 017 1100 0001 '):
            self.assertEqual(n(raw), CLIENT_NO, raw)
        for raw in ('', '1711000001', '0171100000', '+8801011000001', '88017110000011', 'hello'):
            self.assertEqual(n(raw), '', raw)

    def test_no_registered_party_means_skip_not_fallback(self):
        self.duty(client='', driver=self.drv1)     # a client typed by name only: no registered record, no number
        c = self.logs(event='client_booking').get()
        self.assertEqual(c.state, 'skipped'); self.assertIn('No registered client', c.error)
        self.assertEqual(self.alpha.to(), [TEST_NO])    # only the driver's message, redirected to the test number

    def test_13_test_mode_redirects_everything_to_the_test_number(self):
        self.duty(driver=self.drv1)
        self.assertEqual(self.alpha.to(), [TEST_NO, TEST_NO])
        for real in (CLIENT_NO, DRV1_NO):
            self.assertNotIn(real, self.alpha.to())      # real numbers appear only inside message text, never as a destination
        self.assertEqual({r.recipient for r in self.logs()}, {TEST_NO})
        self.assertEqual({r.mode for r in self.logs()}, {'test'})

    def test_20_other_organization_data_is_never_used(self):
        org2 = Organization.objects.create(name='Other')
        foreign = Party.objects.create(organization=org2, kind='customer', name='Foreign Client', phone='01799999999')
        self.duty(client=str(foreign.pk))            # create_duty only resolves parties of its own organization
        self.assertEqual(self.logs(event='client_booking').get().state, 'skipped')
        self.assertNotIn('8801799999999', self.alpha.to())
        d = Duty.objects.get(organization=self.org)  # even if a foreign party were linked to the row, the service refuses it
        Duty.objects.filter(pk=d.pk).update(client=foreign)
        SmsLog.objects.all().delete()
        with mock.patch.object(sms_alpha, '_call', self.alpha):
            sms_alpha.on_duty_created(d.pk)
        self.assertEqual(self.logs().get().state, 'skipped'); self.assertEqual(self.alpha.sends, [])

    def test_wrong_kind_party_is_refused(self):
        owner = Party.objects.create(organization=self.org, kind='owner', name='An Owner', phone='01788888888')
        pk = int(self.duty().json()['id'])
        Duty.objects.filter(pk=pk).update(driver=owner)
        with mock.patch.object(sms_alpha, '_call', self.alpha):
            sms_alpha.on_driver_assigned(pk, owner.pk)
        self.assertEqual(self.logs(event='driver_assignment').get().state, 'skipped')
        self.assertEqual(self.alpha.to(), [TEST_NO])  # only the client's (redirected) message


# ── modes, switches, live guard (14-16, 19) ──────────────────────────────────
class ModeTests(SmsBase):
    def test_14_disabled_mode_and_master_switch_send_nothing(self):
        for i, body in enumerate(({'mode': 'disabled'}, {'enabled': False, 'mode': 'test'})):
            SmsLog.objects.all().delete(); self.alpha.sends.clear()
            self.cfg(**body)
            self.duty(driver=self.drv1, date=f'2027-02-0{i + 1}')
            self.assertEqual(self.alpha.sends, [])
            rows = list(self.logs())
            self.assertEqual({r.state for r in rows}, {'skipped'}); self.assertTrue(all('switched off' in r.error for r in rows))
        self.assertEqual(self.used(), 0)

    def test_defaults_are_disabled_and_live_is_never_on(self):
        j = sms_alpha.view(sms_alpha.get_config(Organization.objects.create(name='Fresh')))
        self.assertEqual((j['enabled'], j['mode'], j['effectiveMode']), (False, 'disabled', 'disabled'))

    def test_16_notification_toggles(self):
        self.cfg(notify_client_booking=False)
        self.duty(driver=self.drv1)
        self.assertEqual(self.alpha.to(), [TEST_NO]); self.assertEqual(self.logs(event='client_booking').get().state, 'skipped')
        SmsLog.objects.all().delete(); self.alpha.sends.clear()
        self.cfg(notify_client_booking=True, notify_driver_assignment=False)
        self.duty(driver=self.drv2, date='2027-03-01')
        self.assertEqual(len(self.alpha.sends), 1)
        self.assertEqual(self.logs(event='driver_assignment').get().state, 'skipped')

    @override_settings(SMS_LIVE_ALLOWED=False)
    def test_live_is_locked_unless_the_server_allows_it(self):
        r = self.c.put(self.base + '/tasin-settings/sms', json.dumps({'mode': 'live', 'confirm_live': sms_alpha.LIVE_PHRASE}), content_type='application/json')
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.c.get(self.base + '/tasin-settings/sms').json()['mode'], 'test')

    @override_settings(SMS_LIVE_ALLOWED=True)
    def test_live_needs_exact_confirmation_and_super_admin(self):
        def put(c, body):
            return c.put(self.base + '/tasin-settings/sms', json.dumps(body), content_type='application/json')
        self.assertEqual(put(self.c, {'mode': 'live'}).status_code, 422)
        self.assertEqual(put(self.c, {'mode': 'live', 'confirm_live': 'yes'}).status_code, 422)
        plain = User.objects.create_user('plain_admin', password='x')
        Membership.objects.create(organization=self.org, user=plain, role='admin')
        c2 = Client(); c2.force_login(plain)
        self.assertEqual(put(c2, {'mode': 'live', 'confirm_live': sms_alpha.LIVE_PHRASE}).status_code, 403)
        self.assertEqual(self.c.get(self.base + '/tasin-settings/sms').json()['mode'], 'test')
        j = put(self.c, {'mode': 'live', 'confirm_live': sms_alpha.LIVE_PHRASE}).json()
        self.assertEqual((j['mode'], j['effectiveMode']), ('live', 'live')); self.assertTrue(j['liveConfirmedAt'])
        j = put(self.c, {'mode': 'test'}).json()      # leaving live clears the confirmation
        self.assertIsNone(j['liveConfirmedAt'])

    @override_settings(SMS_LIVE_ALLOWED=True)
    def test_15_live_mode_resolves_real_recipients_with_mocked_http(self):
        self.cfg(mode='live', confirm_live=sms_alpha.LIVE_PHRASE)
        pk = int(self.duty(driver=self.drv1).json()['id'])
        self.assertEqual(sorted(self.alpha.to()), sorted([CLIENT_NO, DRV1_NO]))
        self.assertNotIn(TEST_NO, self.alpha.to())
        self.assertEqual({r.mode for r in self.logs()}, {'live'})
        self.alpha.sends.clear(); self.edit(pk, driver=self.drv2)
        self.assertEqual(self.alpha.to(), [DRV2_NO])      # "+8801..." stored format is normalised

    @override_settings(SMS_LIVE_ALLOWED=True)
    def test_live_has_no_six_cap_but_still_counts(self):
        self.cfg(mode='live', confirm_live=sms_alpha.LIVE_PHRASE)
        SmsConfig.objects.filter(organization=self.org).update(requests_used=6)
        self.duty()
        self.assertEqual(len(self.alpha.sends), 1); self.assertEqual(self.used(), 7)

    @override_settings(SMS_LIVE_ALLOWED=False)
    def test_live_mode_row_without_server_unlock_still_sends_nothing(self):
        SmsConfig.objects.filter(organization=self.org).update(mode='live', live_confirmed_at='2026-01-01T00:00:00Z')
        self.duty(driver=self.drv1)
        self.assertEqual(self.alpha.sends, [])
        self.assertTrue(all('not active' in r.error for r in self.logs()))

    def test_19_six_request_limit_survives_and_blocks(self):
        SmsConfig.objects.filter(organization=self.org).update(requests_used=5)
        self.duty(driver=self.drv1)          # two messages, one attempt left
        self.assertEqual(len(self.alpha.sends), 1); self.assertEqual(self.used(), 6)
        self.assertEqual(sorted(r.state for r in self.logs()), ['skipped', 'submitted'])
        self.assertIn('limit', self.logs(state='skipped').get().error)
        self.alpha.sends.clear()
        self.duty(date='2027-04-01')
        self.assertEqual(self.alpha.sends, []); self.assertEqual(self.used(), 6)
        self.assertEqual(self.c.post(self.base + '/tasin-settings/sms/test').status_code, 422)
        j = self.c.get(self.base + '/tasin-settings/sms').json()
        self.assertEqual((j['requestsUsed'], j['remaining'], j['maxRequests']), (6, 0, 6))

    def test_config_changes_never_reset_the_counter(self):
        self.duty()
        self.cfg(mode='disabled'); self.cfg(mode='test', test_recipient='01700000888', enabled=True)
        self.assertEqual(self.used(), 1)

    def test_cap_cannot_be_raised_by_editing_max(self):
        SmsConfig.objects.filter(organization=self.org).update(max_requests=100, requests_used=6)
        self.duty()
        self.assertEqual(self.alpha.sends, [])


# ── provider failures, duplicates (10-12) ────────────────────────────────────
class ReliabilityTests(SmsBase):
    def test_10_alpha_failure_is_recorded_and_never_blocks_or_retries(self):
        self.alpha.reply = (200, {'error': 405, 'msg': 'Authorization required'}, '{"error":405}', '')
        r = self.duty(driver=self.drv1)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(self.alpha.sends), 2)           # one attempt each, no retry
        rows = list(self.logs())
        self.assertEqual({x.state for x in rows}, {'rejected'}); self.assertTrue(all('error 405' in x.error for x in rows))
        self.assertEqual(self.used(), 2)                      # failed attempts count

    def test_timeout_is_uncertain_and_not_retried(self):
        self.alpha.reply = (None, None, '', 'Could not reach Alpha SMS: timed out')
        self.duty()
        self.assertEqual(len(self.alpha.sends), 1)
        row = self.logs().get()
        self.assertEqual(row.state, 'rejected'); self.assertIn('Outcome uncertain', row.error); self.assertIn('not retried', row.error)

    def test_11_insufficient_balance(self):
        self.alpha.reply = (200, {'error': 417, 'msg': 'Insufficient balance'}, '{"error":417}', '')
        self.duty()
        row = self.logs().get()
        self.assertEqual((row.state, row.api_error_code), ('rejected', 417)); self.assertIn('Insufficient balance', row.error)

    def test_unexpected_exception_does_not_break_the_duty(self):
        with mock.patch.object(sms_alpha, '_event', side_effect=RuntimeError('boom')):
            r = self.duty(driver=self.drv1)
        self.assertEqual(r.status_code, 200)

    def test_12_duplicate_events_produce_one_sms(self):
        pk = int(self.duty(driver=self.drv1).json()['id'])
        self.assertEqual(len(self.alpha.sends), 2)
        with mock.patch.object(sms_alpha, '_call', self.alpha):
            self.assertEqual(sms_alpha.on_duty_created(pk), [None, None])        # replayed event
            self.assertEqual(sms_alpha.on_driver_assigned(pk, self.drv1.pk), [None])
        self.assertEqual(len(self.alpha.sends), 2); self.assertEqual(self.logs().count(), 2)

    def test_12_database_refuses_a_second_row_for_the_same_event(self):
        pk = int(self.duty().json()['id'])
        row = self.logs().get()
        with self.assertRaises(IntegrityError), transaction.atomic():
            SmsLog.objects.create(organization=self.org, event='client_booking', dedupe_key=row.dedupe_key)
        # a different driver on the same duty is a different event
        SmsLog.objects.create(organization=self.org, event='driver_assignment', dedupe_key=f'driver_assignment:{pk}:{self.drv1.pk}')
        SmsLog.objects.create(organization=self.org, event='driver_assignment', dedupe_key=f'driver_assignment:{pk}:{self.drv2.pk}')

    def test_sender_id_only_when_configured(self):
        self.duty()
        self.assertNotIn('sender_id', self.alpha.sends[0])
        self.cfg(sender_id='TASINENT')
        self.duty(date='2027-05-01')
        self.assertEqual(self.alpha.sends[-1]['sender_id'], 'TASINENT')
        r = self.c.put(self.base + '/tasin-settings/sms', json.dumps({'sender_id': 'bad<id>'}), content_type='application/json')
        self.assertEqual(r.status_code, 422)

    def test_documented_request_format_and_balance(self):
        with mock.patch.object(sms_alpha, '_call', self.alpha):
            self.assertEqual(self.c.post(self.base + '/tasin-settings/sms/test').status_code, 200)
            j = self.c.post(self.base + '/tasin-settings/sms/check').json()
        self.assertEqual(j['connection']['status'], 'connected'); self.assertEqual(j['balance'], '25.5000')
        self.assertEqual(self.alpha.sends[0]['to'], TEST_NO); self.assertEqual(self.alpha.sends[0]['api_key'], KEY)
        self.assertTrue(self.alpha.gets[0].startswith('https://api.sms.net.bd/user/balance/'))
        self.assertEqual(self.used(), 1)                       # the balance check is not an SMS request

    def test_test_sms_needs_test_mode(self):
        self.cfg(mode='disabled')
        self.assertEqual(self.c.post(self.base + '/tasin-settings/sms/test').status_code, 422)


# ── templates (17) ───────────────────────────────────────────────────────────
class TemplateTests(SmsBase):
    def pv(self, kind, template=''):
        return self.c.post(self.base + '/tasin-settings/sms/preview', json.dumps({'kind': kind, 'template': template}), content_type='application/json').json()

    def test_17_default_previews_and_counts(self):
        p = self.pv('client')
        self.assertIn('Driver: Karim Mia, 01711000002.', p['text']); self.assertNotIn('Driver', p['textNoDriver'])
        self.assertEqual((p['encoding'], p['chars'], p['unknown']), ('GSM-7', len(p['text']), []))
        self.assertEqual(p['segments'], 1 if len(p['text']) <= 160 else 2)
        self.assertIn('Pickup: Gulshan 2, Dhaka.', self.pv('driver')['text'])

    def test_17_unknown_placeholders_are_flagged_and_rejected(self):
        self.assertEqual(self.pv('client', 'Hi {client_name} {secret_field}')['unknown'], ['secret_field'])
        r = self.c.put(self.base + '/tasin-settings/sms', json.dumps({'client_template': 'Hi {client_name} {client_phone}'}), content_type='application/json')
        self.assertEqual(r.status_code, 422); self.assertIn('client_phone', r.json()['detail'])

    def test_17_save_edit_and_use_custom_template_with_bangla(self):
        tpl = 'TASIN ENTERPRISE: প্রিয় {client_name}, আপনার বুকিং {booking_reference} নিশ্চিত। গাড়ি: {vehicle_registration}[, চালক: {driver_name}]।'
        self.assertEqual(self.cfg(client_template=tpl)['clientTemplate'], tpl)
        p = self.pv('client', tpl)
        self.assertEqual(p['encoding'], 'Unicode'); self.assertEqual(p['segments'], 1 if p['chars'] <= 70 else 2)
        self.duty(driver=self.drv1)
        msg = self.logs(event='client_booking').get().message
        self.assertEqual(msg, 'TASIN ENTERPRISE: প্রিয় Rahim Uddin (DEMO), আপনার বুকিং DTY-001 নিশ্চিত। গাড়ি: DHAKA METRO GA 11-2233, চালক: Karim Mia (DEMO)।')
        self.assertEqual(self.alpha.sends[0]['msg'], msg)
        self.assertEqual(self.cfg(client_template='')['clientTemplate'], sms_alpha.DEFAULT_TEMPLATES['client'])   # blank restores the default

    def test_17_segments(self):
        s = sms_alpha.sms_stats
        self.assertEqual((s('a' * 160)['segments'], s('a' * 161)['segments'], s('a' * 306)['segments'], s('a' * 307)['segments']), (1, 2, 2, 3))
        self.assertEqual((s('অ' * 70)['segments'], s('অ' * 71)['segments']), (1, 2))
        self.assertEqual(s('{' * 81)['segments'], 2)     # GSM extension characters count twice
        self.assertTrue(s('a' * 801)['tooLong'])

    def test_render_never_outputs_null_like_values(self):
        out = sms_alpha.render('A {client_name} B {driver_name}[ C {pickup_time}] D', {'client_name': None, 'driver_name': '', 'pickup_time': ''})
        self.assertEqual(out, 'A N/A B N/A D')
        for bad in ('None', 'undefined', 'null'):
            self.assertNotIn(bad, out)

    def test_too_long_template_rejected(self):
        r = self.c.put(self.base + '/tasin-settings/sms', json.dumps({'driver_template': 'x' * 801}), content_type='application/json')
        self.assertEqual(r.status_code, 422)


# ── history, delivery, security, permissions (18, 20) ────────────────────────
class HistoryAndSecurityTests(SmsBase):
    def test_18_history_fields_filters_and_delivery_report(self):
        self.duty(driver=self.drv1)
        Party.objects.filter(pk=self.client_p.pk).update(phone='')
        self.duty(driver=self.drv2, date='2027-01-05')
        h = self.c.get(self.base + '/tasin-settings/sms/history').json()
        self.assertEqual(len(h), 4)
        keys = {'id', 'createdAt', 'event', 'dutyId', 'recipientType', 'recipientName', 'intendedNumber', 'recipient', 'mode', 'message', 'requestId', 'status', 'deliveryState', 'error'}
        self.assertTrue(keys <= set(h[0]))

        def get(q):
            return self.c.get(self.base + '/tasin-settings/sms/history?' + q).json()
        self.assertEqual({r['recipientType'] for r in get('recipient_type=driver')}, {'driver'})
        self.assertEqual(len(get('event=client_booking')), 2)
        self.assertEqual(len(get('status=skipped')), 1); self.assertEqual(len(get('status=unknown')), 3)
        self.assertEqual({r['dutyId'] for r in get('booking=DTY-002')}, {'DTY-002'})
        self.assertEqual(len(get('date_from=2999-01-01')), 0); self.assertEqual(len(get('date_to=2999-01-01')), 4)
        self.assertEqual(sorted(r['recipientType'] for r in get('q=Jabbar')), ['client', 'driver'])   # search also reads the message text (the client's mentions the driver)
        self.assertEqual(len([r for r in get('q=Jabbar') if r['recipientName'].startswith('Jabbar')]), 1)
        self.assertEqual(sms_alpha.local_number('8801711000002'), '01711000002')
        row = next(r for r in h if r['requestId'])      # submitted is not delivered until Alpha says so

        def rep(s):
            return (200, {'error': 0, 'msg': 'Success', 'data': {'request_id': 1, 'request_status': 'Complete', 'recipients': [{'number': TEST_NO, 'status': s}]}}, '{}', '')
        for raw, status in (('Delivered', 'delivered'), ('Failed', 'failed'), ('Sent', 'submitted'), ('weird', 'unknown')):
            with mock.patch.object(sms_alpha, '_call', return_value=rep(raw)):
                j = self.c.post(self.base + f"/tasin-settings/sms/history/{row['id']}/refresh").json()
            self.assertEqual(j['status'], status, raw)
        self.assertEqual(self.used(), 3)                      # delivery reports never use the SMS budget

    def test_api_key_never_leaks(self):
        self.cfg(api_key='SECRET-DB-KEY-999')
        with self.assertLogs(level=logging.DEBUG) as cm:
            logging.getLogger('rentals').info('probe')
            self.duty(driver=self.drv1)
            blob = ''.join(self.c.get(self.base + p).content.decode() for p in ('/tasin-settings/sms', '/tasin-settings/sms/history'))
        for secret in (KEY, 'SECRET-DB-KEY-999'):
            self.assertNotIn(secret, blob); self.assertFalse(any(secret in line for line in cm.output))
            for r in self.logs():
                self.assertNotIn(secret, ' '.join([r.api_response, r.error, r.message, r.api_msg]))
        self.assertNotIn('SECRET-DB-KEY-999', SmsConfig.objects.get(organization=self.org).api_key_enc)
        self.assertEqual(sms_alpha._scrub(f'x {KEY} y', KEY), 'x *** y')

    def test_20_other_organization_and_roles(self):
        self.duty(driver=self.drv1)
        org2 = Organization.objects.create(name='Other Org')
        u2 = User.objects.create_user('other_admin', password='x')
        Membership.objects.create(organization=org2, user=u2, role='admin', is_super_admin=True)
        c2 = Client(); c2.force_login(u2)
        for method, path in (('get', '/tasin-settings/sms'), ('get', '/tasin-settings/sms/history'), ('post', '/tasin-settings/sms/test'), ('post', '/tasin-settings/sms/check')):
            self.assertIn(getattr(c2, method)(self.base + path).status_code, (403, 404), path)
        self.assertEqual(c2.get(f'/api/v1/orgs/{org2.pk}/tasin-settings/sms/history').json(), [])   # their own history shows none of ours
        row = self.logs().first()
        self.assertEqual(c2.post(f'/api/v1/orgs/{org2.pk}/tasin-settings/sms/history/{row.pk}/refresh').status_code, 404)
        staff = User.objects.create_user('plain_staff', password='x')
        Membership.objects.create(organization=self.org, user=staff, role='staff')
        c3 = Client(); c3.force_login(staff)
        for method, path in (('get', '/tasin-settings/sms'), ('get', '/tasin-settings/sms/history'), ('post', '/tasin-settings/sms/test')):
            self.assertEqual(getattr(c3, method)(self.base + path).status_code, 403, path)
        self.assertEqual(c3.put(self.base + '/tasin-settings/sms', json.dumps({'enabled': False}), content_type='application/json').status_code, 403)
