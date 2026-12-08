from django.core.management.base import BaseCommand
from notifications.services import generate_system_reminders


class Command(BaseCommand):
    help = 'Generate expiry, maintenance, and pending payment reminders across all organizations.'

    def handle(self, *args, **options):
        count = generate_system_reminders()
        self.stdout.write(self.style.SUCCESS(f'Generated {count} reminder notification(s).'))
