import os
import sys
from threading import Thread

from django.apps import AppConfig
from django.conf import settings


class RentalsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'rentals'

    def ready(self):
        # Start once in the development server process, never in its reloader or migrations.
        if sys.argv[1:2] != ['runserver'] or settings.NOTICE_DELIVERY not in ('thread', 'worker'):
            return
        if '--noreload' not in sys.argv and os.environ.get('RUN_MAIN') != 'true':
            return

        def run_worker():
            from django.core.management import call_command
            self.apps.ready_event.wait()
            call_command('process_notifications', loop=True, org=settings.NOTIFY_ORG_ID or None)

        Thread(target=run_worker, name='local-notification-worker', daemon=True).start()
