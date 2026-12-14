from django.core.management.base import BaseCommand
from finance.services import run_payment_reminders


class Command(BaseCommand):
    help = 'Send upcoming, due-today, and overdue payment reminders per organization frequency config.'

    def handle(self, *args, **options):
        count = run_payment_reminders()
        self.stdout.write(self.style.SUCCESS(f'Sent {count} payment reminder notification(s).'))
