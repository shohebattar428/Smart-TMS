from django.core.management.base import BaseCommand
from maintenance.predictor import run_maintenance_prediction_alerts


class Command(BaseCommand):
    help = 'Evaluate rule-based maintenance & document expiry predictions and create deduplicated notifications.'

    def handle(self, *args, **options):
        count = run_maintenance_prediction_alerts()
        self.stdout.write(self.style.SUCCESS(f'Generated {count} maintenance prediction notification(s).'))
