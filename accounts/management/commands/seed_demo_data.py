from datetime import date, datetime, time, timedelta
from decimal import Decimal
import io
import os
from pathlib import Path
import secrets

from decouple import config
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from PIL import Image, ImageDraw

from accounts.models import ActivityLog, RolePermissionSetting, User
from accounts.views import DEFAULT_MODULES
from assistant.models import ChatMessage
from bookings.models import Booking, CustomerFeedback
from customers.models import Customer
from drivers.models import Driver, DriverAttendance, DriverSalaryRecord
from expenses.models import Expense, sync_fuel_expense, sync_maintenance_expense
from finance.models import Invoice, Payment, PaymentReminderConfig
from fuel.models import FuelEntry
from maintenance.models import MaintenanceRecord, MaintenanceRuleConfig
from maintenance.predictor import ensure_org_rules
from notifications.models import Notification
from organizations.models import Branch, Organization
from trips.models import Trip, TripLocationLog, VehicleGPSTracker
from trips.services import hash_device_key
from vehicles.models import Vehicle


DEMO_USERNAMES = [
    'demo_admin_apex',
    'demo_tm_apex',
    'demo_tm_pune',
    'demo_acc_apex',
    'demo_drv_vikram',
    'demo_drv_manoj',
    'demo_cust_rel',
    'demo_cust_bharat',
    'demo_inactive_user',
    'demo_admin_zenith',
    'demo_tm_zenith',
    'demo_acc_zenith',
    'demo_drv_karthik',
    'demo_cust_deccan',
]

DEMO_ORG_CODES = ['DEMO-APEX', 'DEMO-ZENITH']


def _make_demo_png_bytes(title_text, accent_rgb=(13, 59, 102)):
    """Create a small valid PNG image for demo proof/signature previews."""
    img = Image.new('RGB', (420, 180), color=(248, 250, 252))
    draw = ImageDraw.Draw(img)
    draw.rectangle([6, 6, 413, 173], outline=accent_rgb, width=3)
    draw.text((22, 26), 'SMART-TMS DEMO SAMPLE', fill=accent_rgb)
    draw.text((22, 62), title_text[:48], fill=(30, 41, 59))
    draw.line([(24, 130), (140, 112), (260, 138), (380, 108)], fill=(15, 23, 42), width=3)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return buf.getvalue()


class Command(BaseCommand):
    help = 'Safely seed or inspect realistic interconnected DEMO data for local Smart-TMS development.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--summary',
            action='store_true',
            help='Show current demo accounts and seeded record counts without modifying data.',
        )
        parser.add_argument(
            '--password',
            type=str,
            default='',
            help='Development password to assign to newly created demo users (or existing demo users with --reset-passwords).',
        )
        parser.add_argument(
            '--reset-passwords',
            action='store_true',
            help='Update passwords on existing demo accounts (never touches non-demo accounts).',
        )
        parser.add_argument(
            '--force-dev',
            action='store_true',
            help='Allow running even when DEBUG=False on a verified localhost development DB.',
        )
        parser.add_argument(
            '--no-credentials-file',
            action='store_true',
            help='Do not write or overwrite DEMO_CREDENTIALS.local.md (useful in automated tests).',
        )

    def _verify_local_dev_db(self, force_dev=False):
        db_cfg = settings.DATABASES.get('default', {})
        engine = str(db_cfg.get('ENGINE', '')).lower()
        name = str(db_cfg.get('NAME', '')).lower()
        host = str(db_cfg.get('HOST', '')).strip().lower()

        if 'sqlite' not in engine and host not in ('127.0.0.1', 'localhost', '::1', ''):
            raise CommandError(
                f'Refusing to seed: database host "{host}" does not appear to be localhost/local development.'
            )
        if 'prod' in name:
            raise CommandError(
                f'Refusing to seed: database name "{name}" looks like a production database.'
            )
        if not settings.DEBUG and not force_dev:
            raise CommandError(
                'Refusing to seed when DEBUG=False. Enable DEBUG=True in .env for local development or pass --force-dev.'
            )

    def _resolve_demo_password(self, cli_password):
        if cli_password:
            return cli_password, False
        env_pw = os.environ.get('DEMO_USER_PASSWORD') or config('DEMO_USER_PASSWORD', default='')
        if env_pw:
            return env_pw, False
        # Generate a local-dev password cleanly without committing credentials to Git
        return f"TmsDemo!{secrets.token_hex(4)}", True

    def _print_summary(self, counts=None, creds_note=''):
        self.stdout.write('')
        self.stdout.write(self.style.MIGRATE_HEADING('=== Smart-TMS Demo Data Summary ==='))
        if counts:
            self.stdout.write(
                f"Created: {counts['created']} | Reused existing: {counts['reused']} | Skipped: {counts['skipped']}"
            )

        orgs = Organization.objects.filter(code__in=DEMO_ORG_CODES)
        demo_users = User.objects.filter(username__in=DEMO_USERNAMES).select_related('organization', 'branch').order_by('organization__code', 'role', 'username')
        demo_vehs = Vehicle.objects.filter(organization__in=orgs)
        demo_drvs = Driver.objects.filter(organization__in=orgs)
        demo_custs = Customer.objects.filter(organization__in=orgs)
        demo_bookings = Booking.objects.filter(organization__in=orgs)
        demo_trips = Trip.objects.filter(organization__in=orgs)
        demo_invs = Invoice.objects.filter(organization__in=orgs)
        demo_pays = Payment.objects.filter(organization__in=orgs)
        demo_exps = Expense.objects.filter(organization__in=orgs)
        demo_fuel = FuelEntry.objects.filter(organization__in=orgs)
        demo_maint = MaintenanceRecord.objects.filter(organization__in=orgs)
        demo_gps = TripLocationLog.objects.filter(vehicle__organization__in=orgs)
        demo_fb = CustomerFeedback.objects.filter(organization__in=orgs)
        demo_notif = Notification.objects.filter(organization__in=orgs)
        demo_chat = ChatMessage.objects.filter(organization__in=orgs)

        self.stdout.write('')
        self.stdout.write('Demo Dataset Counts (MySQL Local Dev DB):')
        self.stdout.write(f"  Organizations : {orgs.count()} | Branches: {Branch.objects.filter(organization__in=orgs).count()}")
        self.stdout.write(f"  Demo Users    : {demo_users.count()} (plus preserved Super Admins & existing non-demo accounts)")
        self.stdout.write(f"  Vehicles      : {demo_vehs.count()} | GPS Trackers: {VehicleGPSTracker.objects.filter(vehicle__organization__in=orgs).count()}")
        self.stdout.write(f"  Drivers       : {demo_drvs.count()} | Attendance: {DriverAttendance.objects.filter(organization__in=orgs).count()} | Salaries: {DriverSalaryRecord.objects.filter(organization__in=orgs).count()}")
        self.stdout.write(f"  Customers     : {demo_custs.count()} | Feedbacks: {demo_fb.count()}")
        self.stdout.write(f"  Bookings      : {demo_bookings.count()} | Trips: {demo_trips.count()} | GPS Logs: {demo_gps.count()}")
        self.stdout.write(f"  Fuel Entries  : {demo_fuel.count()} | Maintenance: {demo_maint.count()} | Expenses: {demo_exps.count()}")
        self.stdout.write(f"  Invoices      : {demo_invs.count()} | Payments: {demo_pays.count()}")
        self.stdout.write(f"  Notifications : {demo_notif.count()} | Assistant Chat: {demo_chat.count()}")

        self.stdout.write('')
        self.stdout.write('Existing Preserved Super Admin Accounts (untouched):')
        super_admins = User.objects.filter(is_active=True, role=User.Role.SUPER_ADMIN).order_by('username')
        for sa in super_admins:
            self.stdout.write(f"  - {sa.username} ({sa.email or 'no email'}) [Preserved]")

        self.stdout.write('')
        self.stdout.write('Seeded Demo Accounts:')
        for u in demo_users:
            org_code = u.organization.code if u.organization else '-'
            br_code = u.branch.code if u.branch else '-'
            active_tag = 'Active' if u.is_active else 'Inactive (test disabled login)'
            self.stdout.write(
                f"  - {u.username:<20} | Role: {u.get_effective_role_display():<18} | Org: {org_code} / {br_code} | {active_tag}"
            )
        if creds_note:
            self.stdout.write('')
            self.stdout.write(self.style.WARNING(creds_note))

    def _track(self, counts, created):
        if created:
            counts['created'] += 1
        else:
            counts['reused'] += 1

    def handle(self, *args, **options):
        if options.get('summary'):
            self._verify_local_dev_db(force_dev=True)
            self._print_summary()
            return

        self._verify_local_dev_db(force_dev=options.get('force_dev', False))
        raw_password, was_generated = self._resolve_demo_password(options.get('password', '').strip())
        reset_pw = options.get('reset_passwords', False)

        counts = {'created': 0, 'reused': 0, 'skipped': 0}
        today = timezone.localdate()
        this_month_start = today.replace(day=1)
        last_month_end = this_month_start - timedelta(days=1)
        last_month_mid = last_month_end.replace(day=min(15, last_month_end.day))
        last_month_early = last_month_end.replace(day=min(5, last_month_end.day))
        this_month_early = this_month_start

        created_passwords_used = False
        generated_tracker_key = None

        with transaction.atomic():
            # 1. Organizations & Branches
            apex, created = Organization.objects.get_or_create(
                code='DEMO-APEX',
                defaults={
                    'name': 'Apex Freight & Logistics Ltd.',
                    'email': 'ops@demo-apex.smarttms.local',
                    'phone': '9820112200',
                    'alternate_phone': '022-40123456',
                    'gst_number': '27AABCA1234D1Z5',
                    'pan_number': 'AABCA1234D',
                    'address': 'Plot 42, JNPT Logistics Park, Navi Mumbai',
                    'city': 'Navi Mumbai',
                    'state': 'Maharashtra',
                    'pincode': '400707',
                    'website': 'https://demo-apex.smarttms.local',
                    'default_gst_rate': Decimal('5.00'),
                    'is_active': True,
                },
            )
            self._track(counts, created)

            zenith, created = Organization.objects.get_or_create(
                code='DEMO-ZENITH',
                defaults={
                    'name': 'Zenith Cargo Movers Pvt. Ltd.',
                    'email': 'ops@demo-zenith.smarttms.local',
                    'phone': '9845112200',
                    'alternate_phone': '080-41123456',
                    'gst_number': '29AABCZ5678K1Z2',
                    'pan_number': 'AABCZ5678K',
                    'address': 'Survey 18, Peenya Industrial Area Phase II',
                    'city': 'Bengaluru',
                    'state': 'Karnataka',
                    'pincode': '560058',
                    'website': 'https://demo-zenith.smarttms.local',
                    'default_gst_rate': Decimal('12.00'),
                    'is_active': True,
                },
            )
            self._track(counts, created)

            branch_specs = [
                (apex, 'MUM-HO', 'Apex Mumbai Hub (HO)', '9820112201', 'mumbai@demo-apex.smarttms.local', 'Rajesh Deshmukh', 'JNPT Road, Uran, Navi Mumbai', 'Navi Mumbai', 'Maharashtra', '400707', True),
                (apex, 'PUN-01', 'Apex Pune Depot', '9820112202', 'pune@demo-apex.smarttms.local', 'Nitin Kulkarni', 'Chakan MIDC Phase III, Pune', 'Pune', 'Maharashtra', '410501', False),
                (apex, 'AMD-01', 'Apex Ahmedabad Terminal', '9820112203', 'ahmedabad@demo-apex.smarttms.local', 'Kiran Patel', 'Aslali Ring Road Logistics Hub', 'Ahmedabad', 'Gujarat', '382427', False),
                (zenith, 'BLR-HO', 'Zenith Bengaluru HQ', '9845112201', 'blr@demo-zenith.smarttms.local', 'Srinivas Rao', 'Peenya Industrial Area, Bengaluru', 'Bengaluru', 'Karnataka', '560058', True),
                (zenith, 'MAA-01', 'Zenith Chennai Hub', '9845112202', 'chennai@demo-zenith.smarttms.local', 'Venkatesh Iyer', 'Sriperumbudur Transport Nagar', 'Chennai', 'Tamil Nadu', '602105', False),
            ]
            branches = {}
            for org, code, name, phone, email, mgr, addr, city, state, pin, is_ho in branch_specs:
                br, created = Branch.objects.get_or_create(
                    organization=org,
                    code=code,
                    defaults={
                        'name': name,
                        'phone': phone,
                        'email': email,
                        'manager_name': mgr,
                        'address': addr,
                        'city': city,
                        'state': state,
                        'pincode': pin,
                        'is_head_office': is_ho,
                        'is_active': True,
                    },
                )
                branches[(org.code, code)] = br
                self._track(counts, created)

            # Maintenance & Payment configs for demo orgs
            for org in (apex, zenith):
                ensure_org_rules(org)
                PaymentReminderConfig.objects.get_or_create(organization=org)

            # Ensure baseline RolePermissionSetting entries exist without overwriting customizations
            for role_key, _ in User.Role.choices:
                for mod_key, _ in DEFAULT_MODULES:
                    is_full = role_key in (User.Role.SUPER_ADMIN, User.Role.ADMIN)
                    RolePermissionSetting.objects.get_or_create(
                        role=role_key,
                        module=mod_key,
                        defaults={
                            'can_view': is_full or (role_key == User.Role.TRANSPORT_MANAGER and mod_key in ('dashboard', 'vehicles', 'drivers', 'customers', 'bookings', 'trips', 'fuel', 'expenses', 'maintenance', 'reports', 'notifications')) or (role_key == User.Role.ACCOUNTANT and mod_key in ('dashboard', 'customers', 'fuel', 'expenses', 'finance', 'reports', 'notifications')),
                            'can_create': is_full or (role_key == User.Role.TRANSPORT_MANAGER and mod_key in ('vehicles', 'drivers', 'customers', 'bookings', 'trips', 'fuel', 'expenses', 'maintenance')) or (role_key == User.Role.ACCOUNTANT and mod_key in ('fuel', 'expenses', 'finance')),
                            'can_edit': is_full or (role_key == User.Role.TRANSPORT_MANAGER and mod_key in ('vehicles', 'drivers', 'customers', 'bookings', 'trips', 'fuel', 'expenses', 'maintenance')) or (role_key == User.Role.ACCOUNTANT and mod_key in ('fuel', 'expenses', 'finance')),
                            'can_delete': (role_key == User.Role.SUPER_ADMIN),
                        },
                    )

            # 2. Demo Users (never modifying existing real users or creating duplicate Super Admins)
            user_specs = [
                ('demo_admin_apex', 'Ananya', 'Sharma', 'admin.apex@smarttms.local', '9820001001', User.Role.ADMIN, apex, branches[('DEMO-APEX', 'MUM-HO')], True),
                ('demo_tm_apex', 'Rohan', 'Patil', 'tm.apex@smarttms.local', '9820001002', User.Role.TRANSPORT_MANAGER, apex, branches[('DEMO-APEX', 'MUM-HO')], True),
                ('demo_tm_pune', 'Sneha', 'Joshi', 'tm.pune@smarttms.local', '9820001003', User.Role.TRANSPORT_MANAGER, apex, branches[('DEMO-APEX', 'PUN-01')], True),
                ('demo_acc_apex', 'Priya', 'Menon', 'acc.apex@smarttms.local', '9820001004', User.Role.ACCOUNTANT, apex, branches[('DEMO-APEX', 'MUM-HO')], True),
                ('demo_drv_vikram', 'Vikram', 'Rathore', 'vikram.drv@smarttms.local', '9820001005', User.Role.DRIVER, apex, branches[('DEMO-APEX', 'MUM-HO')], True),
                ('demo_drv_manoj', 'Manoj', 'Tiwari', 'manoj.drv@smarttms.local', '9820001006', User.Role.DRIVER, apex, branches[('DEMO-APEX', 'PUN-01')], True),
                ('demo_cust_rel', 'Siddharth', 'Mehta', 'procurement@relianceinfra.demo', '9820001007', User.Role.CUSTOMER, apex, branches[('DEMO-APEX', 'MUM-HO')], True),
                ('demo_cust_bharat', 'Kavita', 'Desai', 'dispatch@bharatheavy.demo', '9820001008', User.Role.CUSTOMER, apex, branches[('DEMO-APEX', 'PUN-01')], True),
                ('demo_inactive_user', 'Inactive', 'Tester', 'inactive.demo@smarttms.local', '9820001009', User.Role.TRANSPORT_MANAGER, apex, branches[('DEMO-APEX', 'MUM-HO')], False),
                ('demo_admin_zenith', 'Deepak', 'Hegde', 'admin.zenith@smarttms.local', '9845002001', User.Role.ADMIN, zenith, branches[('DEMO-ZENITH', 'BLR-HO')], True),
                ('demo_tm_zenith', 'Meera', 'Krishnan', 'tm.zenith@smarttms.local', '9845002002', User.Role.TRANSPORT_MANAGER, zenith, branches[('DEMO-ZENITH', 'BLR-HO')], True),
                ('demo_acc_zenith', 'Arvind', 'Murthy', 'acc.zenith@smarttms.local', '9845002003', User.Role.ACCOUNTANT, zenith, branches[('DEMO-ZENITH', 'BLR-HO')], True),
                ('demo_drv_karthik', 'Karthik', 'Nair', 'karthik.drv@smarttms.local', '9845002004', User.Role.DRIVER, zenith, branches[('DEMO-ZENITH', 'BLR-HO')], True),
                ('demo_cust_deccan', 'Naveen', 'Gowda', 'supply@deccanagro.demo', '9845002005', User.Role.CUSTOMER, zenith, branches[('DEMO-ZENITH', 'BLR-HO')], True),
            ]
            users = {}
            for uname, fname, lname, email, phone, role, org, br, active in user_specs:
                u, created = User.objects.get_or_create(
                    username=uname,
                    defaults={
                        'first_name': fname,
                        'last_name': lname,
                        'email': email,
                        'phone': phone,
                        'role': role,
                        'organization': org,
                        'branch': br,
                        'is_active': active,
                        'is_staff': (role == User.Role.ADMIN),
                    },
                )
                if created or reset_pw:
                    u.set_password(raw_password)
                    u.save()
                    created_passwords_used = True
                users[uname] = u
                self._track(counts, created)

            # 3. Vehicles
            vehicle_specs = [
                (apex, branches[('DEMO-APEX', 'MUM-HO')], 'MH04DX1001', 'Prima Express 01', Vehicle.VehicleType.HEAVY_TRUCK, 'Tata Motors', 'Prima 5530.S', 2023, Vehicle.OwnershipType.OWN, '', '', Decimal('0.00'), Decimal('35.00'), 118450, today + timedelta(days=180), today + timedelta(days=90), today + timedelta(days=200), today + timedelta(days=240), Vehicle.Status.ON_TRIP),
                (apex, branches[('DEMO-APEX', 'PUN-01')], 'MH12DX1002', 'Leyland Container 02', Vehicle.VehicleType.CONTAINER, 'Ashok Leyland', 'AVTR 3520', 2022, Vehicle.OwnershipType.OWN, '', '', Decimal('0.00'), Decimal('22.00'), 84200, today + timedelta(days=10), today + timedelta(days=60), today + timedelta(days=150), today + timedelta(days=190), Vehicle.Status.ON_TRIP),
                (apex, branches[('DEMO-APEX', 'MUM-HO')], 'MH04DX1003', 'BharatBenz Carrier 03', Vehicle.VehicleType.TRUCK, 'BharatBenz', '1923C', 2021, Vehicle.OwnershipType.OWN, '', '', Decimal('0.00'), Decimal('16.00'), 61500, today + timedelta(days=140), today - timedelta(days=5), today + timedelta(days=20), today + timedelta(days=120), Vehicle.Status.AVAILABLE),
                (apex, branches[('DEMO-APEX', 'AMD-01')], 'GJ01DX1004', 'Eicher City Tempo 04', Vehicle.VehicleType.TEMPO, 'Eicher', 'Pro 2049', 2024, Vehicle.OwnershipType.OWN, '', '', Decimal('0.00'), Decimal('4.50'), 45300, today + timedelta(days=210), today + timedelta(days=100), today + timedelta(days=300), today + timedelta(days=310), Vehicle.Status.AVAILABLE),
                (apex, branches[('DEMO-APEX', 'PUN-01')], 'MH14DX1005', 'Patel Hired Pickup 05', Vehicle.VehicleType.PICKUP, 'Mahindra', 'Bolero Pik-Up ExtraLong', 2022, Vehicle.OwnershipType.RENTED, 'Patel Fleet Owners', '9823004455', Decimal('3500.00'), Decimal('2.00'), 72900, today + timedelta(days=25), today + timedelta(days=45), today + timedelta(days=110), today + timedelta(days=130), Vehicle.Status.MAINTENANCE),
                (apex, branches[('DEMO-APEX', 'MUM-HO')], 'MH04DX1006', 'Volvo Heavy Trailer 06', Vehicle.VehicleType.TRAILER, 'Volvo', 'FMX 460', 2020, Vehicle.OwnershipType.OWN, '', '', Decimal('0.00'), Decimal('42.00'), 150200, today + timedelta(days=95), today + timedelta(days=75), today + timedelta(days=95), today + timedelta(days=160), Vehicle.Status.INACTIVE),
                (zenith, branches[('DEMO-ZENITH', 'BLR-HO')], 'KA01ZX2001', 'Zenith Eicher 6048', Vehicle.VehicleType.HEAVY_TRUCK, 'Eicher', 'Pro 6048', 2023, Vehicle.OwnershipType.OWN, '', '', Decimal('0.00'), Decimal('30.00'), 54100, today + timedelta(days=220), today + timedelta(days=130), today + timedelta(days=240), today + timedelta(days=250), Vehicle.Status.ON_TRIP),
                (zenith, branches[('DEMO-ZENITH', 'MAA-01')], 'TN09ZX2002', 'Zenith Ace Gold', Vehicle.VehicleType.PICKUP, 'Tata Motors', 'Ace Gold', 2024, Vehicle.OwnershipType.OWN, '', '', Decimal('0.00'), Decimal('1.50'), 29800, today + timedelta(days=190), today + timedelta(days=110), today + timedelta(days=210), today + timedelta(days=220), Vehicle.Status.AVAILABLE),
            ]
            vehicles = {}
            for org, br, reg, name, vtype, brand, model_name, yr, own, oname, ophone, orate, cap, odo, ins_exp, puc_exp, fit_exp, perm_exp, status in vehicle_specs:
                v, created = Vehicle.objects.get_or_create(
                    organization=org,
                    registration_number=reg,
                    defaults={
                        'branch': br,
                        'name': name,
                        'vehicle_type': vtype,
                        'brand': brand,
                        'model_name': model_name,
                        'manufacturing_year': yr,
                        'ownership_type': own,
                        'owner_name': oname,
                        'owner_phone': ophone,
                        'owner_rate_per_trip': orate,
                        'capacity_tons': cap,
                        'current_odometer': odo,
                        'rc_number': f'RC-{reg}',
                        'insurance_provider': 'ICICI Lombard Commercial',
                        'insurance_number': f'INS-{reg}',
                        'insurance_expiry': ins_exp,
                        'puc_number': f'PUC-{reg}',
                        'puc_expiry': puc_exp,
                        'fitness_number': f'FIT-{reg}',
                        'fitness_expiry': fit_exp,
                        'permit_number': f'PRM-{reg}',
                        'permit_expiry': perm_exp,
                        'status': status,
                        'notes': '[DEMO] Seeded fleet vehicle',
                    },
                )
                vehicles[reg] = v
                self._track(counts, created)

            # GPS tracker registration for MH04DX1001
            if not VehicleGPSTracker.objects.filter(vehicle=vehicles['MH04DX1001']).exists():
                generated_tracker_key = f"tms_demo_{secrets.token_hex(8)}"
                VehicleGPSTracker.objects.create(
                    vehicle=vehicles['MH04DX1001'],
                    device_id='DEMO-GPS-MH04-01',
                    device_name='Demo Teltonika FMB920',
                    api_key_hash=hash_device_key(generated_tracker_key),
                    is_active=True,
                    last_ping_at=timezone.now() - timedelta(minutes=8),
                )
                counts['created'] += 1
            else:
                counts['reused'] += 1

            # 4. Drivers, Attendance & Salary Records
            driver_specs = [
                (apex, branches[('DEMO-APEX', 'MUM-HO')], users['demo_drv_vikram'], 'Vikram Rathore', '9820001005', 'vikram.drv@smarttms.local', 'Panvel Sector 11, Navi Mumbai', 'MH04-DEMO-0001', today + timedelta(days=400), Driver.SalaryType.MONTHLY, Decimal('28000.00'), Decimal('3500.00'), Driver.Status.ON_TRIP),
                (apex, branches[('DEMO-APEX', 'PUN-01')], users['demo_drv_manoj'], 'Manoj Tiwari', '9820001006', 'manoj.drv@smarttms.local', 'Bhosari Sector 7, Pune', 'MH12-DEMO-0002', today + timedelta(days=12), Driver.SalaryType.PER_TRIP, Decimal('2200.00'), Decimal('1500.00'), Driver.Status.ON_TRIP),
                (apex, branches[('DEMO-APEX', 'AMD-01')], None, 'Sandeep Verma', '9820001015', 'sandeep.drv@smarttms.local', 'Narol Circle, Ahmedabad', 'GJ01-DEMO-0003', today - timedelta(days=3), Driver.SalaryType.MONTHLY, Decimal('24000.00'), Decimal('0.00'), Driver.Status.AVAILABLE),
                (apex, branches[('DEMO-APEX', 'PUN-01')], None, 'Arjun Yadav', '9820001016', 'arjun.drv@smarttms.local', 'Talegaon, Pune', 'MH14-DEMO-0004', today + timedelta(days=220), Driver.SalaryType.MONTHLY, Decimal('22000.00'), Decimal('0.00'), Driver.Status.ON_LEAVE),
                (zenith, branches[('DEMO-ZENITH', 'BLR-HO')], users['demo_drv_karthik'], 'Karthik Nair', '9845002004', 'karthik.drv@smarttms.local', 'Yeshwanthpur, Bengaluru', 'KA01-DEMO-0005', today + timedelta(days=300), Driver.SalaryType.MONTHLY, Decimal('30000.00'), Decimal('2000.00'), Driver.Status.ON_TRIP),
                (zenith, branches[('DEMO-ZENITH', 'MAA-01')], None, 'Prakash Shetty', '9845002015', 'prakash.drv@smarttms.local', 'Guindy Industrial Estate, Chennai', 'TN09-DEMO-0006', today + timedelta(days=180), Driver.SalaryType.PER_TRIP, Decimal('2500.00'), Decimal('0.00'), Driver.Status.AVAILABLE),
            ]
            drivers = {}
            for org, br, usr, fname, phone, email, addr, lic, lic_exp, stype, base_sal, adv_bal, status in driver_specs:
                drv, created = Driver.objects.get_or_create(
                    organization=org,
                    licence_number=lic,
                    defaults={
                        'branch': br,
                        'user': usr,
                        'full_name': fname,
                        'phone': phone,
                        'email': email,
                        'address': addr,
                        'date_of_birth': date(1990, 6, 15),
                        'joining_date': date(2023, 4, 1),
                        'licence_expiry': lic_exp,
                        'salary_type': stype,
                        'base_salary': base_sal,
                        'advance_balance': adv_bal,
                        'status': status,
                        'notes': '[DEMO] Seeded driver record',
                    },
                )
                drivers[lic] = drv
                self._track(counts, created)

            # Attendance (last 7 days)
            att_statuses = [
                DriverAttendance.Status.PRESENT,
                DriverAttendance.Status.PRESENT,
                DriverAttendance.Status.PRESENT,
                DriverAttendance.Status.HALF_DAY,
                DriverAttendance.Status.PRESENT,
                DriverAttendance.Status.PRESENT,
                DriverAttendance.Status.LEAVE,
            ]
            for lic, drv in drivers.items():
                if drv.status == Driver.Status.INACTIVE:
                    continue
                for offset, st in enumerate(att_statuses):
                    d_day = today - timedelta(days=offset)
                    _, created = DriverAttendance.objects.get_or_create(
                        driver=drv,
                        date=d_day,
                        defaults={
                            'organization': drv.organization,
                            'status': DriverAttendance.Status.LEAVE if (drv.status == Driver.Status.ON_LEAVE and offset == 0) else st,
                            'notes': '[DEMO] Attendance',
                            'marked_by': users['demo_tm_apex'] if drv.organization == apex else users['demo_tm_zenith'],
                        },
                    )
                    self._track(counts, created)

            # 5. Customers
            cust_specs = [
                (apex, branches[('DEMO-APEX', 'MUM-HO')], users['demo_cust_rel'], 'Reliance Infra Supply Co.', 'Siddharth Mehta', '9820001007', 'procurement@relianceinfra.demo', 'BKC Complex, Bandra East, Mumbai', '27AABCR1111M1Z9', Customer.CustomerType.CORPORATE, Decimal('500000.00')),
                (apex, branches[('DEMO-APEX', 'PUN-01')], users['demo_cust_bharat'], 'Bharat Heavy Metals', 'Kavita Desai', '9820001008', 'dispatch@bharatheavy.demo', 'Pimpri Industrial Belt, Pune', '27AABCB2222N1Z4', Customer.CustomerType.REGULAR, Decimal('300000.00')),
                (apex, branches[('DEMO-APEX', 'AMD-01')], None, 'Aarav Traders', 'Aarav Shah', '9825003010', 'aarav.traders@demo.local', 'Relief Road Market, Ahmedabad', '', Customer.CustomerType.INDIVIDUAL, Decimal('75000.00')),
                (apex, branches[('DEMO-APEX', 'MUM-HO')], None, 'Gujarat Express Brokers', 'Harish Chauhan', '9825003011', 'harish@geb.demo.local', 'GIDC Ankleshwar Highway Hub', '24AABCG3333P1Z1', Customer.CustomerType.BROKER, Decimal('400000.00')),
                (zenith, branches[('DEMO-ZENITH', 'BLR-HO')], users['demo_cust_deccan'], 'Deccan Agro Exports', 'Naveen Gowda', '9845002005', 'supply@deccanagro.demo', 'Yeshwanthpur APMC Yard, Bengaluru', '29AABCD4444Q1Z8', Customer.CustomerType.CORPORATE, Decimal('450000.00')),
            ]
            customers = {}
            for org, br, usr, name, cperson, mobile, email, addr, gst, ctype, climit in cust_specs:
                cust, created = Customer.objects.get_or_create(
                    organization=org,
                    name=name,
                    defaults={
                        'branch': br,
                        'user': usr,
                        'contact_person': cperson,
                        'mobile': mobile,
                        'email': email,
                        'address': addr,
                        'billing_address': addr,
                        'gst_number': gst,
                        'customer_type': ctype,
                        'credit_limit': climit,
                        'is_active': True,
                        'notes': '[DEMO] Seeded customer',
                    },
                )
                customers[name] = cust
                self._track(counts, created)

            # 6. Bookings (covering all 6 statuses)
            booking_specs = [
                {
                    'booking_id': 'BK-DEMO-0001',
                    'org': apex,
                    'br': branches[('DEMO-APEX', 'MUM-HO')],
                    'cust': customers['Reliance Infra Supply Co.'],
                    'date': this_month_early,
                    'p_addr': 'JNPT Port Gate 2, Navi Mumbai',
                    'd_addr': 'Hinjewadi Phase II, Pune',
                    'p_lat': Decimal('18.951000'), 'p_lng': Decimal('72.950000'),
                    'd_lat': Decimal('18.591300'), 'd_lng': Decimal('73.738900'),
                    'dist': Decimal('148.00'),
                    'material': 'Structural Steel Beams',
                    'weight': Decimal('24.00'), 'qty': Decimal('12.00'),
                    't_chg': Decimal('22000.00'), 'l_chg': Decimal('1500.00'), 'u_chg': Decimal('1500.00'), 'o_chg': Decimal('500.00'),
                    'adv': Decimal('5000.00'),
                    'exp_del': this_month_early + timedelta(days=1),
                    'veh': vehicles['MH04DX1003'],
                    'drv': drivers['GJ01-DEMO-0003'],
                    'status': Booking.Status.DELIVERED,
                    'creator': users['demo_tm_apex'],
                },
                {
                    'booking_id': 'BK-DEMO-0002',
                    'org': apex,
                    'br': branches[('DEMO-APEX', 'PUN-01')],
                    'cust': customers['Bharat Heavy Metals'],
                    'date': last_month_mid,
                    'p_addr': 'Chakan MIDC Unit 4, Pune',
                    'd_addr': 'Ambad Industrial Estate, Nashik',
                    'p_lat': Decimal('18.760600'), 'p_lng': Decimal('73.863600'),
                    'd_lat': Decimal('19.959700'), 'd_lng': Decimal('73.757000'),
                    'dist': Decimal('210.00'),
                    'material': 'CNC Alloy Castings',
                    'weight': Decimal('18.50'), 'qty': Decimal('20.00'),
                    't_chg': Decimal('30000.00'), 'l_chg': Decimal('2000.00'), 'u_chg': Decimal('0.00'), 'o_chg': Decimal('0.00'),
                    'adv': Decimal('0.00'),
                    'exp_del': last_month_mid + timedelta(days=2),
                    'veh': vehicles['MH04DX1003'],
                    'drv': drivers['MH04-DEMO-0001'],
                    'status': Booking.Status.DELIVERED,
                    'creator': users['demo_tm_pune'],
                },
                {
                    'booking_id': 'BK-DEMO-0003',
                    'org': apex,
                    'br': branches[('DEMO-APEX', 'MUM-HO')],
                    'cust': customers['Reliance Infra Supply Co.'],
                    'date': today - timedelta(days=1),
                    'p_addr': 'Taloja Industrial Area, Navi Mumbai',
                    'd_addr': 'Hazira Logistics Terminal, Surat',
                    'p_lat': Decimal('19.060400'), 'p_lng': Decimal('73.116900'),
                    'd_lat': Decimal('21.116100'), 'd_lng': Decimal('72.655200'),
                    'dist': Decimal('284.00'),
                    'material': 'High-Voltage Power Transformers',
                    'weight': Decimal('28.00'), 'qty': Decimal('4.00'),
                    't_chg': Decimal('18500.00'), 'l_chg': Decimal('1200.00'), 'u_chg': Decimal('1200.00'), 'o_chg': Decimal('0.00'),
                    'adv': Decimal('6000.00'),
                    'exp_del': today + timedelta(days=1),
                    'veh': vehicles['MH04DX1001'],
                    'drv': drivers['MH04-DEMO-0001'],
                    'status': Booking.Status.IN_TRANSIT,
                    'creator': users['demo_tm_apex'],
                },
                {
                    'booking_id': 'BK-DEMO-0004',
                    'org': apex,
                    'br': branches[('DEMO-APEX', 'PUN-01')],
                    'cust': customers['Bharat Heavy Metals'],
                    'date': today - timedelta(days=2),
                    'p_addr': 'Bhosari MIDC Sector 10, Pune',
                    'd_addr': 'Electronic City Phase I, Bengaluru',
                    'p_lat': Decimal('18.629800'), 'p_lng': Decimal('73.847800'),
                    'd_lat': Decimal('12.845200'), 'd_lng': Decimal('77.660200'),
                    'dist': Decimal('840.00'),
                    'material': 'Precision Hydraulic Valves',
                    'weight': Decimal('19.00'), 'qty': Decimal('36.00'),
                    't_chg': Decimal('42000.00'), 'l_chg': Decimal('2500.00'), 'u_chg': Decimal('2500.00'), 'o_chg': Decimal('0.00'),
                    'adv': Decimal('0.00'),
                    'exp_del': today,
                    'veh': vehicles['MH12DX1002'],
                    'drv': drivers['MH12-DEMO-0002'],
                    'status': Booking.Status.IN_TRANSIT,
                    'creator': users['demo_tm_pune'],
                },
                {
                    'booking_id': 'BK-DEMO-0005',
                    'org': apex,
                    'br': branches[('DEMO-APEX', 'AMD-01')],
                    'cust': customers['Aarav Traders'],
                    'date': today,
                    'p_addr': 'Aslali Depot, Ahmedabad',
                    'd_addr': 'Makarpura GIDC, Vadodara',
                    'p_lat': Decimal('22.912000'), 'p_lng': Decimal('72.587000'),
                    'd_lat': Decimal('22.256400'), 'd_lng': Decimal('73.189500'),
                    'dist': Decimal('115.00'),
                    'material': 'Packaged FMCG Cartons',
                    'weight': Decimal('4.00'), 'qty': Decimal('80.00'),
                    't_chg': Decimal('8500.00'), 'l_chg': Decimal('500.00'), 'u_chg': Decimal('500.00'), 'o_chg': Decimal('0.00'),
                    'adv': Decimal('0.00'),
                    'exp_del': today + timedelta(days=1),
                    'veh': vehicles['GJ01DX1004'],
                    'drv': drivers['GJ01-DEMO-0003'],
                    'status': Booking.Status.VEHICLE_ASSIGNED,
                    'creator': users['demo_admin_apex'],
                },
                {
                    'booking_id': 'BK-DEMO-0006',
                    'org': apex,
                    'br': branches[('DEMO-APEX', 'MUM-HO')],
                    'cust': customers['Reliance Infra Supply Co.'],
                    'date': today,
                    'p_addr': 'Panvel Yard, Navi Mumbai',
                    'd_addr': 'MIHAN Cargo Hub, Nagpur',
                    'p_lat': Decimal('18.989400'), 'p_lng': Decimal('73.117500'),
                    'd_lat': Decimal('21.087000'), 'd_lng': Decimal('79.051000'),
                    'dist': Decimal('815.00'),
                    'material': 'Solar Mounting Frames',
                    'weight': Decimal('14.00'), 'qty': Decimal('50.00'),
                    't_chg': Decimal('36000.00'), 'l_chg': Decimal('1500.00'), 'u_chg': Decimal('1500.00'), 'o_chg': Decimal('0.00'),
                    'adv': Decimal('0.00'),
                    'exp_del': today + timedelta(days=4),
                    'veh': None, 'drv': None,
                    'status': Booking.Status.CONFIRMED,
                    'creator': users['demo_tm_apex'],
                },
                {
                    'booking_id': 'BK-DEMO-0007',
                    'org': apex,
                    'br': branches[('DEMO-APEX', 'MUM-HO')],
                    'cust': customers['Gujarat Express Brokers'],
                    'date': today,
                    'p_addr': 'Ankleshwar GIDC',
                    'd_addr': 'Vishwakarma Industrial Area, Jaipur',
                    'p_lat': None, 'p_lng': None, 'd_lat': None, 'd_lng': None,
                    'dist': Decimal('860.00'),
                    'material': 'Industrial Chemical Drums',
                    'weight': Decimal('12.00'), 'qty': Decimal('40.00'),
                    't_chg': Decimal('29000.00'), 'l_chg': Decimal('1000.00'), 'u_chg': Decimal('1000.00'), 'o_chg': Decimal('0.00'),
                    'adv': Decimal('0.00'),
                    'exp_del': today + timedelta(days=5),
                    'veh': None, 'drv': None,
                    'status': Booking.Status.PENDING,
                    'creator': users['demo_admin_apex'],
                },
                {
                    'booking_id': 'BK-DEMO-0008',
                    'org': apex,
                    'br': branches[('DEMO-APEX', 'AMD-01')],
                    'cust': customers['Aarav Traders'],
                    'date': last_month_early,
                    'p_addr': 'Sanand Industrial Park, Ahmedabad',
                    'd_addr': 'Rajkot Bypass',
                    'p_lat': None, 'p_lng': None, 'd_lat': None, 'd_lng': None,
                    'dist': Decimal('215.00'),
                    'material': 'Corrugated Packaging Boxes',
                    'weight': Decimal('3.20'), 'qty': Decimal('120.00'),
                    't_chg': Decimal('9000.00'), 'l_chg': Decimal('0.00'), 'u_chg': Decimal('0.00'), 'o_chg': Decimal('0.00'),
                    'adv': Decimal('0.00'),
                    'exp_del': last_month_early + timedelta(days=2),
                    'veh': None, 'drv': None,
                    'status': Booking.Status.CANCELLED,
                    'creator': users['demo_admin_apex'],
                },
                {
                    'booking_id': 'BK-DEMO-0009',
                    'org': zenith,
                    'br': branches[('DEMO-ZENITH', 'BLR-HO')],
                    'cust': customers['Deccan Agro Exports'],
                    'date': last_month_mid,
                    'p_addr': 'Yeshwanthpur APMC, Bengaluru',
                    'd_addr': 'Shamshabad Agri Park, Hyderabad',
                    'p_lat': Decimal('13.028500'), 'p_lng': Decimal('77.540900'),
                    'd_lat': Decimal('17.240300'), 'd_lng': Decimal('78.429400'),
                    'dist': Decimal('565.00'),
                    'material': 'Export Coffee & Spice Bags',
                    'weight': Decimal('20.00'), 'qty': Decimal('200.00'),
                    't_chg': Decimal('26000.00'), 'l_chg': Decimal('1000.00'), 'u_chg': Decimal('1000.00'), 'o_chg': Decimal('0.00'),
                    'adv': Decimal('0.00'),
                    'exp_del': last_month_mid + timedelta(days=2),
                    'veh': vehicles['TN09ZX2002'],
                    'drv': drivers['TN09-DEMO-0006'],
                    'status': Booking.Status.DELIVERED,
                    'creator': users['demo_tm_zenith'],
                },
                {
                    'booking_id': 'BK-DEMO-0010',
                    'org': zenith,
                    'br': branches[('DEMO-ZENITH', 'BLR-HO')],
                    'cust': customers['Deccan Agro Exports'],
                    'date': today - timedelta(days=1),
                    'p_addr': 'Peenya Logistics Yard, Bengaluru',
                    'd_addr': 'Chennai Port Gate 4, Chennai',
                    'p_lat': Decimal('13.032900'), 'p_lng': Decimal('77.527300'),
                    'd_lat': Decimal('13.082700'), 'd_lng': Decimal('80.292700'),
                    'dist': Decimal('348.00'),
                    'material': 'Cold-Pressed Oil Drums',
                    'weight': Decimal('24.00'), 'qty': Decimal('96.00'),
                    't_chg': Decimal('23000.00'), 'l_chg': Decimal('1200.00'), 'u_chg': Decimal('1200.00'), 'o_chg': Decimal('0.00'),
                    'adv': Decimal('5000.00'),
                    'exp_del': today + timedelta(days=1),
                    'veh': vehicles['KA01ZX2001'],
                    'drv': drivers['KA01-DEMO-0005'],
                    'status': Booking.Status.IN_TRANSIT,
                    'creator': users['demo_tm_zenith'],
                },
            ]
            bookings = {}
            for bs in booking_specs:
                bk, created = Booking.objects.get_or_create(
                    booking_id=bs['booking_id'],
                    defaults={
                        'organization': bs['org'],
                        'branch': bs['br'],
                        'customer': bs['cust'],
                        'booking_date': bs['date'],
                        'pickup_address': bs['p_addr'],
                        'delivery_address': bs['d_addr'],
                        'pickup_lat': bs['p_lat'],
                        'pickup_lng': bs['p_lng'],
                        'delivery_lat': bs['d_lat'],
                        'delivery_lng': bs['d_lng'],
                        'estimated_distance_km': bs['dist'],
                        'material_description': bs['material'],
                        'weight': bs['weight'],
                        'quantity': bs['qty'],
                        'transport_charges': bs['t_chg'],
                        'loading_charges': bs['l_chg'],
                        'unloading_charges': bs['u_chg'],
                        'other_charges': bs['o_chg'],
                        'advance_amount': bs['adv'],
                        'expected_delivery_date': bs['exp_del'],
                        'assigned_vehicle': bs['veh'],
                        'assigned_driver': bs['drv'],
                        'status': bs['status'],
                        'special_instructions': '[DEMO] Handle with care; verify seal on arrival.',
                        'cancellation_reason': 'Customer rescheduled consignment next quarter' if bs['status'] == Booking.Status.CANCELLED else '',
                        'created_by': bs['creator'],
                    },
                )
                bookings[bs['booking_id']] = bk
                self._track(counts, created)

            # 7. Trips + Sample Delivery Proof/Signature Media + GPS Coordinates
            now = timezone.now()
            last_month_dt = timezone.make_aware(datetime.combine(last_month_mid, time(10, 30))) if timezone.is_naive(datetime.combine(last_month_mid, time(10, 30))) else datetime.combine(last_month_mid, time(10, 30))
            this_month_dt = timezone.make_aware(datetime.combine(this_month_early, time(9, 15))) if timezone.is_naive(datetime.combine(this_month_early, time(9, 15))) else datetime.combine(this_month_early, time(9, 15))

            trip_specs = [
                ('TR-DEMO-0001', bookings['BK-DEMO-0001'], vehicles['MH04DX1003'], drivers['GJ01-DEMO-0003'], this_month_dt, this_month_dt + timedelta(hours=6), 61350, 61500, Trip.Status.COMPLETED, True, True),
                ('TR-DEMO-0002', bookings['BK-DEMO-0002'], vehicles['MH04DX1003'], drivers['MH04-DEMO-0001'], last_month_dt, last_month_dt + timedelta(hours=8), 61130, 61350, Trip.Status.COMPLETED, True, False),
                ('TR-DEMO-0003', bookings['BK-DEMO-0003'], vehicles['MH04DX1001'], drivers['MH04-DEMO-0001'], now - timedelta(hours=4), None, 118290, None, Trip.Status.IN_TRANSIT, False, False),
                ('TR-DEMO-0004', bookings['BK-DEMO-0004'], vehicles['MH12DX1002'], drivers['MH12-DEMO-0002'], now - timedelta(hours=10), None, 83920, None, Trip.Status.LOADING, False, False),
                ('TR-DEMO-0005', bookings['BK-DEMO-0005'], vehicles['GJ01DX1004'], drivers['GJ01-DEMO-0003'], None, None, 45300, None, Trip.Status.SCHEDULED, False, False),
                ('TR-DEMO-0006', bookings['BK-DEMO-0009'], vehicles['TN09ZX2002'], drivers['TN09-DEMO-0006'], last_month_dt, last_month_dt + timedelta(hours=14), 29230, 29800, Trip.Status.COMPLETED, True, False),
                ('TR-DEMO-0007', bookings['BK-DEMO-0010'], vehicles['KA01ZX2001'], drivers['KA01-DEMO-0005'], now - timedelta(hours=3), None, 53910, None, Trip.Status.IN_TRANSIT, False, False),
            ]
            trips = {}
            for tid, bk, veh, drv, st_time, arr_time, skm, ekm, status, attach_media, is_this_month in trip_specs:
                tr, created = Trip.objects.get_or_create(
                    trip_id=tid,
                    defaults={
                        'organization': bk.organization,
                        'branch': bk.branch,
                        'booking': bk,
                        'vehicle': veh,
                        'driver': drv,
                        'starting_location': bk.pickup_address,
                        'destination': bk.delivery_address,
                        'start_time': st_time,
                        'expected_arrival': (st_time + timedelta(hours=10)) if st_time else None,
                        'actual_arrival': arr_time,
                        'starting_km': skm,
                        'ending_km': ekm,
                        'status': status,
                        'customer_confirmed': (status == Trip.Status.COMPLETED),
                        'confirmed_by_name': f'{bk.customer.contact_person or bk.customer.name}' if status == Trip.Status.COMPLETED else '',
                        'confirmed_at': arr_time if status == Trip.Status.COMPLETED else None,
                        'notes': '[DEMO] Operational trip record',
                        'created_by': bk.created_by,
                    },
                )
                if created:
                    if status == Trip.Status.COMPLETED and not is_this_month:
                        Trip.objects.filter(pk=tr.pk).update(created_at=last_month_dt)
                    if attach_media:
                        if not tr.delivery_proof:
                            tr.delivery_proof.save(f'demo_proof_{tid}.png', ContentFile(_make_demo_png_bytes(f'Proof: {tid}')), save=False)
                        if not tr.customer_signature:
                            tr.customer_signature.save(f'demo_sig_{tid}.png', ContentFile(_make_demo_png_bytes(f'Signed: {bk.customer.name[:24]}', (22, 163, 74))), save=False)
                        tr.save()
                trips[tid] = tr
                self._track(counts, created)

            # Realistically tagged [DEMO] GPS coordinates for testing Live Tracking, History, Customer Portal & QR pages
            gps_specs = [
                # Live trip TR-DEMO-0003 (Mumbai -> Surat corridor, recent pings)
                (trips['TR-DEMO-0003'], Decimal('19.060400'), Decimal('73.116900'), Decimal('48.50'), 118290, TripLocationLog.Source.DRIVER_PORTAL, '[DEMO] Departed Taloja Yard', 120),
                (trips['TR-DEMO-0003'], Decimal('19.696700'), Decimal('72.769900'), Decimal('62.00'), 118365, TripLocationLog.Source.GPS_DEVICE, '[DEMO] Crossing Palghar NH-48', 42),
                (trips['TR-DEMO-0003'], Decimal('20.397400'), Decimal('72.832800'), Decimal('58.00'), 118450, TripLocationLog.Source.GPS_DEVICE, '[DEMO] Near Vapi Toll Plaza', 8),
                # Active trip TR-DEMO-0004 with Outdated GPS signal (95 minutes ago)
                (trips['TR-DEMO-0004'], Decimal('18.629800'), Decimal('73.847800'), Decimal('45.00'), 83920, TripLocationLog.Source.MANUAL, '[DEMO] Pune Departure Checkpoint', 210),
                (trips['TR-DEMO-0004'], Decimal('17.680500'), Decimal('74.018300'), Decimal('54.00'), 84050, TripLocationLog.Source.MANUAL, '[DEMO] Satara Highway Rest Stop', 95),
                # Completed trip TR-DEMO-0001 breadcrumbs
                (trips['TR-DEMO-0001'], Decimal('18.951000'), Decimal('72.950000'), Decimal('52.00'), 61350, TripLocationLog.Source.DRIVER_PORTAL, '[DEMO] JNPT Gate Exit', 1440),
                (trips['TR-DEMO-0001'], Decimal('18.755700'), Decimal('73.409100'), Decimal('55.00'), 61425, TripLocationLog.Source.DRIVER_PORTAL, '[DEMO] Lonavala Expressway', 1320),
                (trips['TR-DEMO-0001'], Decimal('18.591300'), Decimal('73.738900'), Decimal('0.00'), 61500, TripLocationLog.Source.DRIVER_PORTAL, '[DEMO] Hinjewadi Unloaded', 1200),
                # Zenith live trip TR-DEMO-0007 (Bengaluru -> Chennai corridor)
                (trips['TR-DEMO-0007'], Decimal('13.032900'), Decimal('77.527300'), Decimal('50.00'), 53910, TripLocationLog.Source.MANUAL, '[DEMO] Peenya Yard Dispatch', 90),
                (trips['TR-DEMO-0007'], Decimal('12.916500'), Decimal('79.132500'), Decimal('64.00'), 54080, TripLocationLog.Source.MANUAL, '[DEMO] Vellore Bypass NH-48', 12),
            ]
            for tr, lat, lng, spd, odo, src, note, mins_ago in gps_specs:
                exists = TripLocationLog.objects.filter(trip=tr, location_note=note).exists()
                if not exists:
                    pt = TripLocationLog.objects.create(
                        trip=tr,
                        vehicle=tr.vehicle,
                        latitude=lat,
                        longitude=lng,
                        speed_kmh=spd,
                        odometer_km=odo,
                        source=src,
                        location_note=note,
                        recorded_by=tr.driver.user or users['demo_tm_apex'],
                    )
                    TripLocationLog.objects.filter(pk=pt.pk).update(recorded_at=now - timedelta(minutes=mins_ago))
                    counts['created'] += 1
                else:
                    counts['reused'] += 1

            # 8. Fuel Entries (synced cleanly to Expense 1:1)
            fuel_specs = [
                (trips['TR-DEMO-0001'], vehicles['MH04DX1003'], drivers['GJ01-DEMO-0003'], this_month_early, Decimal('55.00'), Decimal('94.50'), 'HPCL Express Fuel Point, Khalapur', 61410, '[DEMO] Trip 1 diesel'),
                (trips['TR-DEMO-0002'], vehicles['MH04DX1003'], drivers['MH04-DEMO-0001'], last_month_mid, Decimal('72.00'), Decimal('93.80'), 'IndianOil Highway Pump, Sinnar', 61240, '[DEMO] Trip 2 diesel'),
                (trips['TR-DEMO-0003'], vehicles['MH04DX1001'], drivers['MH04-DEMO-0001'], today - timedelta(days=1), Decimal('110.00'), Decimal('94.80'), 'BPCL Ghar Pump, Manor NH-48', 118340, '[DEMO] Trip 3 diesel'),
                (trips['TR-DEMO-0004'], vehicles['MH12DX1002'], drivers['MH12-DEMO-0002'], today - timedelta(days=2), Decimal('140.00'), Decimal('95.20'), 'Reliance Jio-bp, Satara Highway', 84040, '[DEMO] Trip 4 diesel'),
                (trips['TR-DEMO-0006'], vehicles['TN09ZX2002'], drivers['TN09-DEMO-0006'], last_month_mid, Decimal('60.00'), Decimal('96.00'), 'Shell Commercial, Kurnool NH-44', 29520, '[DEMO] Zenith Trip 6 diesel'),
                (trips['TR-DEMO-0007'], vehicles['KA01ZX2001'], drivers['KA01-DEMO-0005'], today, Decimal('95.00'), Decimal('95.40'), 'IndianOil, Krishnagiri Toll', 54010, '[DEMO] Zenith Trip 7 diesel'),
            ]
            for tr, veh, drv, fdate, qty, rate, station, odo, note in fuel_specs:
                fe, created = FuelEntry.objects.get_or_create(
                    organization=veh.organization,
                    vehicle=veh,
                    fuel_date=fdate,
                    fuel_station=station,
                    defaults={
                        'branch': veh.branch,
                        'trip': tr,
                        'driver': drv,
                        'fuel_type': FuelEntry.FuelType.DIESEL,
                        'quantity_litres': qty,
                        'rate_per_litre': rate,
                        'odometer_reading': odo,
                        'notes': note,
                        'created_by': tr.created_by,
                    },
                )
                sync_fuel_expense(fe, user=tr.created_by)
                self._track(counts, created)

            # Standalone trip/ops Expenses (Tolls, Loading, Unloading, Parking)
            exp_specs = [
                (apex, branches[('DEMO-APEX', 'MUM-HO')], vehicles['MH04DX1003'], trips['TR-DEMO-0001'], Expense.Category.TOLL, Decimal('840.00'), this_month_early, 'DEMO-EXP-001', 'Mumbai-Pune Expressway Toll'),
                (apex, branches[('DEMO-APEX', 'MUM-HO')], vehicles['MH04DX1003'], trips['TR-DEMO-0001'], Expense.Category.LOADING, Decimal('1200.00'), this_month_early, 'DEMO-EXP-002', 'JNPT Gate Crane Loading'),
                (apex, branches[('DEMO-APEX', 'PUN-01')], vehicles['MH04DX1003'], trips['TR-DEMO-0002'], Expense.Category.TOLL, Decimal('1150.00'), last_month_mid, 'DEMO-EXP-003', 'Pune-Nashik NH-60 Toll'),
                (apex, branches[('DEMO-APEX', 'MUM-HO')], vehicles['MH04DX1001'], trips['TR-DEMO-0003'], Expense.Category.FASTAG, Decimal('1620.00'), today - timedelta(days=1), 'DEMO-EXP-004', 'NH-48 Charoti & Bhagwada FASTag'),
                (apex, branches[('DEMO-APEX', 'PUN-01')], vehicles['MH12DX1002'], trips['TR-DEMO-0004'], Expense.Category.UNLOADING, Decimal('1800.00'), today - timedelta(days=1), 'DEMO-EXP-005', 'Transit Hub Unloading Gang'),
                (zenith, branches[('DEMO-ZENITH', 'BLR-HO')], vehicles['KA01ZX2001'], trips['TR-DEMO-0007'], Expense.Category.FASTAG, Decimal('980.00'), today, 'DEMO-EXP-006', 'Bengaluru-Chennai FASTag'),
            ]
            for org, br, veh, tr, cat, amt, edate, ref, desc in exp_specs:
                _, created = Expense.objects.get_or_create(
                    organization=org,
                    reference_number=ref,
                    defaults={
                        'branch': br,
                        'category': cat,
                        'vehicle': veh,
                        'trip': tr,
                        'amount': amt,
                        'expense_date': edate,
                        'description': f'[DEMO] {desc}',
                        'payment_method': Expense.PaymentMethod.FASTAG if cat == Expense.Category.FASTAG else Expense.PaymentMethod.CASH,
                        'created_by': users['demo_acc_apex'] if org == apex else users['demo_acc_zenith'],
                    },
                )
                self._track(counts, created)

            # 9. Maintenance Records (synced to Expense + repeated-issue + overdue prediction triggers)
            maint_specs = [
                # GJ01DX1004 has current_odometer=45300; last oil service at 36000 -> next_km=46000 -> 700km left -> Due Soon!
                (vehicles['GJ01DX1004'], MaintenanceRecord.MaintenanceType.ENGINE_OIL, today - timedelta(days=65), 36000, 'Shreeji Commercial Motors', Decimal('5200.00'), today + timedelta(days=115), 46000, MaintenanceRecord.Status.COMPLETED, '[DEMO] 15W40 Engine oil & filter'),
                # MH14DX1005 has 3 recent maintenance records -> Repeated Issues alert + 1 active In Progress matching status=maintenance
                (vehicles['MH14DX1005'], MaintenanceRecord.MaintenanceType.BRAKE_INSPECTION, today - timedelta(days=45), 71800, 'Chakan Fleet Garage', Decimal('4100.00'), today + timedelta(days=135), 91800, MaintenanceRecord.Status.COMPLETED, '[DEMO] Brake pad & booster check'),
                (vehicles['MH14DX1005'], MaintenanceRecord.MaintenanceType.TYRE_REPLACEMENT, today - timedelta(days=20), 72400, 'National Tyre Works', Decimal('14500.00'), today + timedelta(days=345), 112400, MaintenanceRecord.Status.COMPLETED, '[DEMO] Rear axle radial tyres'),
                (vehicles['MH14DX1005'], MaintenanceRecord.MaintenanceType.REPAIR, today - timedelta(days=1), 72900, 'Chakan Fleet Garage', Decimal('6800.00'), today + timedelta(days=90), 82900, MaintenanceRecord.Status.IN_PROGRESS, '[DEMO] Suspension leaf spring replacement'),
                # MH04DX1003 servicing last month (creates overdue general/oil prediction if odometer exceeds next_service_km or date)
                (vehicles['MH04DX1003'], MaintenanceRecord.MaintenanceType.SERVICING, last_month_early, 58000, 'Metro Fleet Service', Decimal('8900.00'), today - timedelta(days=2), 62000, MaintenanceRecord.Status.COMPLETED, '[DEMO] Full 60K servicing'),
                # Zenith maintenance
                (vehicles['KA01ZX2001'], MaintenanceRecord.MaintenanceType.BATTERY_INSPECTION, last_month_mid, 51200, 'Peenya Auto Electricals', Decimal('2400.00'), today + timedelta(days=320), 81200, MaintenanceRecord.Status.COMPLETED, '[DEMO] Dual battery load test & terminals'),
            ]
            for veh, mtype, sdate, odo, gname, cost, ndate, nkm, status, desc in maint_specs:
                mr, created = MaintenanceRecord.objects.get_or_create(
                    organization=veh.organization,
                    vehicle=veh,
                    maintenance_type=mtype,
                    service_date=sdate,
                    defaults={
                        'branch': veh.branch,
                        'odometer_reading': odo,
                        'garage_name': gname,
                        'garage_contact': '9811223344',
                        'service_cost': cost,
                        'next_service_date': ndate,
                        'next_service_km': nkm,
                        'status': status,
                        'description': desc,
                        'created_by': users['demo_tm_apex'] if veh.organization == apex else users['demo_tm_zenith'],
                    },
                )
                sync_maintenance_expense(mr, user=mr.created_by)
                self._track(counts, created)

            # 10. Invoices & Payments (consistent accounting ledger, no double counting!)
            inv_specs = [
                ('INV-DEMO-0001', 'LR-DEMO-0001', bookings['BK-DEMO-0001'], trips['TR-DEMO-0001'], this_month_early, this_month_early + timedelta(days=15), True, Decimal('5.00'), False, Decimal('0.00'), 'EWB-DEMO-10001', 'Paid intra-state GST invoice'),
                ('INV-DEMO-0002', 'LR-DEMO-0002', bookings['BK-DEMO-0002'], trips['TR-DEMO-0002'], last_month_mid, today - timedelta(days=10), True, Decimal('5.00'), False, Decimal('0.00'), 'EWB-DEMO-10002', 'Overdue partially paid invoice'),
                ('INV-DEMO-0003', 'LR-DEMO-0003', bookings['BK-DEMO-0003'], trips['TR-DEMO-0003'], today - timedelta(days=1), today + timedelta(days=2), True, Decimal('5.00'), True, Decimal('0.00'), 'EWB-DEMO-10003', 'Upcoming due interstate invoice with pending customer UTR'),
                ('INV-DEMO-0004', 'LR-DEMO-0004', bookings['BK-DEMO-0004'], trips['TR-DEMO-0004'], today - timedelta(days=2), today, True, Decimal('5.00'), True, Decimal('0.00'), 'EWB-DEMO-10004', 'Due today interstate invoice'),
                ('INV-DEMO-0005', 'LR-DEMO-0005', bookings['BK-DEMO-0009'], trips['TR-DEMO-0006'], last_month_mid, last_month_mid + timedelta(days=15), True, Decimal('12.00'), True, Decimal('0.00'), 'EWB-DEMO-20001', 'Zenith paid interstate GST invoice'),
            ]
            invoices = {}
            for inum, lrnum, bk, tr, idate, ddate, is_gst, gr, is_inter, disc, ewb, note in inv_specs:
                inv, created = Invoice.objects.get_or_create(
                    invoice_number=inum,
                    defaults={
                        'lr_number': lrnum,
                        'organization': bk.organization,
                        'branch': bk.branch,
                        'customer': bk.customer,
                        'booking': bk,
                        'trip': tr,
                        'invoice_date': idate,
                        'due_date': ddate,
                        'is_gst': is_gst,
                        'gst_rate': gr,
                        'is_interstate': is_inter,
                        'transport_charges': bk.transport_charges,
                        'loading_charges': bk.loading_charges,
                        'unloading_charges': bk.unloading_charges,
                        'additional_charges': bk.other_charges,
                        'discount': disc,
                        'eway_bill_number': ewb,
                        'notes': f'[DEMO] {note}',
                        'created_by': users['demo_acc_apex'] if bk.organization == apex else users['demo_acc_zenith'],
                    },
                )
                invoices[inum] = inv
                self._track(counts, created)

            cust_pay_specs = [
                ('RCP-DEMO-0001', invoices['INV-DEMO-0001'], bookings['BK-DEMO-0001'], Payment.Category.ADVANCE, Decimal('5000.00'), this_month_early, Payment.PaymentMethod.UPI, 'UTR-DEMO-0001', Payment.Status.COMPLETED),
                ('RCP-DEMO-0002', invoices['INV-DEMO-0001'], bookings['BK-DEMO-0001'], Payment.Category.FULL, Decimal('21775.00'), this_month_early + timedelta(days=2), Payment.PaymentMethod.BANK_TRANSFER, 'NEFT-DEMO-0002', Payment.Status.COMPLETED),
                ('RCP-DEMO-0003', invoices['INV-DEMO-0002'], bookings['BK-DEMO-0002'], Payment.Category.PARTIAL, Decimal('15000.00'), last_month_end, Payment.PaymentMethod.CHEQUE, 'CHQ-DEMO-0003', Payment.Status.COMPLETED),
                ('RCP-DEMO-0004', invoices['INV-DEMO-0003'], bookings['BK-DEMO-0003'], Payment.Category.ADVANCE, Decimal('6000.00'), today - timedelta(days=1), Payment.PaymentMethod.UPI, 'UTR-DEMO-0004', Payment.Status.COMPLETED),
                ('RCP-DEMO-0005', invoices['INV-DEMO-0003'], bookings['BK-DEMO-0003'], Payment.Category.INVOICE_PAYMENT, Decimal('5000.00'), today, Payment.PaymentMethod.ONLINE, 'UTR-DEMO-PENDING-901', Payment.Status.PENDING),
                ('RCP-DEMO-0006', invoices['INV-DEMO-0005'], bookings['BK-DEMO-0009'], Payment.Category.FULL, Decimal('31360.00'), last_month_end, Payment.PaymentMethod.BANK_TRANSFER, 'NEFT-DEMO-0006', Payment.Status.COMPLETED),
            ]
            for rcp, inv, bk, cat, amt, pdate, pmeth, ref, status in cust_pay_specs:
                _, created = Payment.objects.get_or_create(
                    receipt_number=rcp,
                    defaults={
                        'organization': inv.organization,
                        'branch': inv.branch,
                        'party_type': Payment.PartyType.CUSTOMER,
                        'payment_category': cat,
                        'customer': inv.customer,
                        'booking': bk,
                        'invoice': inv,
                        'amount': amt,
                        'payment_date': pdate,
                        'payment_method': pmeth,
                        'reference_number': ref,
                        'status': status,
                        'notes': '[DEMO] Customer payment record',
                        'created_by': users['demo_acc_apex'] if inv.organization == apex else users['demo_acc_zenith'],
                    },
                )
                inv.sync_payments()
                inv.save()
                self._track(counts, created)

            # 11. Driver Salary Records & Driver/Owner Payouts
            prev_m, prev_y = last_month_mid.month, last_month_mid.year
            sal1, created = DriverSalaryRecord.objects.get_or_create(
                driver=drivers['MH04-DEMO-0001'],
                month=prev_m,
                year=prev_y,
                defaults={
                    'organization': apex,
                    'present_days': 25,
                    'trips_completed': 4,
                    'gross_salary': Decimal('28000.00'),
                    'trip_allowance': Decimal('2500.00'),
                    'advance_deducted': Decimal('2000.00'),
                    'other_deductions': Decimal('0.00'),
                    'paid_amount': Decimal('28500.00'),
                    'notes': '[DEMO] Previous month salary settled',
                },
            )
            if created:
                sal1.recalculate_net()
                sal1.save()
            self._track(counts, created)

            sal2, created = DriverSalaryRecord.objects.get_or_create(
                driver=drivers['MH12-DEMO-0002'],
                month=today.month,
                year=today.year,
                defaults={
                    'organization': apex,
                    'present_days': 6,
                    'trips_completed': 1,
                    'gross_salary': Decimal('2200.00'),
                    'trip_allowance': Decimal('600.00'),
                    'advance_deducted': Decimal('0.00'),
                    'other_deductions': Decimal('0.00'),
                    'paid_amount': Decimal('0.00'),
                    'notes': '[DEMO] Current month pending salary payable',
                },
            )
            if created:
                sal2.recalculate_net()
                sal2.save()
            self._track(counts, created)

            # Driver salary payment + linked Expense (mirrors finance.views.payment_create)
            _, created = Payment.objects.get_or_create(
                receipt_number='RCP-DEMO-0007',
                defaults={
                    'organization': apex,
                    'branch': drivers['MH04-DEMO-0001'].branch,
                    'party_type': Payment.PartyType.DRIVER,
                    'payment_category': Payment.Category.SALARY,
                    'driver': drivers['MH04-DEMO-0001'],
                    'driver_salary_record': sal1,
                    'amount': Decimal('28500.00'),
                    'payment_date': last_month_end,
                    'payment_method': Payment.PaymentMethod.BANK_TRANSFER,
                    'reference_number': 'SAL-DEMO-0007',
                    'status': Payment.Status.COMPLETED,
                    'notes': '[DEMO] Monthly driver salary payout',
                    'created_by': users['demo_acc_apex'],
                },
            )
            if created:
                Expense.objects.get_or_create(
                    organization=apex,
                    reference_number='RCP-DEMO-0007',
                    defaults={
                        'branch': drivers['MH04-DEMO-0001'].branch,
                        'category': Expense.Category.DRIVER_PAYMENT,
                        'amount': Decimal('28500.00'),
                        'expense_date': last_month_end,
                        'description': '[DEMO] Driver Driver Salary to Vikram Rathore (RCP-DEMO-0007)',
                        'payment_method': Expense.PaymentMethod.BANK_TRANSFER,
                        'created_by': users['demo_acc_apex'],
                    },
                )
            self._track(counts, created)

            # Vehicle Owner Payment for rented MH14DX1005
            _, created = Payment.objects.get_or_create(
                receipt_number='RCP-DEMO-0008',
                defaults={
                    'organization': apex,
                    'branch': vehicles['MH14DX1005'].branch,
                    'party_type': Payment.PartyType.VEHICLE_OWNER,
                    'payment_category': Payment.Category.VEHICLE_RENT,
                    'vehicle': vehicles['MH14DX1005'],
                    'amount': Decimal('3500.00'),
                    'payment_date': this_month_early,
                    'payment_method': Payment.PaymentMethod.UPI,
                    'reference_number': 'OWN-DEMO-0008',
                    'status': Payment.Status.COMPLETED,
                    'notes': '[DEMO] Hired vehicle trip settlement to Patel Fleet Owners',
                    'created_by': users['demo_acc_apex'],
                },
            )
            if created:
                Expense.objects.get_or_create(
                    organization=apex,
                    reference_number='RCP-DEMO-0008',
                    defaults={
                        'branch': vehicles['MH14DX1005'].branch,
                        'category': Expense.Category.OTHER,
                        'vehicle': vehicles['MH14DX1005'],
                        'amount': Decimal('3500.00'),
                        'expense_date': this_month_early,
                        'description': '[DEMO] Vehicle owner hire/rent payment for MH14DX1005 (RCP-DEMO-0008)',
                        'payment_method': Expense.PaymentMethod.UPI,
                        'created_by': users['demo_acc_apex'],
                    },
                )
            self._track(counts, created)

            # 12. Customer Feedback / Complaints
            fb_specs = [
                (apex, customers['Reliance Infra Supply Co.'], bookings['BK-DEMO-0001'], CustomerFeedback.FeedbackType.FEEDBACK, '[DEMO] Smooth on-time delivery to Pune', 'Driver reached Hinjewadi gate well ahead of schedule.', 5, CustomerFeedback.Status.RESOLVED, 'Thank you for your feedback!'),
                (apex, customers['Bharat Heavy Metals'], bookings['BK-DEMO-0002'], CustomerFeedback.FeedbackType.COMPLAINT, '[DEMO] Invoice copy hardcopy request', 'Please courier signed POD copy along with LR-DEMO-0002.', 4, CustomerFeedback.Status.OPEN, ''),
                (zenith, customers['Deccan Agro Exports'], bookings['BK-DEMO-0009'], CustomerFeedback.FeedbackType.SUGGESTION, '[DEMO] Early morning dock slot preference', 'Prefer 06:00 AM reporting at Shamshabad Agri Park.', 5, CustomerFeedback.Status.IN_REVIEW, 'Noted by Bengaluru dispatch team.'),
            ]
            for org, cust, bk, ftype, subj, msg, rating, status, resp in fb_specs:
                _, created = CustomerFeedback.objects.get_or_create(
                    organization=org,
                    customer=cust,
                    subject=subj,
                    defaults={
                        'booking': bk,
                        'feedback_type': ftype,
                        'message': msg,
                        'rating': rating,
                        'status': status,
                        'admin_response': resp,
                        'resolved_by': users['demo_admin_apex'] if (org == apex and resp) else None,
                    },
                )
                self._track(counts, created)

            # 13. Notifications, ActivityLogs & Sample Assistant Chat
            notif_specs = [
                (users['demo_admin_apex'], apex, Notification.Category.EXPIRY, 'PUC Expired: MH04DX1003', 'Vehicle MH04DX1003 PUC expired; schedule renewal.', f"/vehicles/{vehicles['MH04DX1003'].pk}/", 'demo:notif:admin_apex:1'),
                (users['demo_acc_apex'], apex, Notification.Category.PAYMENT, 'Overdue Invoice: INV-DEMO-0002', 'Bharat Heavy Metals invoice INV-DEMO-0002 has Rs.18600.00 overdue.', f"/finance/invoices/{invoices['INV-DEMO-0002'].pk}/", 'demo:notif:acc_apex:1'),
                (users['demo_cust_rel'], apex, Notification.Category.TRIP, 'Shipment In Transit: BK-DEMO-0003', 'Your shipment under BK-DEMO-0003 is in transit via MH04DX1001.', f"/customer-portal/bookings/{bookings['BK-DEMO-0003'].pk}/", 'demo:notif:cust_rel:1'),
                (users['demo_drv_vikram'], apex, Notification.Category.TRIP, 'Active Assignment: TR-DEMO-0003', 'Trip TR-DEMO-0003 (Taloja -> Hazira Surat) is active.', f"/driver-portal/trips/{trips['TR-DEMO-0003'].pk}/", 'demo:notif:drv_vikram:1'),
                (users['demo_admin_zenith'], zenith, Notification.Category.BOOKING, 'Zenith Shipment In Transit', 'Trip TR-DEMO-0007 is en route to Chennai Port.', f"/trips/{trips['TR-DEMO-0007'].pk}/", 'demo:notif:admin_zenith:1'),
            ]
            for recip, org, cat, title, msg, link, ukey in notif_specs:
                _, created = Notification.objects.get_or_create(
                    recipient=recip,
                    unique_key=ukey,
                    defaults={
                        'organization': org,
                        'category': cat,
                        'title': title,
                        'message': msg,
                        'link': link,
                    },
                )
                self._track(counts, created)

            if not ActivityLog.objects.filter(organization=apex, module='seed_demo').exists():
                ActivityLog.objects.create(
                    user=users['demo_admin_apex'],
                    organization=apex,
                    action=ActivityLog.Action.CREATE,
                    module='seed_demo',
                    object_repr='DEMO-APEX',
                    description='[DEMO] Populated interconnected demo records for Apex Freight & Logistics.',
                )
                counts['created'] += 1
            else:
                counts['reused'] += 1

            if not ChatMessage.objects.filter(user=users['demo_admin_apex']).exists():
                ChatMessage.objects.create(
                    user=users['demo_admin_apex'],
                    organization=apex,
                    sender=ChatMessage.SenderRole.USER,
                    message='What is our total revenue this month?',
                )
                ChatMessage.objects.create(
                    user=users['demo_admin_apex'],
                    organization=apex,
                    sender=ChatMessage.SenderRole.ASSISTANT,
                    message='Ask any live question above or click a suggested prompt to query verified Apex database figures.',
                    structured_data={'links': [{'label': 'BI Analytics', 'url': '/reports/analytics/'}]},
                    provider=ChatMessage.Provider.RULE_BASED,
                )
                counts['created'] += 1
            else:
                counts['reused'] += 1

        creds_note = ''
        if created_passwords_used and not options.get('no_credentials_file'):
            creds_path = Path(settings.BASE_DIR) / 'DEMO_CREDENTIALS.local.md'
            lines = [
                '# Smart-TMS Local Development Demo Credentials',
                '',
                '> **LOCAL DEVELOPMENT ONLY** — This file is listed in `.gitignore` and must never be committed or used in production.',
                '',
                f'**Password assigned to seeded demo accounts:** `{raw_password}`',
                '',
                '| Username | Role | Organization | Branch | Portal URL |',
                '| :--- | :--- | :--- | :--- | :--- |',
            ]
            for uname, _, _, _, _, role, org, br, active in user_specs:
                portal = '/driver-portal/' if role == User.Role.DRIVER else ('/customer-portal/' if role == User.Role.CUSTOMER else '/')
                st = '' if active else ' (Inactive - should block login)'
                lines.append(f'| `{uname}` | {dict(User.Role.choices)[role]}{st} | {org.code} | {br.code} | `{portal}` |')
            if generated_tracker_key:
                lines.extend([
                    '',
                    '## Demo Hardware GPS Tracker Key',
                    f'- Vehicle: `MH04DX1001` | Header `X-GPS-Device-ID`: `DEMO-GPS-MH04-01` | Header `X-GPS-Device-Key`: `{generated_tracker_key}`',
                ])
            creds_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
            creds_note = (
                f'Demo credentials written to local gitignored file: {creds_path}\n'
                f'(Run with --password <custom_pass> --reset-passwords to change demo account passwords anytime.)'
            )

        self._print_summary(counts=counts, creds_note=creds_note)
