"""Keep synthetic records and demo cleanup confined to local development."""
import os

from django.conf import settings
from django.core.management.base import CommandError


def require_local_demo():
    db = settings.DATABASES['default']
    local = db['ENGINE'].endswith('sqlite3') or (
        db['ENGINE'].endswith('postgresql') and db.get('HOST') in {'127.0.0.1', 'localhost', '::1'}
    )
    if not local or not settings.DEBUG or os.getenv('RAILWAY_ENVIRONMENT') or os.getenv('RAILWAY_PROJECT_ID'):
        raise CommandError('Demo commands require an isolated local development database.')
