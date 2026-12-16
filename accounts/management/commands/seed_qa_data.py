"""
Repeatable, non-destructive QA dataset seeder for Smart-TMS.

Creates and reuses a dedicated organization ("Smart-TMS QA Testing Organization"),
permanent QA user accounts across all non-superadmin roles, and linked domain
records across vehicles, drivers, customers, bookings, trips, GPS logs, fuel,
expenses, maintenance, finance, notifications, and org-scoped website leads.

Safety guarantees:
- Never resets, truncates, or deletes any database table or non-QA record.
- Never modifies existing non-QA users, passwords, roles, or organizations.
- Never creates an additional Super Admin account.
- Requires password via --password or QA_DEFAULT_PASSWORD (never hardcoded).
"""

import os
from datetime import timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from accounts.models import User
from bookings.models import Booking, CustomerFeedback
from customers.models import Customer
from drivers.models import Driver, DriverAttendance, DriverSalaryRecord
from expenses.models import Expense, sync_fuel_expense, sync_maintenance_expense
from finance.models import Invoice, Payment, record_customer_payment_atomic
from finance.services import get_or_create_reminder_config
from fuel.models import FuelEntry
from maintenance.models import MaintenanceRecord
from maintenance.predictor import ensure_org_rules
from notifications.models import Notification
from notifications.services import get_or_create_preference
from organizations.models import Branch, Organization
from trips.models import Trip, TripLocationLog
from vehicles.models import Vehicle
from website.models import ContactInquiry, QuoteRequest


QA_ORG_NAME = 'Smart-TMS QA Testing Organization'
QA_ORG_CODE = 'QA-TMS-ORG'


class Command(BaseCommand):
    help = (
        'Idempotently create permanent QA organization, QA role accounts, and '
        'linked QA records without altering any existing non-QA data.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--password',
            type=str,
            default='',
            help='Password for newly created QA accounts (or set QA_DEFAULT_PASSWORD env var).',
        )
        parser.add_argument(
            '--summary',
            action='store_true',
            help='Print read-only counts of existing QA records without modifying anything.',
        )

    def _resolve_password(self, cli_password):
        raw = (cli_password or os.environ.get('QA_DEFAULT_PASSWORD', '')).strip()
        if len(raw) < 8:
            raise CommandError(
                'A QA password (at least 8 characters) must be passed via --password or QA_DEFAULT_PASSWORD.'
            )
        return raw

    def _print_summary(self):
        org = Organization.objects.filter(code=QA_ORG_CODE).first() or Organization.objects.filter(name=QA_ORG_NAME).first()
        if not org:
            self.stdout.write('QA Organization not found.')
            return
        self.stdout.write(f'QA Organization: {org.name} (id={org.pk}, code={org.code})')
        self.stdout.write(f'  Branches: {Branch.objects.filter(organization=org).count()}')
        self.stdout.write(f'  Users: {User.objects.filter(organization=org).count()}')
        self.stdout.write(f'  Vehicles: {Vehicle.objects.filter(organization=org).count()}')
        self.stdout.write(f'  Drivers: {Driver.objects.filter(organization=org).count()}')
        self.stdout.write(f'  Customers: {Customer.objects.filter(organization=org).count()}')
        self.stdout.write(f'  Bookings: {Booking.objects.filter(organization=org).count()}')
        self.stdout.write(f'  Trips: {Trip.objects.filter(organization=org).count()}')
        self.stdout.write(f'  Fuel Entries: {FuelEntry.objects.filter(organization=org).count()}')
        self.stdout.write(f'  Expenses: {Expense.objects.filter(organization=org).count()}')
        self.stdout.write(f'  Maintenance Records: {MaintenanceRecord.objects.filter(organization=org).count()}')
        self.stdout.write(f'  Invoices: {Invoice.objects.filter(organization=org).count()}')
        self.stdout.write(f'  Payments: {Payment.objects.filter(organization=org).count()}')
        self.stdout.write(f'  Notifications: {Notification.objects.filter(organization=org).count()}')
        self.stdout.write(f'  Website Quotes: {QuoteRequest.objects.filter(organization=org).count()}')
        self.stdout.write(f'  Website Inquiries: {ContactInquiry.objects.filter(organization=org).count()}')

    def _ensure_qa_user(self, *, username, role, password, org, branch, first_name, last_name, email, phone):
        if role == User.Role.SUPER_ADMIN:
            raise CommandError('Refusing to create a Super Admin QA account.')

        existing = User.objects.filter(username__iexact=username).first()
        if existing:
            if existing.organization_id != org.pk or existing.effective_role != role or existing.is_superuser:
                raise CommandError(
                    f'Existing user "{existing.username}" belongs to another org/role (org={existing.organization_id}, role={existing.role}); refusing to overwrite.'
                )
            get_or_create_preference(existing)
            return existing, False

        user = User.objects.create_user(
            username=username,
            email=email,
            password=password,
            first_name=first_name,
            last_name=last_name,
            phone=phone,
            role=role,
            organization=org,
            branch=branch,
            is_active=True,
            email_verified=True,
        )
        get_or_create_preference(user)
        return user, True

    def handle(self, *args, **options):
        if options.get('summary'):
            self._print_summary()
            return

        qa_password = self._resolve_password(options.get('password', ''))
        today = timezone.localdate()

        with transaction.atomic():
            org = Organization.objects.filter(code=QA_ORG_CODE).first()
            if not org:
                org = Organization.objects.filter(name=QA_ORG_NAME).first()
            if not org:
                org = Organization.objects.create(
                    name=QA_ORG_NAME,
                    code=QA_ORG_CODE,
                    email='qa-org@smart-tms.example',
                    phone='9900011000',
                    gst_number='27QATMS0000A1Z5',
                    address='QA Test Logistics Park, Sector 7, Pune',
                    city='Pune',
                    state='Maharashtra',
                    pincode='411001',
                    default_gst_rate=Decimal('5.00'),
                )
            ensure_org_rules(org)
            get_or_create_reminder_config(org)

            hub_branch, _ = Branch.objects.get_or_create(
                organization=org,
                code='QA-HUB',
                defaults={
                    'name': 'QA Main Hub',
                    'phone': '9900011001',
                    'email': 'qa-hub@smart-tms.example',
                    'manager_name': 'QA Admin',
                    'address': 'Plot QA-1, Industrial Logistics Park, Pune',
                    'city': 'Pune',
                    'state': 'Maharashtra',
                    'pincode': '411001',
                    'is_head_office': True,
                    'is_active': True,
                },
            )
            west_branch, _ = Branch.objects.get_or_create(
                organization=org,
                code='QA-WEST',
                defaults={
                    'name': 'QA West Hub',
                    'phone': '9900011002',
                    'email': 'qa-west@smart-tms.example',
                    'manager_name': 'QA Manager',
                    'address': 'Plot QA-2, Freight Corridor, Nashik',
                    'city': 'Nashik',
                    'state': 'Maharashtra',
                    'pincode': '422001',
                    'is_head_office': False,
                    'is_active': True,
                },
            )

            # QA Role Users (never touches existing accounts)
            user_specs = [
                ('steve', User.Role.CUSTOMER, 'Steve', 'QA', 'steve.qa@smart-tms.example', '9900022001'),
                ('qa_admin', User.Role.ADMIN, 'QA', 'Admin', 'qa.admin@smart-tms.example', '9900022002'),
                ('qa_transport_manager', User.Role.TRANSPORT_MANAGER, 'QA Transport', 'Manager', 'qa.tm@smart-tms.example', '9900022003'),
                ('qa_accountant', User.Role.ACCOUNTANT, 'QA', 'Accountant', 'qa.acc@smart-tms.example', '9900022004'),
                ('qa_driver', User.Role.DRIVER, 'QA Driver', 'Vikram', 'qa.driver@smart-tms.example', '9900022005'),
                ('qa_customer', User.Role.CUSTOMER, 'QA', 'Customer', 'qa.customer@smart-tms.example', '9900022006'),
            ]
            users = {}
            for uname, role, fname, lname, email, phone in user_specs:
                u, _ = self._ensure_qa_user(
                    username=uname,
                    role=role,
                    password=qa_password,
                    org=org,
                    branch=hub_branch,
                    first_name=fname,
                    last_name=lname,
                    email=email,
                    phone=phone,
                )
                users[uname] = u

            # Customers linked to steve & qa_customer
            cust_steve, _ = Customer.objects.get_or_create(
                user=users['steve'],
                defaults={
                    'organization': org,
                    'branch': hub_branch,
                    'name': 'Steve QA Logistics',
                    'contact_person': 'Steve QA',
                    'mobile': '9900022001',
                    'email': 'steve.qa@smart-tms.example',
                    'address': 'QA Warehouse 10, Chakan MIDC, Pune',
                    'billing_address': 'QA Warehouse 10, Chakan MIDC, Pune',
                    'gst_number': '27QASTV1234F1Z5',
                    'customer_type': Customer.CustomerType.REGULAR,
                },
            )
            cust_qa, _ = Customer.objects.get_or_create(
                user=users['qa_customer'],
                defaults={
                    'organization': org,
                    'branch': hub_branch,
                    'name': 'QA Horizon Shippers',
                    'contact_person': 'QA Customer',
                    'mobile': '9900022006',
                    'email': 'qa.customer@smart-tms.example',
                    'address': 'QA Dockyard 4, Ambad MIDC, Nashik',
                    'billing_address': 'QA Dockyard 4, Ambad MIDC, Nashik',
                    'gst_number': '27QAHOR5678G1Z9',
                    'customer_type': Customer.CustomerType.CORPORATE,
                },
            )

            # Drivers (qa_driver linked + standalone driver for completed trip)
            drv_linked, _ = Driver.objects.get_or_create(
                user=users['qa_driver'],
                defaults={
                    'organization': org,
                    'branch': hub_branch,
                    'full_name': 'QA Driver Vikram',
                    'phone': '9900022005',
                    'email': 'qa.driver@smart-tms.example',
                    'address': 'QA Driver Quarters, Pune',
                    'licence_number': 'QA-DL-2026-001',
                    'licence_expiry': today + timedelta(days=365),
                    'joining_date': today - timedelta(days=90),
                    'salary_type': Driver.SalaryType.MONTHLY,
                    'base_salary': Decimal('28000.00'),
                    'status': Driver.Status.ON_TRIP,
                },
            )
            drv_spare, _ = Driver.objects.get_or_create(
                organization=org,
                licence_number='QA-DL-2026-002',
                defaults={
                    'branch': west_branch,
                    'full_name': 'QA Driver Arjun',
                    'phone': '9900022099',
                    'email': 'qa.arjun@smart-tms.example',
                    'address': 'QA Annex, Nashik',
                    'licence_expiry': today + timedelta(days=240),
                    'joining_date': today - timedelta(days=60),
                    'salary_type': Driver.SalaryType.PER_TRIP,
                    'base_salary': Decimal('2200.00'),
                    'status': Driver.Status.AVAILABLE,
                },
            )
            DriverAttendance.objects.get_or_create(
                driver=drv_linked,
                date=today,
                defaults={
                    'organization': org,
                    'status': DriverAttendance.Status.PRESENT,
                    'notes': 'QA active duty attendance',
                },
            )
            sal_rec, _ = DriverSalaryRecord.objects.get_or_create(
                driver=drv_linked,
                month=today.month,
                year=today.year,
                defaults={
                    'organization': org,
                    'present_days': 22,
                    'trips_completed': 4,
                    'gross_salary': Decimal('28000.00'),
                    'advance_deducted': Decimal('2000.00'),
                    'other_deductions': Decimal('0.00'),
                    'paid_amount': Decimal('10000.00'),
                    'notes': 'QA monthly salary record',
                },
            )

            # Vehicles across types & statuses
            veh_avail, _ = Vehicle.objects.get_or_create(
                organization=org,
                registration_number='QA12TR1001',
                defaults={
                    'branch': hub_branch,
                    'name': 'QA Prima Heavy Truck',
                    'vehicle_type': Vehicle.VehicleType.HEAVY_TRUCK,
                    'brand': 'Tata Motors',
                    'model_name': 'Prima 5530',
                    'manufacturing_year': 2024,
                    'ownership_type': Vehicle.OwnershipType.OWN,
                    'capacity_tons': Decimal('16.00'),
                    'current_odometer': 42500,
                    'insurance_expiry': today + timedelta(days=180),
                    'puc_expiry': today + timedelta(days=90),
                    'status': Vehicle.Status.AVAILABLE,
                },
            )
            veh_trip, _ = Vehicle.objects.get_or_create(
                organization=org,
                registration_number='QA12CN1002',
                defaults={
                    'branch': hub_branch,
                    'name': 'QA Express Container',
                    'vehicle_type': Vehicle.VehicleType.CONTAINER,
                    'brand': 'Ashok Leyland',
                    'model_name': 'Boss 1920',
                    'manufacturing_year': 2023,
                    'ownership_type': Vehicle.OwnershipType.OWN,
                    'capacity_tons': Decimal('20.00'),
                    'current_odometer': 31200,
                    'insurance_expiry': today + timedelta(days=120),
                    'puc_expiry': today + timedelta(days=60),
                    'status': Vehicle.Status.ON_TRIP,
                },
            )
            veh_maint, _ = Vehicle.objects.get_or_create(
                organization=org,
                registration_number='QA12TP1003',
                defaults={
                    'branch': west_branch,
                    'name': 'QA City Tempo',
                    'vehicle_type': Vehicle.VehicleType.TEMPO,
                    'brand': 'Mahindra',
                    'model_name': 'Furio 7',
                    'manufacturing_year': 2022,
                    'ownership_type': Vehicle.OwnershipType.RENTED,
                    'owner_name': 'QA Fleet Rentals',
                    'owner_phone': '9900033003',
                    'owner_rate_per_trip': Decimal('4500.00'),
                    'capacity_tons': Decimal('5.00'),
                    'current_odometer': 18400,
                    'insurance_expiry': today + timedelta(days=15),
                    'puc_expiry': today + timedelta(days=45),
                    'status': Vehicle.Status.MAINTENANCE,
                },
            )

            # Bookings: Delivered, In Transit (confirmed/assigned), Pending, Cancelled
            bk_delivered, _ = Booking.objects.get_or_create(
                organization=org,
                material_description='QA Steel Coils (Delivered Sample)',
                defaults={
                    'branch': hub_branch,
                    'customer': cust_steve,
                    'booking_date': today - timedelta(days=4),
                    'pickup_address': 'Chakan Industrial Park, Pune',
                    'delivery_address': 'Bhiwandi Logistics Hub, Thane',
                    'estimated_distance_km': Decimal('155.00'),
                    'weight': Decimal('14.00'),
                    'weight_unit': Booking.WeightUnit.TONS,
                    'quantity': Decimal('10.00'),
                    'transport_charges': Decimal('22000.00'),
                    'loading_charges': Decimal('1000.00'),
                    'unloading_charges': Decimal('1000.00'),
                    'assigned_vehicle': veh_avail,
                    'assigned_driver': drv_spare,
                    'status': Booking.Status.DELIVERED,
                    'created_by': users['qa_admin'],
                },
            )
            bk_active, _ = Booking.objects.get_or_create(
                organization=org,
                material_description='QA Industrial Electronics (Active Trip)',
                defaults={
                    'branch': hub_branch,
                    'customer': cust_qa,
                    'booking_date': today - timedelta(days=1),
                    'pickup_address': 'Ambad MIDC, Nashik',
                    'delivery_address': 'Vashi Freight Terminal, Navi Mumbai',
                    'estimated_distance_km': Decimal('175.00'),
                    'weight': Decimal('8.50'),
                    'weight_unit': Booking.WeightUnit.TONS,
                    'quantity': Decimal('24.00'),
                    'transport_charges': Decimal('16500.00'),
                    'loading_charges': Decimal('750.00'),
                    'unloading_charges': Decimal('750.00'),
                    'assigned_vehicle': veh_trip,
                    'assigned_driver': drv_linked,
                    'status': Booking.Status.IN_TRANSIT,
                    'created_by': users['qa_transport_manager'],
                },
            )
            bk_pending, _ = Booking.objects.get_or_create(
                organization=org,
                material_description='QA Automotive Spares (Pending Review)',
                defaults={
                    'branch': hub_branch,
                    'customer': cust_steve,
                    'booking_date': today,
                    'pickup_address': 'Pimpri Industrial Belt, Pune',
                    'delivery_address': 'Satara MIDC Yard, Satara',
                    'estimated_distance_km': Decimal('115.00'),
                    'weight': Decimal('4.50'),
                    'weight_unit': Booking.WeightUnit.TONS,
                    'quantity': Decimal('12.00'),
                    'transport_charges': Decimal('11500.00'),
                    'loading_charges': Decimal('500.00'),
                    'unloading_charges': Decimal('500.00'),
                    'status': Booking.Status.PENDING,
                    'created_by': users['steve'],
                },
            )
            bk_confirmed, _ = Booking.objects.get_or_create(
                organization=org,
                material_description='QA Packaging Pallets (Confirmed Sample)',
                defaults={
                    'branch': west_branch,
                    'customer': cust_qa,
                    'booking_date': today,
                    'pickup_address': 'Sinnar MIDC, Nashik',
                    'delivery_address': 'Aurangabad Depot, MH',
                    'estimated_distance_km': Decimal('185.00'),
                    'weight': Decimal('6.00'),
                    'weight_unit': Booking.WeightUnit.TONS,
                    'quantity': Decimal('18.00'),
                    'transport_charges': Decimal('13500.00'),
                    'status': Booking.Status.CONFIRMED,
                    'created_by': users['qa_admin'],
                },
            )
            Booking.objects.get_or_create(
                organization=org,
                material_description='QA Cancelled Test Booking',
                defaults={
                    'branch': west_branch,
                    'customer': cust_qa,
                    'booking_date': today - timedelta(days=2),
                    'pickup_address': 'Nashik West Depot',
                    'delivery_address': 'Solapur Warehouse',
                    'weight': Decimal('3.00'),
                    'weight_unit': Booking.WeightUnit.TONS,
                    'quantity': Decimal('6.00'),
                    'transport_charges': Decimal('9000.00'),
                    'status': Booking.Status.CANCELLED,
                    'cancellation_reason': 'QA test cancellation workflow',
                    'created_by': users['qa_admin'],
                },
            )

            # Trips + GPS Breadcrumbs
            trip_done, _ = Trip.objects.get_or_create(
                organization=org,
                booking=bk_delivered,
                defaults={
                    'branch': hub_branch,
                    'vehicle': veh_avail,
                    'driver': drv_spare,
                    'starting_location': 'Chakan MIDC, Pune',
                    'destination': 'Bhiwandi Hub, Thane',
                    'start_time': timezone.now() - timedelta(days=4, hours=6),
                    'actual_arrival': timezone.now() - timedelta(days=4),
                    'starting_km': 42000,
                    'ending_km': 42500,
                    'status': Trip.Status.COMPLETED,
                    'customer_confirmed': True,
                    'confirmed_by_name': 'Steve QA',
                    'confirmed_at': timezone.now() - timedelta(days=4),
                    'notes': 'QA completed delivery trip',
                    'created_by': users['qa_transport_manager'],
                },
            )
            trip_live, _ = Trip.objects.get_or_create(
                organization=org,
                booking=bk_active,
                defaults={
                    'branch': hub_branch,
                    'vehicle': veh_trip,
                    'driver': drv_linked,
                    'starting_location': 'Ambad MIDC, Nashik',
                    'destination': 'Vashi Terminal, Navi Mumbai',
                    'start_time': timezone.now() - timedelta(hours=3),
                    'expected_arrival': timezone.now() + timedelta(hours=3),
                    'starting_km': 31000,
                    'status': Trip.Status.IN_TRANSIT,
                    'notes': 'QA active in-transit trip',
                    'created_by': users['qa_transport_manager'],
                },
            )
            if not trip_live.location_logs.exists():
                TripLocationLog.objects.create(
                    trip=trip_live,
                    vehicle=veh_trip,
                    latitude=Decimal('19.997453'),
                    longitude=Decimal('73.789802'),
                    speed_kmh=Decimal('52.50'),
                    odometer_km=31040,
                    source=TripLocationLog.Source.DRIVER_PORTAL,
                    location_note='QA Checkpost Departure - Nashik',
                    recorded_by=users['qa_driver'],
                )
                TripLocationLog.objects.create(
                    trip=trip_live,
                    vehicle=veh_trip,
                    latitude=Decimal('19.486210'),
                    longitude=Decimal('73.265410'),
                    speed_kmh=Decimal('58.00'),
                    odometer_km=31160,
                    source=TripLocationLog.Source.MANUAL,
                    location_note='QA Highway Checkpoint - Kasara Ghat',
                    recorded_by=users['qa_transport_manager'],
                )

            # Fuel entries (auto-synced to Expense via sync_fuel_expense)
            fuel1, _ = FuelEntry.objects.get_or_create(
                organization=org,
                vehicle=veh_avail,
                trip=trip_done,
                fuel_station='QA Highway Diesel Plaza',
                defaults={
                    'branch': hub_branch,
                    'driver': drv_spare,
                    'fuel_date': today - timedelta(days=4),
                    'fuel_type': FuelEntry.FuelType.DIESEL,
                    'quantity_litres': Decimal('120.00'),
                    'rate_per_litre': Decimal('94.50'),
                    'odometer_reading': 42150,
                    'created_by': users['qa_transport_manager'],
                },
            )
            sync_fuel_expense(fuel1, user=users['qa_transport_manager'])

            fuel2, _ = FuelEntry.objects.get_or_create(
                organization=org,
                vehicle=veh_trip,
                trip=trip_live,
                fuel_station='QA Expressway Fuel Stop',
                defaults={
                    'branch': hub_branch,
                    'driver': drv_linked,
                    'fuel_date': today,
                    'fuel_type': FuelEntry.FuelType.DIESEL,
                    'quantity_litres': Decimal('85.00'),
                    'rate_per_litre': Decimal('95.00'),
                    'odometer_reading': 31120,
                    'created_by': users['qa_driver'],
                },
            )
            sync_fuel_expense(fuel2, user=users['qa_driver'])

            # Manual Trip / Operational Expenses
            Expense.objects.get_or_create(
                organization=org,
                trip=trip_done,
                category=Expense.Category.TOLL,
                defaults={
                    'branch': hub_branch,
                    'vehicle': veh_avail,
                    'amount': Decimal('1450.00'),
                    'expense_date': today - timedelta(days=4),
                    'description': 'QA Expressway Toll Plaza (Completed Trip)',
                    'payment_method': Expense.PaymentMethod.FASTAG,
                    'reference_number': 'QA-EXP-TOLL-01',
                    'created_by': users['qa_accountant'],
                },
            )
            Expense.objects.get_or_create(
                organization=org,
                trip=trip_done,
                category=Expense.Category.LOADING,
                defaults={
                    'branch': hub_branch,
                    'vehicle': veh_avail,
                    'amount': Decimal('1200.00'),
                    'expense_date': today - timedelta(days=4),
                    'description': 'QA Forklift Loading Charges',
                    'payment_method': Expense.PaymentMethod.CASH,
                    'reference_number': 'QA-EXP-LOAD-01',
                    'created_by': users['qa_accountant'],
                },
            )
            Expense.objects.get_or_create(
                organization=org,
                trip=trip_live,
                category=Expense.Category.FASTAG,
                defaults={
                    'branch': hub_branch,
                    'vehicle': veh_trip,
                    'amount': Decimal('900.00'),
                    'expense_date': today,
                    'description': 'QA Active Trip FASTag Recharge',
                    'payment_method': Expense.PaymentMethod.UPI,
                    'reference_number': 'QA-EXP-FAST-02',
                    'created_by': users['qa_driver'],
                },
            )

            # Maintenance Records (Completed + In Progress) -> synced to Expense
            maint_done, _ = MaintenanceRecord.objects.get_or_create(
                organization=org,
                vehicle=veh_avail,
                garage_name='QA AutoCare Heavy Workshop',
                defaults={
                    'branch': hub_branch,
                    'maintenance_type': MaintenanceRecord.MaintenanceType.SERVICING,
                    'service_date': today - timedelta(days=10),
                    'odometer_reading': 41500,
                    'service_cost': Decimal('6500.00'),
                    'next_service_date': today + timedelta(days=150),
                    'next_service_km': 51500,
                    'status': MaintenanceRecord.Status.COMPLETED,
                    'description': 'QA scheduled 40k km servicing completed',
                    'created_by': users['qa_transport_manager'],
                },
            )
            sync_maintenance_expense(maint_done, user=users['qa_transport_manager'])

            maint_prog, _ = MaintenanceRecord.objects.get_or_create(
                organization=org,
                vehicle=veh_maint,
                garage_name='QA Brake & Tyre Center',
                defaults={
                    'branch': west_branch,
                    'maintenance_type': MaintenanceRecord.MaintenanceType.BRAKE_INSPECTION,
                    'service_date': today,
                    'odometer_reading': 18400,
                    'service_cost': Decimal('3200.00'),
                    'next_service_date': today + timedelta(days=90),
                    'next_service_km': 28400,
                    'status': MaintenanceRecord.Status.IN_PROGRESS,
                    'description': 'QA ongoing brake pad inspection',
                    'created_by': users['qa_transport_manager'],
                },
            )
            sync_maintenance_expense(maint_prog, user=users['qa_transport_manager'])

            # Finance: Paid Invoice, Partially Paid Invoice, Unpaid Invoice + Pending Verification Payment
            inv_paid, inv_paid_created = Invoice.objects.get_or_create(
                organization=org,
                booking=bk_delivered,
                defaults={
                    'branch': hub_branch,
                    'customer': cust_steve,
                    'trip': trip_done,
                    'invoice_date': today - timedelta(days=3),
                    'due_date': today + timedelta(days=12),
                    'is_gst': True,
                    'gst_rate': Decimal('5.00'),
                    'transport_charges': Decimal('22000.00'),
                    'loading_charges': Decimal('1000.00'),
                    'unloading_charges': Decimal('1000.00'),
                    'eway_bill_number': 'QA-EWB-1001',
                    'notes': 'QA settled GST invoice',
                    'created_by': users['qa_accountant'],
                },
            )
            if not Payment.objects.filter(organization=org, reference_number='QA-UTR-PAID-001').exists():
                record_customer_payment_atomic(
                    invoice=inv_paid,
                    customer=cust_steve,
                    organization=org,
                    branch=hub_branch,
                    amount=inv_paid.total_amount,
                    payment_date=today - timedelta(days=2),
                    payment_method=Payment.PaymentMethod.BANK_TRANSFER,
                    payment_category=Payment.Category.FULL,
                    reference_number='QA-UTR-PAID-001',
                    notes='QA full settlement for delivered booking',
                    user=users['qa_accountant'],
                )

            inv_partial, _ = Invoice.objects.get_or_create(
                organization=org,
                booking=bk_active,
                defaults={
                    'branch': hub_branch,
                    'customer': cust_qa,
                    'trip': trip_live,
                    'invoice_date': today - timedelta(days=1),
                    'due_date': today + timedelta(days=14),
                    'is_gst': True,
                    'gst_rate': Decimal('5.00'),
                    'transport_charges': Decimal('16500.00'),
                    'loading_charges': Decimal('750.00'),
                    'unloading_charges': Decimal('750.00'),
                    'eway_bill_number': 'QA-EWB-1002',
                    'notes': 'QA partial payment invoice',
                    'created_by': users['qa_accountant'],
                },
            )
            if not Payment.objects.filter(organization=org, reference_number='QA-UTR-PART-002').exists():
                record_customer_payment_atomic(
                    invoice=inv_partial,
                    customer=cust_qa,
                    organization=org,
                    branch=hub_branch,
                    amount=Decimal('7500.00'),
                    payment_date=today,
                    payment_method=Payment.PaymentMethod.UPI,
                    payment_category=Payment.Category.PARTIAL,
                    reference_number='QA-UTR-PART-002',
                    notes='QA advance/partial payment',
                    user=users['qa_accountant'],
                )

            inv_unpaid, _ = Invoice.objects.get_or_create(
                organization=org,
                booking=bk_confirmed,
                defaults={
                    'branch': west_branch,
                    'customer': cust_qa,
                    'invoice_date': today,
                    'due_date': today + timedelta(days=5),
                    'is_gst': False,
                    'transport_charges': Decimal('13500.00'),
                    'notes': 'QA unpaid invoice for payment testing',
                    'created_by': users['qa_accountant'],
                },
            )
            if not Payment.objects.filter(organization=org, reference_number='QA-UTR-PEND-003').exists():
                Payment.objects.create(
                    organization=org,
                    branch=west_branch,
                    party_type=Payment.PartyType.CUSTOMER,
                    payment_category=Payment.Category.INVOICE_PAYMENT,
                    customer=cust_qa,
                    booking=bk_confirmed,
                    invoice=inv_unpaid,
                    amount=Decimal('3500.00'),
                    payment_date=today,
                    payment_method=Payment.PaymentMethod.UPI,
                    reference_number='QA-UTR-PEND-003',
                    status=Payment.Status.PENDING,
                    notes='QA pending verification payment submitted by customer',
                    created_by=users['qa_customer'],
                )

            # Customer Feedback sample
            CustomerFeedback.objects.get_or_create(
                organization=org,
                customer=cust_steve,
                booking=bk_delivered,
                subject='QA Timely Delivery Feedback',
                defaults={
                    'feedback_type': CustomerFeedback.FeedbackType.FEEDBACK,
                    'message': 'QA shipment delivered cleanly within SLA window.',
                    'rating': 5,
                },
            )

            # Notifications across roles (read + unread states)
            notif_specs = [
                (users['steve'], Notification.Category.BOOKING, 'QA Booking Submitted', f'Booking {bk_pending.booking_id} is awaiting confirmation.', '/customer-portal/bookings/', False, f'qa:{org.pk}:steve:unread1'),
                (users['steve'], Notification.Category.PAYMENT, 'QA Invoice Settled', f'Invoice {inv_paid.invoice_number} is paid in full.', '/customer-portal/invoices/', True, f'qa:{org.pk}:steve:read1'),
                (users['qa_admin'], Notification.Category.SYSTEM, 'QA Organization Ready', 'Smart-TMS QA Testing Organization is active for verification.', '/dashboard/', False, f'qa:{org.pk}:admin:unread1'),
                (users['qa_transport_manager'], Notification.Category.MAINTENANCE, 'QA Vehicle Under Maintenance', f'{veh_maint.registration_number} is currently under brake inspection.', '/maintenance/', False, f'qa:{org.pk}:tm:unread1'),
                (users['qa_accountant'], Notification.Category.PAYMENT, 'QA Pending Payment Verification', 'Customer submitted reference QA-UTR-PEND-003 for verification.', '/finance/payments/', False, f'qa:{org.pk}:acc:unread1'),
                (users['qa_driver'], Notification.Category.TRIP, 'QA Active Trip Assigned', f'Trip {trip_live.trip_id} is In Transit to Vashi Terminal.', '/driver-portal/', False, f'qa:{org.pk}:drv:unread1'),
                (users['qa_customer'], Notification.Category.PAYMENT, 'QA Partial Invoice Open', f'Invoice {inv_partial.invoice_number} has pending balance.', '/customer-portal/invoices/', True, f'qa:{org.pk}:cust:read1'),
            ]
            for recipient, cat, title, msg, link, is_read, ukey in notif_specs:
                Notification.objects.get_or_create(
                    recipient=recipient,
                    unique_key=ukey,
                    defaults={
                        'organization': org,
                        'category': cat,
                        'title': title,
                        'message': msg,
                        'link': link,
                        'is_read': is_read,
                        'read_at': timezone.now() if is_read else None,
                    },
                )

            # Org-scoped Website Quote & Inquiry (does NOT mutate global WebsiteSettings or CMS)
            QuoteRequest.objects.get_or_create(
                organization=org,
                email='steve.qa@smart-tms.example',
                goods_description='QA Steel Framing Shipment',
                defaults={
                    'branch': hub_branch,
                    'user': users['steve'],
                    'customer': cust_steve,
                    'customer_name': 'Steve QA',
                    'phone': '9900022001',
                    'company_name': 'Steve QA Logistics',
                    'pickup_location': 'Pune MIDC',
                    'delivery_location': 'Mumbai Port',
                    'approximate_weight': Decimal('10.00'),
                    'weight_unit': 'Tons',
                    'expected_pickup_date': today + timedelta(days=3),
                    'additional_requirements': 'QA permanent quote request sample',
                    'privacy_consent': True,
                    'status': QuoteRequest.Status.APPROVED,
                    'proposed_price': Decimal('19500.00'),
                    'assigned_to': users['qa_admin'],
                },
            )
            ContactInquiry.objects.get_or_create(
                organization=org,
                email='qa.customer@smart-tms.example',
                subject='QA Testing Inquiry - Fleet Contract',
                defaults={
                    'branch': hub_branch,
                    'name': 'QA Customer',
                    'phone': '9900022006',
                    'message': 'QA inquiry record for Website Management Panel verification.',
                    'status': ContactInquiry.Status.NEW,
                    'is_read': False,
                },
            )

        self.stdout.write(self.style.SUCCESS('QA permanent dataset ensured cleanly.'))
        self._print_summary()
