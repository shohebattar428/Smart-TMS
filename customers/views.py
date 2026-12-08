from decimal import Decimal
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q, Sum
from django.shortcuts import redirect, render

from accounts.models import ActivityLog, User
from accounts.permissions import (
    FINANCE_ROLES,
    OPERATIONS_ROLES,
    STAFF_ROLES,
    get_org_object_or_404,
    get_target_organization_for_create,
    role_required,
    scope_queryset_to_org,
)
from accounts.utils import log_activity, parse_decimal
from bookings.models import CustomerFeedback
from customers.models import Customer
from finance.models import Invoice, Payment
from organizations.models import Branch, Organization


@role_required(*STAFF_ROLES)
def customer_list(request):
    qs = scope_queryset_to_org(
        Customer.objects.select_related('organization', 'branch', 'user'),
        request,
    )
    q = request.GET.get('q', '').strip()
    ctype = request.GET.get('customer_type', '').strip()
    active_filter = request.GET.get('active', '').strip()

    if q:
        qs = qs.filter(
            Q(name__icontains=q)
            | Q(contact_person__icontains=q)
            | Q(mobile__icontains=q)
            | Q(email__icontains=q)
            | Q(gst_number__icontains=q)
        )
    if ctype:
        qs = qs.filter(customer_type=ctype)
    if active_filter == '1':
        qs = qs.filter(is_active=True)
    elif active_filter == '0':
        qs = qs.filter(is_active=False)

    paginator = Paginator(qs, 15)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'customers/customer_list.html', {
        'page_obj': page_obj,
        'type_choices': Customer.CustomerType.choices,
        'q': q,
        'ctype': ctype,
        'active_filter': active_filter,
    })


@role_required(*OPERATIONS_ROLES, User.Role.ACCOUNTANT)
def customer_create(request):
    organizations = Organization.objects.filter(is_active=True).order_by('name')
    if not request.user.is_super_admin:
        organizations = organizations.filter(pk=request.user.organization_id)
    branches = scope_queryset_to_org(Branch.objects.filter(is_active=True), request)

    if request.method == 'POST':
        org = get_target_organization_for_create(request)
        if request.user.is_super_admin and request.POST.get('organization'):
            org = Organization.objects.filter(pk=request.POST.get('organization'), is_active=True).first() or org
        if not org:
            messages.error(request, 'Please create/select an organization first.')
            return redirect('organizations:list')

        name = request.POST.get('name', '').strip()
        contact_person = request.POST.get('contact_person', '').strip()
        mobile = request.POST.get('mobile', '').strip()
        email = request.POST.get('email', '').strip()
        address = request.POST.get('address', '').strip()
        billing_address = request.POST.get('billing_address', '').strip()
        gst_number = request.POST.get('gst_number', '').strip().upper()
        customer_type = request.POST.get('customer_type', Customer.CustomerType.CORPORATE)
        credit_limit = parse_decimal(request.POST.get('credit_limit'), '0.00')
        branch_id = request.POST.get('branch', '').strip()
        branch = Branch.objects.filter(pk=branch_id, organization=org).first() if branch_id else None
        notes = request.POST.get('notes', '').strip()

        create_login = request.POST.get('create_login') == 'on'
        portal_username = request.POST.get('portal_username', '').strip()
        portal_password = request.POST.get('portal_password', '').strip()

        if not name or not mobile or not address:
            messages.error(request, 'Customer/company name, mobile number, and address are required.')
        elif credit_limit is None or credit_limit < 0:
            messages.error(request, 'Enter a valid credit limit.')
        elif create_login and (not portal_username or not portal_password):
            messages.error(request, 'Provide username and password for customer portal account.')
        elif create_login and User.objects.filter(username__iexact=portal_username).exists():
            messages.error(request, f'Username "{portal_username}" is already taken.')
        else:
            with transaction.atomic():
                linked_user = None
                if create_login:
                    parts = (contact_person or name).split(None, 1)
                    linked_user = User.objects.create_user(
                        username=portal_username,
                        email=email,
                        password=portal_password,
                        first_name=parts[0],
                        last_name=parts[1] if len(parts) > 1 else '',
                        phone=mobile,
                        role=User.Role.CUSTOMER,
                        organization=org,
                        branch=branch,
                    )
                customer = Customer.objects.create(
                    organization=org,
                    branch=branch,
                    user=linked_user,
                    name=name,
                    contact_person=contact_person,
                    mobile=mobile,
                    email=email,
                    address=address,
                    billing_address=billing_address or address,
                    gst_number=gst_number,
                    customer_type=customer_type,
                    credit_limit=credit_limit,
                    notes=notes,
                )
                log_activity(request, ActivityLog.Action.CREATE, 'customers', f'Added customer {customer.name}', obj=customer)
            messages.success(request, f'Customer "{customer.name}" added successfully.')
            return redirect('customers:detail', pk=customer.pk)

    return render(request, 'customers/customer_form.html', {
        'mode': 'create',
        'organizations': organizations,
        'branches': branches,
        'type_choices': Customer.CustomerType.choices,
    })


def build_customer_ledger(customer):
    """Build chronological ledger entries and running balance from invoices and customer payments."""
    invoices = customer.invoices.exclude(status=Invoice.Status.CANCELLED).order_by('invoice_date', 'created_at')
    payments = customer.payments.filter(
        party_type=Payment.PartyType.CUSTOMER,
        status=Payment.Status.COMPLETED,
    ).order_by('payment_date', 'created_at')

    entries = []
    for inv in invoices:
        entries.append({
            'date': inv.invoice_date,
            'created_at': inv.created_at,
            'type': 'Invoice',
            'reference': inv.invoice_number,
            'description': f'Invoice {inv.invoice_number} (LR {inv.lr_number})',
            'debit': inv.total_amount,
            'credit': Decimal('0.00'),
        })
    for pay in payments:
        is_refund = pay.payment_category == Payment.Category.REFUND
        entries.append({
            'date': pay.payment_date,
            'created_at': pay.created_at,
            'type': 'Refund' if is_refund else 'Payment',
            'reference': pay.receipt_number,
            'description': f'{pay.get_payment_category_display()} via {pay.get_payment_method_display()}',
            'debit': pay.amount if is_refund else Decimal('0.00'),
            'credit': Decimal('0.00') if is_refund else pay.amount,
        })

    entries.sort(key=lambda x: (x['date'], x['created_at']))
    running = Decimal('0.00')
    for row in entries:
        running += row['debit'] - row['credit']
        row['balance'] = running
    return entries, running


@role_required(*STAFF_ROLES)
def customer_detail(request, pk):
    customer = get_org_object_or_404(Customer.objects.select_related('organization', 'branch', 'user'), request, pk=pk)
    bookings = customer.bookings.select_related('assigned_vehicle', 'assigned_driver').order_by('-booking_date')[:15]
    invoices = customer.invoices.order_by('-invoice_date')[:15]
    payments = customer.payments.filter(party_type=Payment.PartyType.CUSTOMER).order_by('-payment_date')[:15]
    ledger_entries, closing_balance = build_customer_ledger(customer)

    total_invoiced = customer.invoices.exclude(status=Invoice.Status.CANCELLED).aggregate(
        total=Sum('total_amount')
    )['total'] or Decimal('0.00')
    total_paid = customer.payments.filter(
        party_type=Payment.PartyType.CUSTOMER,
        status=Payment.Status.COMPLETED,
    ).exclude(payment_category=Payment.Category.REFUND).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    outstanding = customer.invoices.exclude(status=Invoice.Status.CANCELLED).aggregate(
        total=Sum('pending_amount')
    )['total'] or Decimal('0.00')

    return render(request, 'customers/customer_detail.html', {
        'customer': customer,
        'bookings': bookings,
        'invoices': invoices,
        'payments': payments,
        'ledger_entries': ledger_entries,
        'closing_balance': closing_balance,
        'total_invoiced': total_invoiced,
        'total_paid': total_paid,
        'outstanding': outstanding,
    })


@role_required(*OPERATIONS_ROLES, User.Role.ACCOUNTANT)
def customer_edit(request, pk):
    customer = get_org_object_or_404(Customer, request, pk=pk)
    branches = scope_queryset_to_org(Branch.objects.filter(is_active=True), request).filter(
        organization=customer.organization
    )

    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        contact_person = request.POST.get('contact_person', '').strip()
        mobile = request.POST.get('mobile', '').strip()
        email = request.POST.get('email', '').strip()
        address = request.POST.get('address', '').strip()
        billing_address = request.POST.get('billing_address', '').strip()
        gst_number = request.POST.get('gst_number', '').strip().upper()
        customer_type = request.POST.get('customer_type', customer.customer_type)
        credit_limit = parse_decimal(request.POST.get('credit_limit'), '0.00')
        is_active = request.POST.get('is_active') == 'on'
        branch_id = request.POST.get('branch', '').strip()
        branch = Branch.objects.filter(pk=branch_id, organization=customer.organization).first() if branch_id else None
        notes = request.POST.get('notes', '').strip()

        if not name or not mobile or not address:
            messages.error(request, 'Customer name, mobile, and address are required.')
        elif credit_limit is None or credit_limit < 0:
            messages.error(request, 'Enter a valid credit limit.')
        else:
            customer.branch = branch
            customer.name = name
            customer.contact_person = contact_person
            customer.mobile = mobile
            customer.email = email
            customer.address = address
            customer.billing_address = billing_address or address
            customer.gst_number = gst_number
            customer.customer_type = customer_type
            customer.credit_limit = credit_limit
            customer.is_active = is_active
            customer.notes = notes
            customer.save()
            log_activity(request, ActivityLog.Action.UPDATE, 'customers', f'Updated customer {customer.name}', obj=customer)
            messages.success(request, f'Customer "{customer.name}" updated.')
            return redirect('customers:detail', pk=customer.pk)

    return render(request, 'customers/customer_form.html', {
        'mode': 'edit',
        'customer': customer,
        'branches': branches,
        'type_choices': Customer.CustomerType.choices,
    })


@role_required(*OPERATIONS_ROLES)
def customer_delete(request, pk):
    if request.method != 'POST':
        return redirect('customers:list')
    customer = get_org_object_or_404(Customer, request, pk=pk)
    if customer.bookings.exists() or customer.invoices.exists() or customer.payments.exists():
        messages.error(
            request,
            f'Customer "{customer.name}" has bookings or financial records and cannot be deleted. Mark as inactive instead.',
        )
        return redirect('customers:detail', pk=customer.pk)
    name = customer.name
    org = customer.organization
    customer.delete()
    log_activity(request, ActivityLog.Action.DELETE, 'customers', f'Deleted customer {name}', organization=org)
    messages.success(request, f'Customer "{name}" deleted.')
    return redirect('customers:list')


@role_required(*STAFF_ROLES)
def feedback_list(request):
    qs = scope_queryset_to_org(
        CustomerFeedback.objects.select_related('customer', 'booking', 'organization'),
        request,
    )
    status = request.GET.get('status', '').strip()
    if status:
        qs = qs.filter(status=status)

    if request.method == 'POST':
        fb_id = request.POST.get('feedback_id')
        new_status = request.POST.get('status', '').strip()
        admin_response = request.POST.get('admin_response', '').strip()
        fb = get_org_object_or_404(CustomerFeedback, request, pk=fb_id)
        if new_status in dict(CustomerFeedback.Status.choices):
            fb.status = new_status
            fb.admin_response = admin_response
            fb.resolved_by = request.user
            fb.save()
            log_activity(request, ActivityLog.Action.UPDATE, 'customers', f'Updated customer feedback #{fb.pk}', obj=fb)
            messages.success(request, 'Feedback / complaint updated.')
        return redirect('customers:feedbacks')

    paginator = Paginator(qs, 15)
    page_obj = paginator.get_page(request.GET.get('page'))
    return render(request, 'customers/feedback_list.html', {
        'page_obj': page_obj,
        'status_choices': CustomerFeedback.Status.choices,
        'selected_status': status,
    })
