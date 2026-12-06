"""Shared helper for the QA scripts: an in-process API client against the ISOLATED demo database (never production)."""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
TARGET = Path(os.environ.get('QA_DB') or ROOT / 'demo_workspace.sqlite3')
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
os.environ.update(USE_SQLITE='1', SQLITE_PATH=str(TARGET), DJANGO_DEBUG='1', NOTICE_DELIVERY='off',
                  DJANGO_SETTINGS_MODULE='config.settings', PRIVATE_MEDIA_ROOT=os.environ.get('QA_MEDIA') or str(ROOT / 'demo_media'))
import django  # noqa: E402

django.setup()
from django.conf import settings  # noqa: E402
from django.db import connection  # noqa: E402

assert connection.vendor == 'sqlite' and 'demo' in TARGET.name or os.environ.get('QA_DB'), 'refusing: not an isolated QA database'
settings.ALLOWED_HOSTS = ['*']
from django.contrib.auth import get_user_model  # noqa: E402
from django.test import Client  # noqa: E402

BASE = '/api/v1'
ORG = 1


class Api:
    def __init__(self, username='qa_admin'):
        self.c = Client(enforce_csrf_checks=False)
        self.c.force_login(get_user_model().objects.get(username=username))
        self.calls = 0
        self.fails = []

    def req(self, method, path, body=None, expect=None, **kw):
        url = f'{BASE}{path}'
        fn = getattr(self.c, method)
        if body is not None:
            r = fn(url, data=json.dumps(body, default=str), content_type='application/json', **kw)
        else:
            r = fn(url, **kw)
        self.calls += 1
        try:
            data = r.json()
        except Exception:
            data = {'_raw': r.content[:200].decode('utf8', 'replace')}
        ok = (r.status_code in expect) if expect else (200 <= r.status_code < 300)
        if not ok:
            self.fails.append((method.upper(), path, r.status_code, str(data)[:300]))
        return r.status_code, data

    def get(self, p, **kw): return self.req('get', p, **kw)
    def post(self, p, b=None, **kw): return self.req('post', p, b if b is not None else {}, **kw)
    def put(self, p, b=None, **kw): return self.req('put', p, b if b is not None else {}, **kw)
    def delete(self, p, **kw): return self.req('delete', p, **kw)
    def o(self, p): return f'/orgs/{ORG}{p}'

    def upload(self, prefix, pk, name, data, ctype, kind='document', category='', description=''):
        from django.core.files.uploadedfile import SimpleUploadedFile
        r = self.c.post(f'{BASE}/orgs/{ORG}/{prefix}/{pk}/files', {'files': SimpleUploadedFile(name, data, content_type=ctype), 'kind': kind, 'category': category, 'description': description})
        self.calls += 1
        try: data = r.json()
        except Exception: data = {'_raw': r.content[:200].decode('utf8', 'replace')}
        if not 200 <= r.status_code < 300: self.fails.append(('UPLOAD', f'{prefix}/{pk}/{name}', r.status_code, str(data)[:300]))
        return r.status_code, data
