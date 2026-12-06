"""Shared helper for the QA scripts: an in-process API client against the ISOLATED demo database (never production)."""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
HTTP_BASE = os.environ.get('QA_BASE', '').rstrip('/')      # e.g. https://<site>/backend  -> talk to the DEPLOYED website like a browser
if not HTTP_BASE:        # in-process mode (isolated SQLite) needs Django; HTTP mode talks to the deployed site and must NOT touch any local database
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
    def post(self, p, b=None, **kw): return self.req('post', p, guard_body(self, p, b if b is not None else {}), **kw)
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


PAY_PATHS = ('/ledger-payments', '/salary-payments', '/advances', '/fuel-gas', '/payments', '/transactions/custom')


def guard_body(api, path, body):
    """Safety net for runs against a workspace that also holds real accounts: any payment that does not name its cash/bank account
    is pinned to the QA account, so demo money can never move a real account."""
    if getattr(api, 'default_account', None) and isinstance(body, dict):
        if any(p in path for p in PAY_PATHS):
            body = {'account_id': api.default_account, **body}
        elif path.endswith('/tasin-expenses'):
            body = {'account_name': api.default_account_name, **body}
    return body


class HttpApi:
    """Same interface as Api, but every call goes over HTTPS to the deployed site (login, CSRF cookie, session) like the web app does."""
    def __init__(self, base, username, password, org_id=None):
        import requests
        try:
            import truststore; truststore.inject_into_ssl()      # use the operating system's certificate store (verification stays ON)
        except ImportError:
            pass
        self.s = requests.Session()
        self.base = base
        self.origin = '/'.join(base.split('/')[:3])
        self.calls = 0
        self.fails = []
        session_file = os.environ.get('QA_SESSION')
        if session_file:                      # the user logged in by hand in a real browser; reuse that session (no password is ever handled)
            import json as _json
            for ck in _json.load(open(session_file, encoding='utf8'))['cookies']:
                self.s.cookies.set(ck['name'], ck['value'], domain=ck['domain'].lstrip('.'), path=ck.get('path', '/'))
            self.s.get(f'{base}/csrf', timeout=60)
        else:
            self.s.get(f'{base}/csrf', timeout=60)
            r = self.s.post(f'{base}/auth/login', json={'username': username, 'password': password}, headers=self._h(), timeout=60)
            if r.status_code != 200:
                raise SystemExit(f'login failed: {r.status_code}')
        me = self.s.get(f'{base}/me', timeout=60).json()
        self.me = me
        # the web app itself works in the FIRST organization listed by /me (lib/api.ts currentOrgId); do exactly the same
        self.org = org_id or int(os.environ.get('QA_ORG') or 0) or (me.get('organizations') or [{}])[0].get('id')
        print('logged in as', username, '| org', self.org)

    def _h(self):
        t = self.s.cookies.get('csrftoken', '')
        return {'X-CSRFToken': t, 'Referer': self.origin + '/', 'Origin': self.origin}

    def req(self, method, path, body=None, expect=None, **kw):
        r = self.s.request(method.upper(), f'{self.base}{path}', json=(json.loads(json.dumps(body, default=str)) if body is not None else None), headers=self._h(), timeout=120)
        self.calls += 1
        try: data = r.json()
        except Exception: data = {'_raw': r.text[:200]}
        ok = (r.status_code in expect) if expect else (200 <= r.status_code < 300)
        if not ok: self.fails.append((method.upper(), path, r.status_code, str(data)[:300]))
        return r.status_code, data

    def get(self, p, **kw): return self.req('get', p, **kw)
    def post(self, p, b=None, **kw): return self.req('post', p, guard_body(self, p, b if b is not None else {}), **kw)
    def put(self, p, b=None, **kw): return self.req('put', p, b if b is not None else {}, **kw)
    def delete(self, p, **kw): return self.req('delete', p, **kw)
    def o(self, p): return f'/orgs/{self.org}{p}'

    def upload(self, prefix, pk, name, data, ctype, kind='document', category='', description=''):
        r = self.s.post(f'{self.base}/orgs/{self.org}/{prefix}/{pk}/files', files={'files': (name, data, ctype)}, data={'kind': kind, 'category': category, 'description': description}, headers=self._h(), timeout=180)
        self.calls += 1
        try: d = r.json()
        except Exception: d = {'_raw': r.text[:200]}
        if not 200 <= r.status_code < 300: self.fails.append(('UPLOAD', f'{prefix}/{pk}/{name}', r.status_code, str(d)[:300]))
        return r.status_code, d


def make_api():
    if HTTP_BASE:
        return HttpApi(HTTP_BASE, os.environ.get('QA_USER', ''), os.environ.get('QA_PASSWORD', ''))
    return Api()
