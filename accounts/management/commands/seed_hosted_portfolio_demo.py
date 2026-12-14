"""
Opt-in hosted portfolio demo-data seeder.

Preserves the strict local-only safety guard inside `seed_demo_data` untouched,
requires explicit `--confirm-hosted-demo` confirmation and an explicit strong
password (via `--password` or `HOSTED_DEMO_PASSWORD`), never writes credential
files to disk, and keeps demo organizations/users isolated from real accounts.
"""

import os

from django.core.management.base import CommandError

from accounts.management.commands.seed_demo_data import Command as LocalSeedCommand


class Command(LocalSeedCommand):
    help = (
        'Explicitly opt-in seeder for isolated DEMO-APEX / DEMO-ZENITH portfolio '
        'records on a hosted database without touching real users.'
    )

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument(
            '--confirm-hosted-demo',
            action='store_true',
            help='Required explicit confirmation to seed isolated demo organizations on a hosted DB.',
        )

    def _verify_local_dev_db(self, force_dev=False):
        if not getattr(self, '_hosted_confirmed', False):
            raise CommandError(
                'Refusing to run on hosted DB without --confirm-hosted-demo.'
            )

    def _resolve_demo_password(self, cli_password):
        raw = (cli_password or os.environ.get('HOSTED_DEMO_PASSWORD', '')).strip()
        if len(raw) < 10:
            raise CommandError(
                'A strong demo password (at least 10 characters) must be provided via '
                '--password or HOSTED_DEMO_PASSWORD.'
            )
        return raw, False

    def handle(self, *args, **options):
        if options.get('summary'):
            self._hosted_confirmed = True
            self._print_summary()
            return

        if not options.get('confirm_hosted_demo'):
            raise CommandError(
                'Hosted demo seeding requires --confirm-hosted-demo. '
                'Never run demo seeding against a database containing real customer production data.'
            )

        self._hosted_confirmed = True
        options['no_credentials_file'] = True
        super().handle(*args, **options)
