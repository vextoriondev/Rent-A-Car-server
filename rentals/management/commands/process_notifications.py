import logging
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections
from rentals.services import finnotify


class Command(BaseCommand):
    help = 'Send pending financial notifications and recover interrupted work.'

    def add_arguments(self, parser):
        parser.add_argument('--loop', action='store_true', help='keep running (use as a worker service)')
        parser.add_argument('--interval', type=int, default=15)
        parser.add_argument('--org', type=int, help='Restrict processing to this workspace')

    def handle(self, *args, **opts):
        interval = max(opts['interval'], 2)
        if opts['loop']:
            self.stdout.write(f'notification worker started (every {interval}s)')
        while True:
            try:
                if opts['loop']:
                    close_old_connections()
                n = finnotify.process_pending(org=opts['org'])
                if n:
                    self.stdout.write(f'processed {n} queued notification(s)')
                if not opts['loop']:
                    return
                checked = finnotify.check_pending_deliveries(org=opts['org'])
                if checked:
                    self.stdout.write(f'checked {checked} delivery report(s)')
            except Exception:
                if not opts['loop']:
                    raise
                logging.getLogger(__name__).exception('Notification worker cycle failed. Retrying in %ss', interval)
            self.stdout.flush()
            time.sleep(interval)
