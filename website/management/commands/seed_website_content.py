from django.core.management.base import BaseCommand
from website.services import ensure_website_defaults


class Command(BaseCommand):
    help = 'Idempotently populate default configurable public website settings, services, fleet categories, FAQs, demo testimonials & blog posts.'

    def add_arguments(self, parser):
        parser.add_argument('--force', action='store_true', help='Add any missing default entries by slug/title.')

    def handle(self, *args, **options):
        site, created = ensure_website_defaults(force=options.get('force', False))
        self.stdout.write(self.style.SUCCESS(
            f"Website defaults ready for '{site.company_name}': "
            f"services+{created['services']}, fleet+{created['fleet']}, faqs+{created['faqs']}, "
            f"testimonials+{created['testimonials']}, blog+{created['blog']}"
        ))
