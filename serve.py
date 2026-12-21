"""Run one durable notification worker alongside the Railway web server."""
import os
import signal
import subprocess
import sys
import time


def main():
    os.environ.setdefault('NOTICE_DELIVERY', 'worker')
    processes = []

    def stop(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        processes.append(subprocess.Popen([
            'gunicorn', 'config.wsgi:application', '--bind', '0.0.0.0:' + os.environ['PORT'],
            '--workers', '3', '--timeout', '60', '--access-logfile', '-',
        ]))
        if os.environ['NOTICE_DELIVERY'] != 'off':
            processes.append(subprocess.Popen([sys.executable, 'manage.py', 'process_notifications', '--loop']))
        while all(p.poll() is None for p in processes):
            time.sleep(1)
        # Let Railway restart the service if either child exits unexpectedly.
        return 1
    finally:
        for p in processes:
            if p.poll() is None:
                p.terminate()
        for p in processes:
            try:
                p.wait(timeout=15)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()


if __name__ == '__main__':
    sys.exit(main())
