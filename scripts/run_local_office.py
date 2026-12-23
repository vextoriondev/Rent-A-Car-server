"""Start this checkout against its own loopback PostgreSQL cluster. No shared database or providers."""
import argparse
import os
from pathlib import Path
import secrets
import shutil
from http.client import HTTPConnection, HTTPException
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / '.local-run' / 'office'
DATA = STATE / 'data'
PORT = 56377
USER = 'office_local'


def start_postgres():
    binary = shutil.which('pg_ctl') or Path('C:/Program Files/PostgreSQL/17/bin/pg_ctl.exe')
    tools = Path(binary).parent
    suffix = '.exe' if os.name == 'nt' else ''
    STATE.mkdir(parents=True, exist_ok=True)
    secret = STATE / 'postgres.key'
    if not DATA.exists():
        if not secret.exists():
            with secret.open('x', encoding='ascii') as f:
                f.write(secrets.token_hex(32))
        subprocess.run([tools / ('initdb' + suffix), '-D', DATA, '-U', USER, '--auth=scram-sha-256',
                        '--pwfile', secret, '--encoding=UTF8', '--locale=C'], check=True)
    password = secret.read_text(encoding='ascii').strip()
    if not password.isalnum():
        raise SystemExit('Invalid local database key.')
    ctl = [tools / ('pg_ctl' + suffix), '-D', DATA]
    if subprocess.run([*ctl, 'status'], stdout=subprocess.DEVNULL).returncode:
        subprocess.run([*ctl, '-l', STATE / 'postgres.log', '-o', f'-h 127.0.0.1 -p {PORT}',
                        '-w', 'start'], check=True)
    return password


def check_local_port():
    """Recognize a verified local instance. Never stop or reuse an unknown listener."""
    if os.environ.get('RUN_MAIN') == 'true':
        return
    client = HTTPConnection('127.0.0.1', 8000, timeout=3)
    try:
        client.connect()
        client.request('GET', '/healthz')
        response = client.getresponse()
        if response.status == 200 and response.getheader('X-Local-Office') == '1':
            print('Local Office API is already running at http://127.0.0.1:8000/')
            raise SystemExit(0)
    except ConnectionRefusedError:
        return
    except (OSError, HTTPException) as error:
        raise SystemExit(f'Cannot verify the service on port 8000: {error}') from error
    finally:
        client.close()
    raise SystemExit('Port 8000 is occupied by another service. Check the listener before starting Django.')


def configure_runserver(options):
    """Use the existing local workspace without provisioning or migrating any data."""
    if not all(path.is_file() for path in (DATA / 'PG_VERSION', STATE / 'postgres.key', STATE / 'django.key')):
        raise SystemExit('Local Office workspace is incomplete. Check .local-run/office before starting Django.')
    if all(arg in ('8000', '127.0.0.1:8000', 'localhost:8000', '--noreload', '--nothreading')
           for arg in options):
        check_local_port()
    configure_workspace()
    if os.environ.get('RUN_MAIN') != 'true':
        print(f'Using isolated local PostgreSQL on 127.0.0.1:{PORT}. External delivery is off.', flush=True)


def configure_workspace():
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    password = start_postgres()
    signing = STATE / 'django.key'
    if not signing.exists():
        with signing.open('x', encoding='ascii') as f:
            f.write(secrets.token_urlsafe(48))
    secret_key = signing.read_text(encoding='ascii').strip()
    os.environ.update(
        DJANGO_SETTINGS_MODULE='config.settings', DJANGO_SECRET_KEY=secret_key,
        DATABASE_URL=f'postgresql://{USER}:{password}@127.0.0.1:{PORT}/postgres',
        USE_SQLITE='0', DJANGO_DEBUG='1', DJANGO_ALLOWED_HOSTS='localhost,127.0.0.1',
        PRIVATE_MEDIA_ROOT=str(STATE / 'uploads'), FILE_STORAGE_BACKEND='filesystem',
        NOTICE_DELIVERY='off', SMS_LIVE_ALLOWED='0', ALPHA_SMS_API_KEY='', NOTIFY_ORG_ID='',
        NOTIFY_ADMIN_PHONE='', NOTIFY_ADMIN_EMAIL='', RESEND_API_KEY='',
        GMAIL_CLIENT_ID='', GMAIL_CLIENT_SECRET='', GMAIL_REFRESH_TOKEN='',
        EMAIL_FROM_ADDRESS='', ALLOW_PUBLIC_REGISTRATION='0',
    )
    import django
    django.setup()
    from django.conf import settings
    from django.db import connection
    from django.urls import resolve

    db = settings.DATABASES['default']
    if (db['HOST'], str(db['PORT']), db['NAME'], db['USER']) != ('127.0.0.1', str(PORT), 'postgres', USER):
        raise SystemExit('Unexpected database configuration. Stopping before connecting.')
    with connection.cursor() as cursor:
        cursor.execute('SHOW data_directory')
        if not DATA.samefile(cursor.fetchone()[0]):
            raise SystemExit('PostgreSQL is not using the isolated workspace.')
    if settings.NOTICE_DELIVERY != 'off' or settings.SMS_LIVE_ALLOWED or settings.GMAIL_REFRESH_TOKEN:
        raise SystemExit('External delivery must be disabled.')
    resolve('/api/v1/orgs/1/office/directory/employee')
    settings.LOCAL_OFFICE = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prepare', action='store_true', help='Prepare and verify only, without serving HTTP.')
    args = parser.parse_args()
    if not args.prepare:
        check_local_port()
    configure_workspace()
    from django.core.management import call_command
    from django.db import transaction
    from django.contrib.auth import get_user_model
    from rentals.models import Membership, Organization

    if os.environ.get('RUN_MAIN') != 'true':
        call_command('migrate', interactive=False, verbosity=0)
        call_command('check')
        with transaction.atomic():
            if not Organization.objects.exists():
                login = STATE / 'login.txt'
                key = secrets.token_urlsafe(18)
                user = get_user_model().objects.create_user('office_admin', password=key)
                org = Organization.objects.create(name='Tasin Enterprise (Local)')
                Membership.objects.create(organization=org, user=user, role='admin', is_super_admin=True)
                with login.open('x', encoding='ascii') as f:
                    f.write(f'office_admin\n{key}\n')
        print('Local PostgreSQL ready. Local login file:', STATE / 'login.txt', flush=True)

    if not args.prepare:
        from manage import protect_dev_port
        protect_dev_port()
        call_command('runserver', '127.0.0.1:8000')


if __name__ == '__main__':
    main()
