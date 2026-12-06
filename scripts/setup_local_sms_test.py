"""One-time setup of an ISOLATED local database for manual testing with the REAL Alpha SMS API.

    venv\\Scripts\\python.exe scripts\\setup_local_sms_test.py <login password>

It copies the saved (encrypted) Alpha key, test number, SMS history and the used-request count from db.sqlite3, then switches
SMS off in db.sqlite3 so the same test allowance cannot be spent from two databases. It creates demo records with no payments
and sends nothing. It refuses to run if the target exists, so the request counter can never be reset by running it again.
"""
import os
import shutil
import sqlite3
import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / 'db.sqlite3'
TARGET = ROOT / 'local_sms_test.sqlite3'

if len(sys.argv) != 2 or len(sys.argv[1]) < 8:
    sys.exit('usage: setup_local_sms_test.py <login password, at least 8 characters>')
if TARGET.exists():
    sys.exit(f'{TARGET.name} already exists. It holds the real SMS request count and is never recreated.')

src = sqlite3.connect(SOURCE.as_uri() + '?mode=ro', uri=True)
src.row_factory = sqlite3.Row
old = src.execute('select * from rentals_smsconfig where organization_id = 1').fetchone()
logs = [dict(r) for r in src.execute('select * from rentals_smslog where organization_id = 1')]
src.close()
if not old or not old['api_key_enc']:
    sys.exit('No saved Alpha API key was found in db.sqlite3.')

os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
os.environ.update(USE_SQLITE='1', SQLITE_PATH=str(TARGET), DJANGO_DEBUG='1', NOTICE_DELIVERY='off', DJANGO_SETTINGS_MODULE='config.settings')
import django  # noqa: E402

django.setup()
from django.contrib.auth import get_user_model  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.db import connection, transaction  # noqa: E402

assert connection.vendor == 'sqlite' and Path(connection.settings_dict['NAME']) == TARGET, 'refusing: not the isolated local database'
call_command('migrate', verbosity=0)

from rentals.models import (CompanyProfile, FinancialAccount, FinancialEvent, FinancialNotification, Membership, NotifySettings,  # noqa: E402
                            Organization, Party, PartyDetail, SmsConfig, SmsLog, Vehicle)
from rentals.services import finance as fin, sms_alpha  # noqa: E402

with transaction.atomic():
    org = Organization.objects.create(pk=1, name='TASIN ENTERPRISE')          # the web app always works with organization 1
    CompanyProfile.objects.create(organization=org, company_name='TASIN ENTERPRISE')
    user = get_user_model().objects.create_user('localadmin', password=sys.argv[1])
    Membership.objects.create(organization=org, user=user, role='admin', is_super_admin=True)
    # Demo records. Driver and client have NO mobile number: the tester types an approved one on screen.
    driver = Party.objects.create(organization=org, kind='driver', name='Karim Mia (DEMO)', phone='')
    PartyDetail.objects.update_or_create(party=driver, defaults={'monthly_salary': Decimal('18000')})
    client = Party.objects.create(organization=org, kind='customer', name='Rahim Traders (DEMO)', phone='')
    PartyDetail.objects.get_or_create(party=client)
    owner = Party.objects.create(organization=org, kind='owner', name='Abdul Owner (DEMO)', phone='')
    Vehicle.objects.create(organization=org, owner=owner, registration='DHAKA METRO GA 11-2233')
    FinancialAccount.objects.create(organization=org, account_id='ACC-001', name='Cash in Hand (DEMO)', account_type='Cash',
                                    opening_balance=100000, current_balance=100000)
    fin.set_opening_balance(org, client, user, 'receivable', Decimal('30000'), description='Opening due (DEMO)')
    fin.set_opening_balance(org, owner, user, 'payable', Decimal('20000'), description='Opening payable (DEMO)')
    assert not FinancialEvent.objects.exists() and not FinancialNotification.objects.exists(), 'demo setup must not queue messages'

    cfg = SmsConfig.objects.create(
        organization=org, api_key_enc=old['api_key_enc'], test_recipient=old['test_recipient'], sender_id=old['sender_id'],
        enabled=True, mode='test', max_requests=old['max_requests'], requests_used=old['requests_used'],
        test_routing='approved', approved_numbers=[old['test_recipient']] if old['test_recipient'] else [])
    NotifySettings.objects.create(organization=org, email_enabled=True, admin_phone=old['test_recipient'])
    known = {f.attname for f in SmsLog._meta.concrete_fields}
    for row in logs:                                                          # keep the record of the request already used
        created = row.pop('created_at', None)
        keep = {k: v for k, v in row.items() if k in known and k not in ('id', 'duty_id', 'organization_id')}
        item = SmsLog.objects.create(organization=org, **keep)
        if created:
            SmsLog.objects.filter(pk=item.pk).update(created_at=created + '+00:00')

assert sms_alpha.get_api_key(cfg)[0], 'the saved key could not be decrypted'

# one test allowance, one place: switch SMS off in the old local database (backup first; the counter there is left as it was)
backup = ROOT / 'db.sqlite3.before-local-sms-test.bak'
shutil.copy2(SOURCE, backup)
src = sqlite3.connect(SOURCE)
src.execute('update rentals_smsconfig set enabled = 0 where organization_id = 1')
src.commit()
src.close()

cfg.refresh_from_db()
print(f'created {TARGET.name}: login localadmin | SMS used {cfg.requests_used} of {cfg.max_requests} | approved numbers {cfg.approved_numbers}')
print(f'history rows copied: {SmsLog.objects.count()} | queued notifications: {FinancialNotification.objects.count()}')
print(f'SMS switched off in db.sqlite3 (backup: {backup.name})')
