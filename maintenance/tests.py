from datetime import date, timedelta
from decimal import Decimal
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from maintenance.models import MaintenanceRecord, MaintenanceRuleConfig
from maintenance.predictor import evaluate_vehicle_predictions, run_maintenance_prediction_alerts
from notifications.models import Notification
from organizations.models import Organization
from vehicles.models import Vehicle


class SmartMaintenancePredictionTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(
            name='Apex Fleet', code='APEX', phone='9876543211', address='Pune'
        )
        self.tm = User.objects.create_user(
            username='maint_tm', password='Password@123', role=User.Role.TRANSPORT_MANAGER, organization=self.org
        )
        self.vehicle = Vehicle.objects.create(
            organization=self.org,
            registration_number='MH12MN1001',
            name='BharatBenz 2823',
            current_odometer=62000,
            insurance_expiry=date.today() - timedelta(days=2),  # Overdue
            puc_expiry=date.today(),  # Due Today
            fitness_expiry=date.today() + timedelta(days=10),  # Due Soon
            permit_expiry=date.today() + timedelta(days=25),  # Upcoming
        )
        # Last engine oil change was at 50,000 km -> 12,000 km ago (>10,000 km interval -> Overdue)
        MaintenanceRecord.objects.create(
            organization=self.org,
            vehicle=self.vehicle,
            maintenance_type=MaintenanceRecord.MaintenanceType.ENGINE_OIL,
            service_date=date.today() - timedelta(days=90),
            odometer_reading=50000,
            garage_name='BB Service Center',
            service_cost=Decimal('4500.00'),
            status=MaintenanceRecord.Status.COMPLETED,
        )
        # Repeated issues: 3 records in last 90 days
        for i in range(2):
            MaintenanceRecord.objects.create(
                organization=self.org,
                vehicle=self.vehicle,
                maintenance_type=MaintenanceRecord.MaintenanceType.REPAIR,
                service_date=date.today() - timedelta(days=10 + i),
                odometer_reading=61500 + i * 100,
                garage_name='Quick Garage',
                service_cost=Decimal('2500.00'),
                status=MaintenanceRecord.Status.COMPLETED,
            )

    def test_rule_based_predictions_and_deduplicated_command(self):
        alerts = evaluate_vehicle_predictions(self.vehicle)
        by_code = {a['rule_code']: a for a in alerts}
        self.assertEqual(by_code[MaintenanceRuleConfig.RuleCode.ENGINE_OIL]['level'], 'overdue')
        self.assertEqual(by_code[MaintenanceRuleConfig.RuleCode.INSURANCE_RENEWAL]['level'], 'overdue')
        self.assertEqual(by_code[MaintenanceRuleConfig.RuleCode.PUC_RENEWAL]['level'], 'due_today')
        self.assertEqual(by_code[MaintenanceRuleConfig.RuleCode.FITNESS_RENEWAL]['level'], 'due_soon')
        self.assertEqual(by_code[MaintenanceRuleConfig.RuleCode.PERMIT_RENEWAL]['level'], 'upcoming')

        # Dashboard renders & repeated issue vehicle appears
        self.client.force_login(self.tm)
        resp = self.client.get(reverse('maintenance:predictions'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'MH12MN1001')

        # Management command generates alerts without duplicating on re-run
        call_command('run_maintenance_predictions')
        first_cnt = Notification.objects.count()
        self.assertGreater(first_cnt, 0)
        call_command('run_maintenance_predictions')
        self.assertEqual(Notification.objects.count(), first_cnt)
