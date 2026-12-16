from decimal import Decimal
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Q, Sum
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
    parse_date_safe,
    parse_decimal,
    parse_int,
    safe_get_by_pk,
    validate_uploaded_file,
)
from expenses.models import Expense
from organizations.models import Branch, Organization
from trips.models import Trip
from vehicles.models import Vehicle


@role_required(*STAFF_ROLES)
def expense_list(request):
    qs = scope_queryset_to_org(
        Expense.objects.select_related('vehicle', 'trip', 'organization', 'branch'),
        request,
    )
    q = request.GET.get('q', '').strip()
    category = request.GET.get('category', '').strip()
    vehicle_id = request.GET.get('vehicle', '').strip()
    trip_id = request.GET.get('trip', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    df_parsed = parse_date_safe(date_from)
    dt_parsed = parse_date_safe(date_to)

    if q:
        qs = qs.filter(
            Q(description__icontains=q)
            | Q(reference_number__icontains=q)
            | Q(vehicle__registration_number__icontains=q)
            | Q(trip__trip_id__icontains=q)
        )
    if category:
        qs = qs.filter(category=category)
    if vehicle_id:
        veh_pk = parse_int(vehicle_id)
        qs = qs.filter(vehicle_id=veh_pk) if veh_pk is not None else qs.none()
    if trip_id:
        trip_pk = parse_int(trip_id)
        qs = qs.filter(trip_id=trip_pk) if trip_pk is not None else qs.none()
    if df_parsed:
        qs = qs.filter(expense_date__gte=df_parsed)
    if dt_parsed:
        qs = qs.filter(expense_date__lte=dt_parsed)

    total_amount = qs.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    paginator = Paginator(qs, 20)
    page_obj = paginator.get_page(request.GET.get('page'))

    vehicles = scope_queryset_to_org(Vehicle.objects.all(), request)
    trips = scope_queryset_to_org(Trip.objects.order_by('-created_at'), request)[:100]

    return render(request, 'expenses/expense_list.html', {
        'page_obj': page_obj,
        'category_choices': Expense.Category.choices,
        'vehicles': vehicles,
        'trips': trips,
        'total_amount': total_amount,
        'q': q,
        'category': category,
        'vehicle_id': vehicle_id,
        'trip_id': trip_id,
        'date_from': date_from,
        'date_to': date_to,
    })


@role_required(*STAFF_ROLES)
def expense_create(request):
    vehicles = scope_queryset_to_org(Vehicle.objects.all(), request)
    trips = scope_queryset_to_org(Trip.objects.select_related('vehicle').order_by('-created_at'), request)
    branches = scope_queryset_to_org(Branch.objects.filter(is_active=True), request)
    organizations = Organization.objects.filter(is_active=True).order_by('name')
    if not request.user.is_super_admin:
        organizations = organizations.filter(pk=request.user.organization_id)

    if request.method == 'POST':
        org = get_target_organization_for_create(request)
        if request.user.is_super_admin and request.POST.get('organization'):
            org = safe_get_by_pk(Organization.objects.filter(is_active=True), request.POST.get('organization')) or org

        vehicle_id = request.POST.get('vehicle', '').strip()
        trip_id = request.POST.get('trip', '').strip()
        trip = safe_get_by_pk(trips, trip_id) if trip_id else None
        vehicle = safe_get_by_pk(vehicles, vehicle_id) if vehicle_id else (trip.vehicle if trip else None)
        if not org and vehicle:
            org = vehicle.organization
        if not org and trip:
            org = trip.organization

        category = request.POST.get('category', Expense.Category.OTHER).strip()
        if category not in Expense.Category.values:
            category = Expense.Category.OTHER
        amount = parse_decimal(request.POST.get('amount'))
        exp_date_raw = request.POST.get('expense_date', '').strip()
        expense_date = parse_date_safe(exp_date_raw) if exp_date_raw else timezone.localdate()
        payment_method = request.POST.get('payment_method', Expense.PaymentMethod.CASH).strip()
        if payment_method not in Expense.PaymentMethod.values:
            payment_method = Expense.PaymentMethod.CASH
        reference_number = request.POST.get('reference_number', '').strip()
        description = request.POST.get('description', '').strip()
        branch_id = request.POST.get('branch', '').strip()
        branch = safe_get_by_pk(Branch.objects.all(), branch_id, organization=org) if branch_id and org else (vehicle.branch if vehicle else None)
        receipt = request.FILES.get('receipt')

        ok_file, err_file = validate_uploaded_file(receipt, ALLOWED_DOCUMENT_EXTENSIONS)
        if not org:
            messages.error(request, 'Please select an organization.')
        elif vehicle and vehicle.organization_id != org.pk:
            messages.error(request, 'Selected vehicle does not belong to the chosen organization.')
        elif trip and trip.organization_id != org.pk:
            messages.error(request, 'Selected trip does not belong to the chosen organization.')
        elif expense_date is None:
            messages.error(request, 'Enter a valid YYYY-MM-DD expense date.')
        elif amount is None or amount <= 0:
            messages.error(request, 'Expense amount must be greater than zero.')
        elif not ok_file:
            messages.error(request, err_file)
        else:
            exp = Expense.objects.create(
                organization=org,
                branch=branch,
                category=category,
                vehicle=vehicle,
                trip=trip,
                amount=amount,
                expense_date=expense_date,
                payment_method=payment_method,
                reference_number=reference_number,
                description=description,
                receipt=receipt,
                created_by=request.user,
            )
            log_activity(request, ActivityLog.Action.CREATE, 'expenses', f'Added {exp.get_category_display()} expense Rs.{exp.amount}', obj=exp)
            messages.success(request, f'Expense recorded (Rs.{exp.amount}).')
            return redirect('expenses:list')

    return render(request, 'expenses/expense_form.html', {
        'mode': 'create',
        'vehicles': vehicles,
        'trips': trips[:100],
        'branches': branches,
        'organizations': organizations,
        'category_choices': Expense.Category.choices,
        'payment_methods': Expense.PaymentMethod.choices,
        'today': timezone.localdate().isoformat(),
    })


@role_required(*STAFF_ROLES)
def expense_edit(request, pk):
    exp = get_org_object_or_404(Expense, request, pk=pk)
    if exp.is_auto_synced:
        messages.info(request, 'This expense is auto-synced from Fuel or Maintenance. Edit it from that module to keep records consistent.')
        return redirect('fuel:edit' if exp.fuel_entry_id else 'maintenance:edit', pk=exp.fuel_entry_id or exp.maintenance_record_id)

    vehicles = scope_queryset_to_org(Vehicle.objects.filter(organization=exp.organization), request)
    trips = scope_queryset_to_org(Trip.objects.filter(organization=exp.organization).order_by('-created_at'), request)
    branches = scope_queryset_to_org(Branch.objects.filter(organization=exp.organization, is_active=True), request)

    if request.method == 'POST':
        amount = parse_decimal(request.POST.get('amount'))
        exp_date_raw = request.POST.get('expense_date', '').strip()
        parsed_date = parse_date_safe(exp_date_raw) if exp_date_raw else exp.expense_date
        receipt = request.FILES.get('receipt')
        ok_file, err_file = validate_uploaded_file(receipt, ALLOWED_DOCUMENT_EXTENSIONS)
        if amount is None or amount <= 0:
            messages.error(request, 'Expense amount must be greater than zero.')
        elif parsed_date is None:
            messages.error(request, 'Enter a valid YYYY-MM-DD expense date.')
        elif not ok_file:
            messages.error(request, err_file)
        else:
            vehicle_id = request.POST.get('vehicle', '').strip()
            trip_id = request.POST.get('trip', '').strip()
            branch_id = request.POST.get('branch', '').strip()
            cat_val = request.POST.get('category', exp.category).strip()
            pm_val = request.POST.get('payment_method', exp.payment_method).strip()
            exp.category = cat_val if cat_val in Expense.Category.values else exp.category
            exp.vehicle = safe_get_by_pk(vehicles, vehicle_id) if vehicle_id else None
            exp.trip = safe_get_by_pk(trips, trip_id) if trip_id else None
            exp.branch = safe_get_by_pk(branches, branch_id) if branch_id else None
            exp.amount = amount
            exp.expense_date = parsed_date
            exp.payment_method = pm_val if pm_val in Expense.PaymentMethod.values else exp.payment_method
            exp.reference_number = request.POST.get('reference_number', '').strip()
            exp.description = request.POST.get('description', '').strip()
            if receipt:
                exp.receipt = receipt
            exp.save()
            log_activity(request, ActivityLog.Action.UPDATE, 'expenses', f'Updated expense #{exp.pk}', obj=exp)
            messages.success(request, 'Expense updated.')
            return redirect('expenses:list')

    return render(request, 'expenses/expense_form.html', {
        'mode': 'edit',
        'expense': exp,
        'vehicles': vehicles,
        'trips': trips[:100],
        'branches': branches,
        'category_choices': Expense.Category.choices,
        'payment_methods': Expense.PaymentMethod.choices,
        'today': timezone.localdate().isoformat(),
    })


@role_required(*FINANCE_ROLES)
def expense_delete(request, pk):
    if request.method != 'POST':
        return redirect('expenses:list')
    exp = get_org_object_or_404(Expense, request, pk=pk)
    if exp.is_auto_synced:
        messages.error(request, 'Delete synced Diesel/Maintenance expenses from the Fuel or Maintenance module.')
        return redirect('expenses:list')
    org = exp.organization
    desc = str(exp)
    exp.delete()
    log_activity(request, ActivityLog.Action.DELETE, 'expenses', f'Deleted expense {desc}', organization=org)
    messages.success(request, 'Expense deleted.')
    return redirect('expenses:list')
