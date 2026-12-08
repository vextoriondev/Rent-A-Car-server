import json

from django.core import serializers
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from rentals.models import Organization
from rentals.services.backup import FORMAT


class Command(BaseCommand):
    help = 'Restore an organization backup into an EMPTY, migrated database.'

    def add_arguments(self, parser):
        parser.add_argument('file')

    def handle(self, *args, file, **options):
        with open(file, encoding='utf-8') as fh:
            data = json.load(fh)
        if data.get('format') != FORMAT or len(data.get('records', [])) != data.get('recordCount'):
            raise CommandError('Not a complete TASIN organization backup')
        if Organization.objects.exists():
            raise CommandError('Refusing to restore: this database already holds an organization. Use an empty database.')
        with transaction.atomic():
            # constraints are checked once everything is loaded, so row order does not matter
            with connection.constraint_checks_disabled():
                for obj in serializers.deserialize('json', json.dumps(data['records'])):
                    obj.save()
            connection.check_constraints()
        self.stdout.write(f"Restored {data['recordCount']} records of {data['organization']}")
