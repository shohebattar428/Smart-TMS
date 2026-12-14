#!/usr/bin/env bash
set -euo pipefail

python manage.py migrate --noinput
python manage.py collectstatic --noinput
python manage.py seed_website_content

if [[ -n "${DJANGO_SUPERUSER_USERNAME:-}" && -n "${DJANGO_SUPERUSER_EMAIL:-}" && -n "${DJANGO_SUPERUSER_PASSWORD:-}" ]]; then
  python -c "
import os, django
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()
from django.contrib.auth import get_user_model
from django.core.management import call_command
User = get_user_model()
uname = os.environ['DJANGO_SUPERUSER_USERNAME']
if not User.objects.filter(username=uname).exists():
    call_command('createsuperuser', interactive=False)
    print(f'Created hosted Super Admin account: {uname}')
else:
    print(f'Super Admin account already exists: {uname}')
"
fi
