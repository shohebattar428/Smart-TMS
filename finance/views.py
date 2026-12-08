from datetime import timedelta
from decimal import Decimal
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q, Sum
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone

from accounts.models import ActivityLog, User
from accounts.permissions import (
    FINANCE_ROLES,
    STAFF_ROLES,
    get_org_object_or_404,
    get_target_organization_for_create,
    role_required,
    scope_queryset_to_org,
)
from accounts.utils import (
    ALLOWED_DOCUMENT_EXTENSIONS,
    log_activity,
    parse_decimal,
    validate_uploaded_file,
)
from bookings.models import Booking
from customers.models import Customer
from customers.views import build_customer_ledger
from drivers.models import Driver, DriverSalaryRecord
from expenses.models import Expense
from finance.models import Invoice, Payment, record_customer_payment_atomic
from finance.pdf_utils import build_invoice_pdf, build_payment_receipt_pdf
from notifications.models import Notification
from notifications.services import notify_user
from organizations.models import Organization
from trips.models import Trip
from vehicles.models import Vehicle


@role_required(*FINANCE_ROLES, User.Role.TRANSPORT_MANAGER)
def invoice_list(request):
    qs = scope_queryset_to_org(
        Invoice.objects.select_related('customer', 'booking', 'organization'),
        request,
    )
    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip()
    gst_filter = request.GET.get('is_gst', '').strip()

    if q:
        qs = qs.filter(
            Q(invoice_number__icontains=q)
            | Q(lr_number__icontains=q)
            | Q(customer__name__icontains=q)
            | Q(booking__booking_id__icontains=q)
            | Q(eway_bill_number__icontains=q)
        )
    if status:
        qs = qs.filter(status=status)
    if gst_filter == '1':
        qs = qs.filter(is_gst=True)
    elif gst_filter == '0':
        qs = qs.filter(is_gst=False)

    summary = qs.exclude(status=Invoice.Status.CANCELLED).aggregate(
        total_billed=Sum('total_amount'),
        total_paid=Sum('paid_amount'),
        total_pending=Sum('pending_amount'),
    )
    paginator = Paginator(qs, 15)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'finance/invoice_list.html', {
        'page_obj': page_obj,
        'status_choices': Invoice.Status.choices,
        'summary': summary,
        'q': q,
        'status': status,
        'gst_filter': gst_filter,
    })


@role_required(*FINANCE_ROLES)
def invoice_create(request):
    customers = scope_queryset_to_org(Customer.objects.filter(is_active=True), request)
    bookings = scope_queryset_to_org(
        Booking.objects.exclude(status=Booking.Status.CANCELLED).select_related('customer').order_by('-booking_date'),
        request,
    )
    selected_booking = None
    booking_pk = request.GET.get('booking') or request.POST.get('booking')
    if booking_pk:
        selected_booking = bookings.filter(pk=booking_pk).first()

    if request.method == 'POST':
        booking = bookings.filter(pk=request.POST.get('booking')).first() if request.POST.get('booking') else None
        customer = customers.filter(pk=request.POST.get('customer')).first() or (booking.customer if booking else None)
        org = customer.organization if customer else get_target_organization_for_create(request)

        invoice_date = request.POST.get('invoice_date', '').strip() or timezone.localdate().isoformat()
        due_date = request.POST.get('due_date', '').strip() or None
        is_gst = request.POST.get('is_gst') == 'on'
        gst_rate = parse_decimal(request.POST.get('gst_rate'), str(org.default_gst_rate if org else '5.00'))
        is_interstate = request.POST.get('is_interstate') == 'on'
        transport_charges = parse_decimal(request.POST.get('transport_charges'), '0.00')
        loading_charges = parse_decimal(request.POST.get('loading_charges'), '0.00')
        unloading_charges = parse_decimal(request.POST.get('unloading_charges'), '0.00')
        additional_charges = parse_decimal(request.POST.get('additional_charges'), '0.00')
        discount = parse_decimal(request.POST.get('discount'), '0.00')
        eway_bill_number = request.POST.get('eway_bill_number', '').strip()
        eway_bill_doc = request.FILES.get('eway_bill_document')
        notes = request.POST.get('notes', '').strip()

        ok_file, err_file = validate_uploaded_file(eway_bill_doc, ALLOWED_DOCUMENT_EXTENSIONS)
        if not customer or not org:
            messages.error(request, 'Please select a valid customer.')
        elif any(v is None or v < 0 for v in (gst_rate, transport_charges, loading_charges, unloading_charges, additional_charges, discount)):
            messages.error(request, 'All numeric invoice fields must be non-negative.')
        elif not ok_file:
            messages.error(request, err_file)
        else:
            with transaction.atomic():
                trip = booking.trips.exclude(status='cancelled').first() if booking else None
                inv = Invoice.objects.create(
                    organization=org,
                    branch=booking.branch if booking else customer.branch,
                    customer=customer,
                    booking=booking,
                    trip=trip,
                    invoice_date=invoice_date,
                    due_date=due_date,
                    is_gst=is_gst,
                    gst_rate=gst_rate if is_gst else Decimal('0.00'),
                    is_interstate=is_interstate,
                    transport_charges=transport_charges,
                    loading_charges=loading_charges,
                    unloading_charges=unloading_charges,
                    additional_charges=additional_charges,
                    discount=discount,
                    eway_bill_number=eway_bill_number,
                    eway_bill_document=eway_bill_doc,
                    notes=notes,
                    created_by=request.user,
                )
                # Link any unlinked completed advance payments from this booking (prevents double-counting!)
                if booking:
                    unlinked_advances = Payment.objects.select_for_update().filter(
                        booking=booking,
                        invoice__isnull=True,
                        party_type=Payment.PartyType.CUSTOMER,
                        status=Payment.Status.COMPLETED,
                    )
                    if unlinked_advances.exists():
                        unlinked_advances.update(invoice=inv)
                        inv.sync_payments()
                        inv.save()

                log_activity(request, ActivityLog.Action.CREATE, 'finance', f'Generated invoice {inv.invoice_number}', obj=inv)
                if customer.user:
                    notify_user(
                        customer.user,
                        f'New Invoice: {inv.invoice_number}',
                        f'Invoice {inv.invoice_number} for Rs.{inv.total_amount} generated. Pending: Rs.{inv.pending_amount}.',
                        category=Notification.Category.PAYMENT,
                        link=f'/customer-portal/invoices/{inv.pk}/',
                        organization=org,
                    )
            messages.success(request, f'Invoice "{inv.invoice_number}" (LR: {inv.lr_number}) generated.')
            return redirect('finance:invoice_detail', pk=inv.pk)

    default_due = (timezone.localdate() + timedelta(days=15)).isoformat()
    return render(request, 'finance/invoice_form.html', {
        'mode': 'create',
        'customers': customers,
        'bookings': bookings[:100],
        'selected_booking': selected_booking,
        'today': timezone.localdate().isoformat(),
        'default_due': default_due,
    })


@role_required(*FINANCE_ROLES, User.Role.TRANSPORT_MANAGER)
def invoice_detail(request, pk):
    invoice = get_org_object_or_404(
        Invoice.objects.select_related('customer', 'booking', 'trip', 'organization', 'branch'),
        request,
        pk=pk,
    )
    payments = invoice.payments.order_by('-payment_date', '-created_at')
    return render(request, 'finance/invoice_detail.html', {
        'invoice': invoice,
        'payments': payments,
        'payment_methods': Payment.PaymentMethod.choices,
    })


@role_required(*FINANCE_ROLES)
def invoice_edit(request, pk):
    invoice = get_org_object_or_404(Invoice, request, pk=pk)
    if invoice.status == Invoice.Status.CANCELLED:
        messages.error(request, 'Cancelled invoices cannot be edited.')
        return redirect('finance:invoice_detail', pk=invoice.pk)

    if request.method == 'POST':
        is_gst = request.POST.get('is_gst') == 'on'
        gst_rate = parse_decimal(request.POST.get('gst_rate'), '0.00')
        transport_charges = parse_decimal(request.POST.get('transport_charges'), '0.00')
        loading_charges = parse_decimal(request.POST.get('loading_charges'), '0.00')
        unloading_charges = parse_decimal(request.POST.get('unloading_charges'), '0.00')
        additional_charges = parse_decimal(request.POST.get('additional_charges'), '0.00')
        discount = parse_decimal(request.POST.get('discount'), '0.00')
        eway_doc = request.FILES.get('eway_bill_document')
        ok_file, err_file = validate_uploaded_file(eway_doc, ALLOWED_DOCUMENT_EXTENSIONS)

        if any(v is None or v < 0 for v in (gst_rate, transport_charges, loading_charges, unloading_charges, additional_charges, discount)):
            messages.error(request, 'Numeric invoice values must be valid non-negative numbers.')
        elif not ok_file:
            messages.error(request, err_file)
        else:
            with transaction.atomic():
                invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
                invoice.invoice_date = request.POST.get('invoice_date') or invoice.invoice_date
                invoice.due_date = request.POST.get('due_date', '').strip() or None
                invoice.is_gst = is_gst
                invoice.gst_rate = gst_rate if is_gst else Decimal('0.00')
                invoice.is_interstate = request.POST.get('is_interstate') == 'on'
                invoice.transport_charges = transport_charges
                invoice.loading_charges = loading_charges
                invoice.unloading_charges = unloading_charges
                invoice.additional_charges = additional_charges
                invoice.discount = discount
                invoice.eway_bill_number = request.POST.get('eway_bill_number', '').strip()
                invoice.notes = request.POST.get('notes', '').strip()
                if eway_doc:
                    invoice.eway_bill_document = eway_doc
                invoice.sync_payments()
                invoice.save()
                log_activity(request, ActivityLog.Action.UPDATE, 'finance', f'Updated invoice {invoice.invoice_number}', obj=invoice)
            messages.success(request, f'Invoice "{invoice.invoice_number}" updated.')
            return redirect('finance:invoice_detail', pk=invoice.pk)

    return render(request, 'finance/invoice_form.html', {
        'mode': 'edit',
        'invoice': invoice,
    })


@role_required(*FINANCE_ROLES)
def invoice_cancel(request, pk):
    if request.method != 'POST':
        return redirect('finance:invoice_detail', pk=pk)
    invoice = get_org_object_or_404(Invoice, request, pk=pk)
    if invoice.paid_amount > 0:
        messages.error(request, 'Cannot cancel an invoice that already has completed payments. Record a refund first.')
        return redirect('finance:invoice_detail', pk=invoice.pk)
    invoice.status = Invoice.Status.CANCELLED
    invoice.save()
    log_activity(request, ActivityLog.Action.STATUS_CHANGE, 'finance', f'Cancelled invoice {invoice.invoice_number}', obj=invoice)
    messages.warning(request, f'Invoice "{invoice.invoice_number}" cancelled.')
    return redirect('finance:invoice_detail', pk=invoice.pk)


@role_required(*FINANCE_ROLES, User.Role.TRANSPORT_MANAGER)
def invoice_print(request, pk):
    invoice = get_org_object_or_404(
        Invoice.objects.select_related('customer', 'booking', 'trip', 'organization', 'branch'),
        request,
        pk=pk,
    )
    return render(request, 'finance/invoice_print.html', {'invoice': invoice})


@role_required(*FINANCE_ROLES, User.Role.TRANSPORT_MANAGER)
def invoice_pdf(request, pk):
    invoice = get_org_object_or_404(
        Invoice.objects.select_related('customer', 'booking', 'organization'),
        request,
        pk=pk,
    )
    pdf_bytes = build_invoice_pdf(invoice)
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{invoice.invoice_number}.pdf"'
    return response


@role_required(*STAFF_ROLES)
def lr_print(request, pk):
    invoice = get_org_object_or_404(
        Invoice.objects.select_related('customer', 'booking', 'booking__assigned_vehicle', 'booking__assigned_driver', 'trip', 'organization'),
        request,
        pk=pk,
    )
    return render(request, 'finance/lr_print.html', {'invoice': invoice})


@role_required(*FINANCE_ROLES, User.Role.TRANSPORT_MANAGER)
def payment_list(request):
    qs = scope_queryset_to_org(
        Payment.objects.select_related('customer', 'driver', 'vehicle', 'invoice', 'booking', 'organization'),
        request,
    )
    q = request.GET.get('q', '').strip()
    party_type = request.GET.get('party_type', '').strip()
    method = request.GET.get('payment_method', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()

    if q:
        qs = qs.filter(
            Q(receipt_number__icontains=q)
            | Q(reference_number__icontains=q)
            | Q(customer__name__icontains=q)
            | Q(driver__full_name__icontains=q)
            | Q(vehicle__registration_number__icontains=q)
            | Q(invoice__invoice_number__icontains=q)
        )
    if party_type:
        qs = qs.filter(party_type=party_type)
    if method:
        qs = qs.filter(payment_method=method)
    if date_from:
        qs = qs.filter(payment_date__gte=date_from)
    if date_to:
        qs = qs.filter(payment_date__lte=date_to)

    cust_received = qs.filter(party_type=Payment.PartyType.CUSTOMER, status=Payment.Status.COMPLETED).exclude(
        payment_category=Payment.Category.REFUND
    ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    driver_paid = qs.filter(party_type=Payment.PartyType.DRIVER, status=Payment.Status.COMPLETED).aggregate(
        total=Sum('amount')
    )['total'] or Decimal('0.00')
    owner_paid = qs.filter(party_type=Payment.PartyType.VEHICLE_OWNER, status=Payment.Status.COMPLETED).aggregate(
        total=Sum('amount')
    )['total'] or Decimal('0.00')

    paginator = Paginator(qs, 20)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'finance/payment_list.html', {
        'page_obj': page_obj,
        'party_choices': Payment.PartyType.choices,
        'method_choices': Payment.PaymentMethod.choices,
        'cust_received': cust_received,
        'driver_paid': driver_paid,
        'owner_paid': owner_paid,
        'q': q,
        'party_type': party_type,
        'method': method,
        'date_from': date_from,
        'date_to': date_to,
    })


@role_required(*FINANCE_ROLES)
def payment_create(request):
    invoices = scope_queryset_to_org(
        Invoice.objects.exclude(status__in=[Invoice.Status.CANCELLED, Invoice.Status.PAID]).select_related('customer'),
        request,
    )
    customers = scope_queryset_to_org(Customer.objects.filter(is_active=True), request)
    drivers = scope_queryset_to_org(Driver.objects.all(), request)
    vehicles = scope_queryset_to_org(Vehicle.objects.filter(ownership_type=Vehicle.OwnershipType.RENTED), request)
    salary_records = scope_queryset_to_org(
        DriverSalaryRecord.objects.exclude(status=DriverSalaryRecord.Status.PAID).select_related('driver'),
        request,
    )

    selected_invoice = None
    if request.GET.get('invoice'):
        selected_invoice = invoices.filter(pk=request.GET.get('invoice')).first()

    if request.method == 'POST':
        party_type = request.POST.get('party_type', Payment.PartyType.CUSTOMER)
        payment_category = request.POST.get('payment_category', Payment.Category.INVOICE_PAYMENT)
        amount = parse_decimal(request.POST.get('amount'))
        payment_date = request.POST.get('payment_date', '').strip() or timezone.localdate().isoformat()
        payment_method = request.POST.get('payment_method', Payment.PaymentMethod.CASH)
        reference_number = request.POST.get('reference_number', '').strip()
        notes = request.POST.get('notes', '').strip()

        if amount is None or amount <= 0:
            messages.error(request, 'Payment amount must be greater than zero.')
        elif party_type == Payment.PartyType.CUSTOMER:
            inv_id = request.POST.get('invoice', '').strip()
            cust_id = request.POST.get('customer', '').strip()
            invoice = Invoice.objects.filter(pk=inv_id).first() if inv_id else None
            customer = customers.filter(pk=cust_id).first() or (invoice.customer if invoice else None)
            if not customer:
                messages.error(request, 'Please select a valid customer or invoice.')
            else:
                try:
                    payment = record_customer_payment_atomic(
                        invoice=invoice,
                        customer=customer,
                        organization=customer.organization,
                        branch=invoice.branch if invoice else customer.branch,
                        amount=amount,
                        payment_date=payment_date,
                        payment_method=payment_method,
                        payment_category=payment_category,
                        reference_number=reference_number,
                        notes=notes,
                        user=request.user,
                    )
                    log_activity(request, ActivityLog.Action.PAYMENT, 'finance', f'Recorded customer payment {payment.receipt_number} Rs.{amount}', obj=payment)
                    if customer.user:
                        notify_user(
                            customer.user,
                            f'Payment Received: {payment.receipt_number}',
                            f'Thank you! Payment of Rs.{payment.amount} ({payment.get_payment_method_display()}) recorded.',
                            category=Notification.Category.PAYMENT,
                            link=f'/customer-portal/payments/',
                            organization=customer.organization,
                        )
                    messages.success(request, f'Customer payment "{payment.receipt_number}" recorded.')
                    return redirect('finance:payment_receipt', pk=payment.pk)
                except ValueError as exc:
                    messages.error(request, str(exc))

        elif party_type == Payment.PartyType.DRIVER:
            drv_id = request.POST.get('driver', '').strip()
            sal_id = request.POST.get('driver_salary_record', '').strip()
            driver = drivers.filter(pk=drv_id).first()
            sal_rec = salary_records.filter(pk=sal_id).first() if sal_id else None
            if not driver:
                messages.error(request, 'Please select a valid driver.')
            else:
                with transaction.atomic():
                    driver = Driver.objects.select_for_update().get(pk=driver.pk)
                    payment = Payment.objects.create(
                        organization=driver.organization,
                        branch=driver.branch,
                        party_type=Payment.PartyType.DRIVER,
                        payment_category=payment_category,
                        driver=driver,
                        driver_salary_record=sal_rec,
                        amount=amount,
                        payment_date=payment_date,
                        payment_method=payment_method,
                        reference_number=reference_number,
                        notes=notes,
                        created_by=request.user,
                    )
                    if payment_category == Payment.Category.ADVANCE:
                        driver.advance_balance = (driver.advance_balance + amount).quantize(Decimal('0.01'))
                        driver.save(update_fields=['advance_balance', 'updated_at'])
                    if sal_rec:
                        sal_rec = DriverSalaryRecord.objects.select_for_update().get(pk=sal_rec.pk)
                        sal_rec.paid_amount = (sal_rec.paid_amount + amount).quantize(Decimal('0.01'))
                        sal_rec.recalculate_net()
                        sal_rec.save()
                    if payment_category in (Payment.Category.SALARY, Payment.Category.TRIP_PAYMENT):
                        Expense.objects.create(
                            organization=driver.organization,
                            branch=driver.branch,
                            category=Expense.Category.DRIVER_PAYMENT,
                            amount=amount,
                            expense_date=payment_date,
                            description=f'Driver {payment.get_payment_category_display()} to {driver.full_name} ({payment.receipt_number})',
                            payment_method=payment_method if payment_method in dict(Expense.PaymentMethod.choices) else Expense.PaymentMethod.CASH,
                            reference_number=payment.receipt_number,
                            created_by=request.user,
                        )
                    log_activity(request, ActivityLog.Action.PAYMENT, 'finance', f'Recorded driver payment {payment.receipt_number} Rs.{amount}', obj=payment)
                    if driver.user:
                        notify_user(
                            driver.user,
                            f'Payment Recorded: {payment.receipt_number}',
                            f'Payment of Rs.{payment.amount} ({payment.get_payment_category_display()}) has been processed.',
                            category=Notification.Category.PAYMENT,
                            link='/driver-portal/payments/',
                            organization=driver.organization,
                        )
                messages.success(request, f'Driver payment "{payment.receipt_number}" recorded.')
                return redirect('finance:payment_receipt', pk=payment.pk)

        elif party_type == Payment.PartyType.VEHICLE_OWNER:
            veh_id = request.POST.get('vehicle', '').strip()
            vehicle = scope_queryset_to_org(Vehicle.objects.all(), request).filter(pk=veh_id).first()
            if not vehicle:
                messages.error(request, 'Please select a valid vehicle.')
            else:
                with transaction.atomic():
                    payment = Payment.objects.create(
                        organization=vehicle.organization,
                        branch=vehicle.branch,
                        party_type=Payment.PartyType.VEHICLE_OWNER,
                        payment_category=Payment.Category.VEHICLE_RENT,
                        vehicle=vehicle,
                        amount=amount,
                        payment_date=payment_date,
                        payment_method=payment_method,
                        reference_number=reference_number,
                        notes=notes,
                        created_by=request.user,
                    )
                    Expense.objects.create(
                        organization=vehicle.organization,
                        branch=vehicle.branch,
                        category=Expense.Category.OTHER,
                        vehicle=vehicle,
                        amount=amount,
                        expense_date=payment_date,
                        description=f'Vehicle owner hire/rent payment for {vehicle.registration_number} ({payment.receipt_number})',
                        payment_method=payment_method if payment_method in dict(Expense.PaymentMethod.choices) else Expense.PaymentMethod.CASH,
                        reference_number=payment.receipt_number,
                        created_by=request.user,
                    )
                    log_activity(request, ActivityLog.Action.PAYMENT, 'finance', f'Recorded vehicle owner payment {payment.receipt_number} Rs.{amount}', obj=payment)
                messages.success(request, f'Vehicle owner payment "{payment.receipt_number}" recorded.')
                return redirect('finance:payment_receipt', pk=payment.pk)

    return render(request, 'finance/payment_form.html', {
        'invoices': invoices,
        'customers': customers,
        'drivers': drivers,
        'vehicles': vehicles,
        'salary_records': salary_records,
        'selected_invoice': selected_invoice,
        'party_choices': Payment.PartyType.choices,
        'category_choices': Payment.Category.choices,
        'method_choices': Payment.PaymentMethod.choices,
        'today': timezone.localdate().isoformat(),
    })


@role_required(*FINANCE_ROLES, User.Role.TRANSPORT_MANAGER)
def payment_receipt(request, pk):
    payment = get_org_object_or_404(
        Payment.objects.select_related('customer', 'driver', 'vehicle', 'invoice', 'booking', 'organization'),
        request,
        pk=pk,
    )
    if request.GET.get('format') == 'pdf':
        pdf_bytes = build_payment_receipt_pdf(payment)
        resp = HttpResponse(pdf_bytes, content_type='application/pdf')
        resp['Content-Disposition'] = f'attachment; filename="{payment.receipt_number}.pdf"'
        return resp
    return render(request, 'finance/payment_receipt.html', {'payment': payment})


@role_required(*FINANCE_ROLES)
def payment_verify(request, pk):
    """Approve or reject a pending customer portal payment atomically."""
    if request.method != 'POST':
        return redirect('finance:payment_list')
    payment = get_org_object_or_404(Payment, request, pk=pk)
    decision = request.POST.get('decision', '').strip()
    if payment.status != Payment.Status.PENDING:
        messages.info(request, 'Only pending payments can be verified.')
        return redirect('finance:payment_list')

    with transaction.atomic():
        payment = Payment.objects.select_for_update().get(pk=payment.pk)
        if decision == 'approve':
            if payment.invoice_id:
                inv = Invoice.objects.select_for_update().get(pk=payment.invoice_id)
                if payment.amount > inv.pending_amount:
                    messages.error(request, f'Cannot approve: amount exceeds pending balance ({inv.pending_amount}).')
                    return redirect('finance:invoice_detail', pk=inv.pk)
            payment.status = Payment.Status.COMPLETED
            payment.save(update_fields=['status', 'updated_at'])
            if payment.invoice_id:
                inv.sync_payments()
                inv.save()
            log_activity(request, ActivityLog.Action.PAYMENT, 'finance', f'Verified payment {payment.receipt_number}', obj=payment)
            messages.success(request, f'Payment {payment.receipt_number} approved and applied.')
        elif decision == 'reject':
            payment.status = Payment.Status.FAILED
            payment.save(update_fields=['status', 'updated_at'])
            log_activity(request, ActivityLog.Action.PAYMENT, 'finance', f'Rejected payment {payment.receipt_number}', obj=payment)
            messages.warning(request, f'Payment {payment.receipt_number} marked as failed.')
    if payment.invoice_id:
        return redirect('finance:invoice_detail', pk=payment.invoice_id)
    return redirect('finance:payment_list')


@role_required(*STAFF_ROLES)
def customer_ledger(request):
    customers = scope_queryset_to_org(Customer.objects.all(), request)
    customer_id = request.GET.get('customer', '').strip()
    selected_customer = customers.filter(pk=customer_id).first() if customer_id else customers.first()

    entries = []
    closing_balance = Decimal('0.00')
    if selected_customer:
        entries, closing_balance = build_customer_ledger(selected_customer)

    return render(request, 'finance/customer_ledger.html', {
        'customers': customers,
        'selected_customer': selected_customer,
        'entries': entries,
        'closing_balance': closing_balance,
    })


@role_required(*FINANCE_ROLES, User.Role.TRANSPORT_MANAGER)
def trip_pnl_view(request):
    """Trip-wise Profit & Loss report + Interactive Profit Calculator."""
    trips_qs = scope_queryset_to_org(
        Trip.objects.exclude(status=Trip.Status.CANCELLED).select_related('booking', 'booking__customer', 'vehicle', 'driver'),
        request,
    )
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    vehicle_id = request.GET.get('vehicle', '').strip()
    driver_id = request.GET.get('driver', '').strip()

    if date_from:
        trips_qs = trips_qs.filter(created_at__date__gte=date_from)
    if date_to:
        trips_qs = trips_qs.filter(created_at__date__lte=date_to)
    if vehicle_id:
        trips_qs = trips_qs.filter(vehicle_id=vehicle_id)
    if driver_id:
        trips_qs = trips_qs.filter(driver_id=driver_id)

    rows = []
    total_income = Decimal('0.00')
    total_expense = Decimal('0.00')
    for trip in trips_qs[:200]:
        exps = trip.expenses.values('category').annotate(amt=Sum('amount'))
        cat_map = {e['category']: e['amt'] or Decimal('0.00') for e in exps}
        diesel = cat_map.get(Expense.Category.DIESEL, Decimal('0.00'))
        toll = cat_map.get(Expense.Category.TOLL, Decimal('0.00')) + cat_map.get(Expense.Category.FASTAG, Decimal('0.00'))
        driver_exp = cat_map.get(Expense.Category.DRIVER_PAYMENT, Decimal('0.00'))
        other_exp = sum(
            (v for k, v in cat_map.items() if k not in (Expense.Category.DIESEL, Expense.Category.TOLL, Expense.Category.FASTAG, Expense.Category.DRIVER_PAYMENT)),
            Decimal('0.00'),
        )
        trip_exp = diesel + toll + driver_exp + other_exp
        trip_inc = trip.trip_income
        profit = trip_inc - trip_exp
        total_income += trip_inc
        total_expense += trip_exp
        rows.append({
            'trip': trip,
            'income': trip_inc,
            'diesel': diesel,
            'toll': toll,
            'driver_exp': driver_exp,
            'other_exp': other_exp,
            'total_expense': trip_exp,
            'profit': profit,
        })

    vehicles = scope_queryset_to_org(Vehicle.objects.all(), request)
    drivers = scope_queryset_to_org(Driver.objects.all(), request)

    return render(request, 'finance/trip_pnl.html', {
        'rows': rows,
        'total_income': total_income,
        'total_expense': total_expense,
        'net_profit': total_income - total_expense,
        'vehicles': vehicles,
        'drivers': drivers,
        'date_from': date_from,
        'date_to': date_to,
        'vehicle_id': vehicle_id,
        'driver_id': driver_id,
    })
