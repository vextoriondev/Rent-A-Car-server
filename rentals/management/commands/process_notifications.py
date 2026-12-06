import time
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from rentals.services import finnotify


class Command(BaseCommand):
    help = 'Durable worker for financial notifications: sends queued rows and recovers rows left behind by a crashed process.'

    def add_arguments(self, parser):
        parser.add_argument('--loop', action='store_true', help='keep running (use as a worker service)')
        parser.add_argument('--interval', type=int, default=15)

    def handle(self, *args, **opts):
        if opts['loop']:
            self.stdout.write(f'notification worker started (every {max(opts["interval"], 2)}s)')
            self.stdout.flush()
        while True:
            if opts['loop']:
                close_old_connections()   # long-running worker: drop connections the database may have closed
            n = finnotify.process_pending()
            if n:
                self.stdout.write(f'processed {n} queued notification(s)')
            if not opts['loop']:
                break
            checked = finnotify.check_pending_deliveries()
            if checked:
                self.stdout.write(f'checked {checked} delivery report(s)')
            self.stdout.flush()
            time.sleep(max(opts['interval'], 2))
