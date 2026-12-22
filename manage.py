#!/usr/bin/env python
import os
import sys


def protect_dev_port():
    """On Windows SO_REUSEADDR permits two independent servers on the same port."""
    if sys.platform != 'win32':
        return
    import socket
    from django.core.management.commands.runserver import Command
    from django.core.servers.basehttp import WSGIServer

    class ExclusiveServer(WSGIServer):
        def server_bind(self):
            # Django sets this attribute on the instance during initialization.
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    Command.server_cls = ExclusiveServer


if __name__ == '__main__':
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
    if sys.argv[1:2] == ['runserver']:
        from pathlib import Path
        # Only this checkout's prepared development workspace opts into local PostgreSQL.
        if (Path(__file__).resolve().parent / '.local-run' / 'office').is_dir():
            from scripts.run_local_office import configure_runserver
            configure_runserver(sys.argv[2:])
        protect_dev_port()
    if sys.argv[1:2] == ['test']:
        # Even --keepdb can migrate or flush a pre-existing shared test database.
        from django.conf import settings
        for database in settings.DATABASES.values():
            if database['ENGINE'].endswith('postgresql') and database.get('HOST') not in {
                '127.0.0.1', 'localhost', '::1',
            }:
                sys.exit('Refusing tests against a remote database. Use isolated local PostgreSQL.')
    from django.core.management import execute_from_command_line
    execute_from_command_line(sys.argv)
