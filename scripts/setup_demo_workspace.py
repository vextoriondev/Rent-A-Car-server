"""Create the persistent QA / demo workspace: an ISOLATED SQLite database that holds only fictional data.

    venv\\Scripts\\python.exe scripts\\setup_demo_workspace.py <password for qa_admin>

* It never touches db.sqlite3, local_sms_test.sqlite3 or the production (Neon) database.
* The workspace has NO Alpha SMS key and no e-mail credentials, so nothing in it can send a real message.
* It refuses to run if the target already exists; the demo data is never recreated or deleted by this script.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / 'demo_workspace.sqlite3'

if len(sys.argv) != 2 or len(sys.argv[1]) < 8:
    sys.exit('usage: setup_demo_workspace.py <password, at least 8 characters>')
if TARGET.exists():
    sys.exit(f'{TARGET.name} already exists. The demo workspace is persistent and is never recreated.')

os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
os.environ.update(USE_SQLITE='1', SQLITE_PATH=str(TARGET), DJANGO_DEBUG='1', NOTICE_DELIVERY='off',
                  DJANGO_SETTINGS_MODULE='config.settings')
import django  # noqa: E402

django.setup()
from django.contrib.auth import get_user_model  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.db import connection, transaction  # noqa: E402

assert connection.vendor == 'sqlite' and Path(connection.settings_dict['NAME']) == TARGET, 'refusing: not the isolated demo database'
call_command('migrate', verbosity=0)

from rentals.models import CompanyProfile, Membership, Organization  # noqa: E402

with transaction.atomic():
    org = Organization.objects.create(pk=1, name='TASIN ENTERPRISE (QA DEMO)')   # the web app always works with organization 1
    CompanyProfile.objects.create(
        organization=org, company_name='TASIN ENTERPRISE (QA DEMO)', address='House 12, Road 5, Banani, Dhaka-1213',
        phone='+8801700000000', email='qa-demo@example.invalid', website='https://example.invalid',
        bin='QA-BIN-0000', tin='QA-TIN-0000', details='Fictional QA / demo workspace. Not production data.')
    user = get_user_model().objects.create_user('qa_admin', password=sys.argv[1], email='qa_admin@example.invalid')
    Membership.objects.create(organization=org, user=user, role='admin', is_super_admin=True)
print('demo workspace created:', TARGET)
