from decimal import Decimal
from django.db import models, transaction
from django.db.models import Sum
from django.utils import timezone


def _generate_code(model, field_name, prefix):
    today_str = timezone.localdate().strftime('%Y%m%d')
    full_prefix = f"{prefix}-{today_str}-"
    last = model.objects.filter(**{f"{field_name}__startswith": full_prefix}).order_by(f"-{field_name}").first()
    if last:
        try:
            seq = int(getattr(last, field_name).split('-')[-1]) + 1
        except (ValueError, IndexError):
            seq = 1
    else:
        seq = 1
    return f"{full_prefix}{seq:04d}"


class Invoice(models.Model):
    """GST / Non-GST Invoice with LR number and E-Way bill reference."""

    class Status(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        UNPAID = 'unpaid', 'Unpaid'
        PARTIALLY_PAID = 'partially_paid', 'Partially Paid'
        PAID = 'paid', 'Paid'
        CANCELLED = 'cancelled', 'Cancelled'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='invoices',
    )
    branch = models.ForeignKey(
        'organizations.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='invoices',
    )
    invoice_number = models.CharField(max_length=30, unique=True, editable=False, db_index=True)
    lr_number = models.CharField(max_length=30, unique=True, editable=False, db_index=True)
    customer = models.ForeignKey(
        'customers.Customer',
        on_delete=models.PROTECT,
        related_name='invoices',
    )
    booking = models.ForeignKey(
        'bookings.Booking',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='invoices',
    )
    trip = models.ForeignKey(
        'trips.Trip',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='invoices',
    )
    invoice_date = models.DateField(default=timezone.localdate, db_index=True)
    due_date = models.DateField(null=True, blank=True, db_index=True)
    is_gst = models.BooleanField(default=True)
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('5.00'))
    is_interstate = models.BooleanField(default=False)

    transport_charges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    loading_charges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    unloading_charges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    additional_charges = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    discount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))

    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    cgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    sgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    igst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))

    advance_received = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    paid_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    pending_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))

    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.UNPAID,
        db_index=True,
    )
    eway_bill_number = models.CharField(max_length=50, blank=True)
    eway_bill_document = models.FileField(
        upload_to='finance/eway_bills/',
        blank=True,
        null=True,
    )
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_invoices',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-invoice_date', '-created_at']

    @property
    def loading_unloading_total(self):
        return ((self.loading_charges or Decimal('0.00')) + (self.unloading_charges or Decimal('0.00'))).quantize(Decimal('0.01'))

    def recalculate_amounts(self):
        gross = (
            (self.transport_charges or Decimal('0.00'))
            + (self.loading_charges or Decimal('0.00'))
            + (self.unloading_charges or Decimal('0.00'))
            + (self.additional_charges or Decimal('0.00'))
        )
        disc = min(self.discount or Decimal('0.00'), gross)
        self.subtotal = max(gross - disc, Decimal('0.00')).quantize(Decimal('0.01'))

        if self.is_gst and (self.gst_rate or Decimal('0.00')) > 0:
            tax = (self.subtotal * self.gst_rate / Decimal('100.00')).quantize(Decimal('0.01'))
            if self.is_interstate:
                self.igst_amount = tax
                self.cgst_amount = Decimal('0.00')
                self.sgst_amount = Decimal('0.00')
            else:
                half = (tax / Decimal('2.00')).quantize(Decimal('0.01'))
                self.cgst_amount = half
                self.sgst_amount = tax - half
                self.igst_amount = Decimal('0.00')
            self.tax_amount = tax
        else:
            self.cgst_amount = Decimal('0.00')
            self.sgst_amount = Decimal('0.00')
            self.igst_amount = Decimal('0.00')
            self.tax_amount = Decimal('0.00')

        self.total_amount = (self.subtotal + self.tax_amount).quantize(Decimal('0.01'))
        self.pending_amount = max(
            self.total_amount - (self.paid_amount or Decimal('0.00')),
            Decimal('0.00'),
        ).quantize(Decimal('0.01'))

        if self.status != self.Status.CANCELLED:
            if self.status == self.Status.DRAFT and (self.paid_amount or Decimal('0.00')) == Decimal('0.00'):
                pass
            elif self.pending_amount == Decimal('0.00'):
                self.status = self.Status.PAID
            elif (self.paid_amount or Decimal('0.00')) > Decimal('0.00'):
                self.status = self.Status.PARTIALLY_PAID
            else:
                self.status = self.Status.UNPAID

    def sync_payments(self):
        """Recompute paid_amount and advance_received from actual completed Payment rows."""
        if not self.pk:
            return
        completed = self.payments.filter(
            party_type=Payment.PartyType.CUSTOMER,
            status=Payment.Status.COMPLETED,
        )
        received = completed.exclude(
            payment_category=Payment.Category.REFUND,
        ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        refunds = completed.filter(
            payment_category=Payment.Category.REFUND,
        ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        advances = completed.filter(
            payment_category=Payment.Category.ADVANCE,
        ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

        self.advance_received = advances.quantize(Decimal('0.01'))
        self.paid_amount = max(received - refunds, Decimal('0.00')).quantize(Decimal('0.01'))
        self.recalculate_amounts()

    def save(self, *args, **kwargs):
        if not self.invoice_number:
            self.invoice_number = _generate_code(Invoice, 'invoice_number', 'INV')
        if not self.lr_number:
            self.lr_number = _generate_code(Invoice, 'lr_number', 'LR')
        self.recalculate_amounts()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.invoice_number} - {self.customer.name}"


class Payment(models.Model):
    """Unified financial transaction ledger for Customers, Drivers, and Vehicle Owners."""

    class PartyType(models.TextChoices):
        CUSTOMER = 'customer', 'Customer Payment'
        DRIVER = 'driver', 'Driver Payment'
        VEHICLE_OWNER = 'vehicle_owner', 'Vehicle Owner Payment'

    class Category(models.TextChoices):
        INVOICE_PAYMENT = 'invoice_payment', 'Invoice Payment'
        ADVANCE = 'advance', 'Advance Payment'
        PARTIAL = 'partial', 'Partial Payment'
        FULL = 'full', 'Full Payment'
        REFUND = 'refund', 'Refund'
        SALARY = 'salary', 'Driver Salary'
        TRIP_PAYMENT = 'trip_payment', 'Trip Payment / Allowance'
        VEHICLE_RENT = 'vehicle_rent', 'Vehicle Owner Hire / Rent'
        OTHER = 'other', 'Other'

    class PaymentMethod(models.TextChoices):
        CASH = 'cash', 'Cash'
        UPI = 'upi', 'UPI'
        BANK_TRANSFER = 'bank_transfer', 'Bank Transfer'
        CHEQUE = 'cheque', 'Cheque'
        ONLINE = 'online', 'Online Payment'
        RAZORPAY = 'razorpay', 'Razorpay'

    class Status(models.TextChoices):
        COMPLETED = 'completed', 'Completed'
        PENDING = 'pending', 'Pending'
        FAILED = 'failed', 'Failed'
        REFUNDED = 'refunded', 'Refunded'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='payments',
    )
    branch = models.ForeignKey(
        'organizations.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='payments',
    )
    receipt_number = models.CharField(max_length=30, unique=True, editable=False, db_index=True)
    party_type = models.CharField(
        max_length=20,
        choices=PartyType.choices,
        default=PartyType.CUSTOMER,
        db_index=True,
    )
    payment_category = models.CharField(
        max_length=25,
        choices=Category.choices,
        default=Category.INVOICE_PAYMENT,
        db_index=True,
    )
    customer = models.ForeignKey(
        'customers.Customer',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='payments',
    )
    booking = models.ForeignKey(
        'bookings.Booking',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='payments',
    )
    invoice = models.ForeignKey(
        Invoice,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='payments',
    )
    driver = models.ForeignKey(
        'drivers.Driver',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='payments',
    )
    driver_salary_record = models.ForeignKey(
        'drivers.DriverSalaryRecord',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='payments',
    )
    vehicle = models.ForeignKey(
        'vehicles.Vehicle',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='owner_payments',
    )
    trip = models.ForeignKey(
        'trips.Trip',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='payments',
    )
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    payment_date = models.DateField(default=timezone.localdate, db_index=True)
    payment_method = models.CharField(
        max_length=20,
        choices=PaymentMethod.choices,
        default=PaymentMethod.CASH,
        db_index=True,
    )
    reference_number = models.CharField(max_length=100, blank=True, db_index=True)
    gateway_order_id = models.CharField(max_length=100, blank=True, db_index=True)
    gateway_payment_id = models.CharField(max_length=100, blank=True, db_index=True)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.COMPLETED,
        db_index=True,
    )
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_payments',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-payment_date', '-created_at']

    def save(self, *args, **kwargs):
        if not self.receipt_number:
            self.receipt_number = _generate_code(Payment, 'receipt_number', 'RCP')
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.receipt_number} - {self.get_party_type_display()} (Rs.{self.amount})"


def record_customer_payment_atomic(*, invoice=None, booking=None, customer, organization, branch=None,
                                   amount, payment_date, payment_method, payment_category,
                                   reference_number='', notes='', user=None, status=Payment.Status.COMPLETED,
                                   gateway_order_id='', gateway_payment_id='',
                                   booking_initial_advance_included=False):
    """
    Create a customer payment safely inside a DB transaction with row locking,
    preventing overpayment/duplicates and keeping invoice & booking balances accurate.
    """
    from bookings.models import Booking

    with transaction.atomic():
        if invoice is not None:
            invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
            if invoice.status == Invoice.Status.CANCELLED:
                raise ValueError('Cannot record payment for a cancelled invoice.')
            if payment_category == Payment.Category.REFUND:
                if amount > invoice.paid_amount:
                    raise ValueError(
                        f'Refund amount ({amount}) exceeds total paid on invoice ({invoice.paid_amount}).'
                    )
            elif amount > invoice.pending_amount:
                raise ValueError(
                    f'Payment amount ({amount}) exceeds pending invoice balance ({invoice.pending_amount}).'
                )

        target_booking_id = booking.pk if booking is not None else (invoice.booking_id if invoice else None)
        locked_booking = None
        if target_booking_id:
            locked_booking = Booking.objects.select_for_update().get(pk=target_booking_id)
            if invoice is None:
                if locked_booking.status == Booking.Status.CANCELLED:
                    raise ValueError('Cannot record payment for a cancelled booking.')
                if payment_category == Payment.Category.REFUND:
                    if amount > locked_booking.advance_amount:
                        raise ValueError(
                            f'Refund amount ({amount}) exceeds recorded booking advance ({locked_booking.advance_amount}).'
                        )
                elif (
                    not booking_initial_advance_included
                    and amount > locked_booking.remaining_balance
                ):
                    raise ValueError(
                        f'Payment amount ({amount}) exceeds remaining booking balance ({locked_booking.remaining_balance}).'
                    )

        if reference_number:
            duplicate = Payment.objects.filter(
                organization=organization,
                reference_number=reference_number,
                status=Payment.Status.COMPLETED,
            ).exists()
            if duplicate:
                raise ValueError(f'A completed payment with reference "{reference_number}" already exists.')

        if gateway_payment_id:
            dup_gw = Payment.objects.filter(
                gateway_payment_id=gateway_payment_id,
                status=Payment.Status.COMPLETED,
            ).exists()
            if dup_gw:
                raise ValueError(f'Gateway payment "{gateway_payment_id}" has already been recorded.')

        payment = Payment.objects.create(
            organization=organization,
            branch=branch,
            party_type=Payment.PartyType.CUSTOMER,
            payment_category=payment_category,
            customer=customer,
            booking=locked_booking,
            invoice=invoice,
            amount=amount,
            payment_date=payment_date,
            payment_method=payment_method,
            reference_number=reference_number,
            gateway_order_id=gateway_order_id,
            gateway_payment_id=gateway_payment_id,
            status=status,
            notes=notes,
            created_by=user,
        )
        if invoice is not None:
            invoice.sync_payments()
            invoice.save()
        if locked_booking is not None:
            if booking_initial_advance_included:
                pass
            elif locked_booking.payments.filter(
                party_type=Payment.PartyType.CUSTOMER,
                status=Payment.Status.COMPLETED,
            ).exists():
                locked_booking.sync_payments()
                locked_booking.save()
        return payment


class RazorpayTransaction(models.Model):
    """Server-tracked Razorpay gateway order and payment lifecycle record."""

    class GatewayStatus(models.TextChoices):
        CREATED = 'created', 'Created'
        PENDING = 'pending', 'Pending'
        AUTHORIZED = 'authorized', 'Authorized'
        CAPTURED = 'captured', 'Captured'
        FAILED = 'failed', 'Failed'
        REFUNDED = 'refunded', 'Refunded'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='razorpay_transactions',
    )
    branch = models.ForeignKey(
        'organizations.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='razorpay_transactions',
    )
    customer = models.ForeignKey(
        'customers.Customer',
        on_delete=models.PROTECT,
        related_name='razorpay_transactions',
    )
    booking = models.ForeignKey(
        'bookings.Booking',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='razorpay_transactions',
    )
    invoice = models.ForeignKey(
        Invoice,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='razorpay_transactions',
    )
    payment = models.OneToOneField(
        Payment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='razorpay_transaction',
    )
    razorpay_order_id = models.CharField(max_length=100, unique=True, db_index=True)
    razorpay_payment_id = models.CharField(max_length=100, blank=True, db_index=True)
    razorpay_signature = models.CharField(max_length=255, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    amount_paise = models.PositiveBigIntegerField()
    currency = models.CharField(max_length=10, default='INR')
    payment_category = models.CharField(
        max_length=25,
        choices=Payment.Category.choices,
        default=Payment.Category.INVOICE_PAYMENT,
    )
    gateway_status = models.CharField(
        max_length=20,
        choices=GatewayStatus.choices,
        default=GatewayStatus.CREATED,
        db_index=True,
    )
    gateway_method = models.CharField(max_length=40, blank=True)
    receipt_ref = models.CharField(max_length=60, blank=True)
    failure_code = models.CharField(max_length=100, blank=True)
    failure_reason = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    initiated_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='initiated_razorpay_transactions',
    )
    verified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    @property
    def target_reference(self):
        if self.invoice:
            return self.invoice.invoice_number
        if self.booking:
            return self.booking.booking_id
        return self.receipt_ref or self.razorpay_order_id

    @property
    def status_badge_class(self):
        return {
            self.GatewayStatus.CAPTURED: 'bg-success-subtle text-success',
            self.GatewayStatus.AUTHORIZED: 'bg-info-subtle text-info-emphasis',
            self.GatewayStatus.PENDING: 'bg-warning-subtle text-warning-emphasis',
            self.GatewayStatus.CREATED: 'bg-secondary-subtle text-secondary',
            self.GatewayStatus.FAILED: 'bg-danger-subtle text-danger',
            self.GatewayStatus.REFUNDED: 'bg-warning-subtle text-warning-emphasis',
        }.get(self.gateway_status, 'bg-secondary-subtle text-secondary')

    def __str__(self):
        return f"{self.razorpay_order_id} - Rs.{self.amount} ({self.get_gateway_status_display()})"


class RazorpayWebhookLog(models.Model):
    """Idempotent audit log of incoming Razorpay webhook notifications (never stores sensitive card/UPI secrets)."""

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='razorpay_webhook_logs',
    )
    event_id = models.CharField(max_length=120, blank=True, db_index=True)
    event_type = models.CharField(max_length=80, blank=True, db_index=True)
    razorpay_order_id = models.CharField(max_length=100, blank=True, db_index=True)
    razorpay_payment_id = models.CharField(max_length=100, blank=True, db_index=True)
    signature_verified = models.BooleanField(default=False, db_index=True)
    processing_status = models.CharField(max_length=40, default='received', db_index=True)
    payload_summary = models.JSONField(default=dict, blank=True)
    error_message = models.TextField(blank=True)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-received_at']

    def __str__(self):
        return f"{self.event_type or 'webhook'} ({self.processing_status})"


class PaymentReminderConfig(models.Model):
    """Configurable payment reminder frequency settings per organization."""

    organization = models.OneToOneField(
        'organizations.Organization',
        on_delete=models.CASCADE,
        related_name='payment_reminder_config',
    )
    upcoming_days_before = models.PositiveSmallIntegerField(default=3)
    overdue_repeat_days = models.PositiveSmallIntegerField(default=7)
    enable_in_app = models.BooleanField(default=True)
    enable_email = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Reminder Config - {self.organization.code}"
