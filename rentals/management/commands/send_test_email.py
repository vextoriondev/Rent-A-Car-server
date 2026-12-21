from django.core.management.base import BaseCommand, CommandError
from django.conf import settings
from rentals.services.email_resend import provider_name, send_email


class Command(BaseCommand):
    help = 'Send one email through the configured provider to verify the sender.'

    def add_arguments(self, parser):
        parser.add_argument('to')

    def handle(self, *args, **opts):
        if settings.NOTIFY_ORG_ID and opts['to'].casefold() != settings.NOTIFY_ADMIN_EMAIL.casefold():
            raise CommandError('Use the configured administrator address for this check.')
        result = send_email(opts['to'], '[TEST] Tasin Enterprise', 'This is a Tasin Enterprise email delivery test.')
        if not result.sent:
            raise CommandError(result.error)
        self.stdout.write(self.style.SUCCESS(f'Accepted by {provider_name()}, message id {result.message_id}'))
