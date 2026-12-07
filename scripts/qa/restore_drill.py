"""Backup and restore drill on PostgreSQL.

Reads the database of DATABASE_URL (read-only), writes a JSON backup, restores it into a NEW database `tasin_restore_drill`
on the same server, compares the row count of every model, and drops only the database it created.

    python scripts/qa/restore_drill.py <backup file to write>
"""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
TARGET = 'tasin_restore_drill'


def settings_for(database=None):
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
    import django
    from django.conf import settings
    db = settings.DATABASES['default']
    assert db['ENGINE'].endswith('postgresql'), 'this drill needs PostgreSQL'
    db['HOST'] = db['HOST'].replace('-pooler', '')
    if database:
        assert database == TARGET and db['NAME'] != TARGET, 'refusing: not the drill database'
        db['NAME'] = database
    django.setup()


def counts():
    from django.apps import apps
    skip = {'contenttypes.contenttype', 'auth.permission', 'sessions.session', 'admin.logentry'}
    return {m._meta.label_lower: m._base_manager.count() for m in apps.get_models() if m._meta.label_lower not in skip}


def child(step, backup):
    """Runs in its own process because Django binds one database per process."""
    settings_for(TARGET if step == 'load' else None)
    from django.core.management import call_command
    if step == 'dump':
        call_command('dumpdata', natural_foreign=True, natural_primary=True, exclude=['contenttypes', 'auth.permission', 'sessions', 'admin.logentry'], output=backup)
    else:
        call_command('migrate', verbosity=0)
        call_command('loaddata', backup, verbosity=0)
    import json
    print('COUNTS ' + json.dumps(counts()))


def run(step, backup):
    import json
    p = subprocess.run([sys.executable, __file__, '--' + step, backup], capture_output=True, text=True, encoding='utf-8', env={**os.environ, 'PYTHONUTF8': '1'})
    line = next((x for x in p.stdout.splitlines() if x.startswith('COUNTS ')), None)
    if p.returncode or not line:
        raise SystemExit(f'{step} failed:\n{p.stderr[-2500:]}')
    return json.loads(line[7:])


def main(backup):
    settings_for()
    from django.db import connection
    connection.ensure_connection()
    connection.set_autocommit(True)
    with connection.cursor() as c:
        c.execute('select 1 from pg_database where datname = %s', [TARGET])
        if c.fetchone():
            raise SystemExit(f'refusing: {TARGET} already exists; this drill only ever drops a database it created itself')
        source = run('dump', backup)
        c.execute(f'create database {TARGET}')
    try:
        restored = run('load', backup)
    finally:
        connection.close()
        connection.ensure_connection()
        connection.set_autocommit(True)
        with connection.cursor() as c:
            c.execute(f'drop database {TARGET} with (force)')
    differences = {k: (source.get(k), restored.get(k)) for k in sorted(set(source) | set(restored)) if source.get(k) != restored.get(k)}
    print(f'backup: {backup} ({Path(backup).stat().st_size // 1024} KB)')
    print(f'models compared: {len(source)}; rows in source: {sum(source.values())}; rows restored: {sum(restored.values())}')
    print('differences:', differences or 'none')


if __name__ == '__main__':
    if sys.argv[1] in ('--dump', '--load'):
        child(sys.argv[1][2:], sys.argv[2])
    else:
        main(str(Path(sys.argv[1]).resolve()))
