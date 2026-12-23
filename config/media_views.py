"""
Permission-checked private media access endpoint.

Ensures driver identity/licence documents, vehicle compliance PDFs, e-way bills,
fuel/expense/maintenance receipts, and delivery proofs/signatures are only served
to authorized users within their organization or own driver/customer records.
"""

import mimetypes
import os

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404

from accounts.models import User
from accounts.permissions import (
    FINANCE_ROLES,
    OPERATIONS_ROLES,
    STAFF_ROLES,
    get_org_object_or_404,
)
from bookings.models import BookingDocument
from config.storage import SmartTMSCloudinaryStorage, get_signed_private_media_url
from drivers.models import Driver
from expenses.models import Expense
from finance.models import Invoice
from fuel.models import FuelEntry
from maintenance.models import MaintenanceRecord
from trips.models import Trip
from vehicles.models import Vehicle


def _resolve_authorized_file_field(request, resource, pk, field):
    user = request.user
    role = user.effective_role

    if resource == 'driver' and field in {'licence_document', 'aadhaar_document'}:
        if role in (*OPERATIONS_ROLES, User.Role.ACCOUNTANT):
            obj = get_org_object_or_404(Driver, request, pk=pk)
        elif user.is_driver:
            obj = get_object_or_404(Driver, pk=pk, user=user)
        else:
            raise PermissionDenied('You do not have permission to access driver documents.')
        return getattr(obj, field)

    if resource == 'vehicle' and field in {
        'rc_document',
        'insurance_document',
        'puc_document',
        'fitness_document',
        'permit_document',
    }:
        if role not in (*OPERATIONS_ROLES, User.Role.ACCOUNTANT):
            raise PermissionDenied('You do not have permission to access vehicle documents.')
        obj = get_org_object_or_404(Vehicle, request, pk=pk)
        return getattr(obj, field)

    if resource == 'invoice' and field == 'eway_bill_document':
        if role in (*FINANCE_ROLES, User.Role.TRANSPORT_MANAGER):
            obj = get_org_object_or_404(Invoice, request, pk=pk)
        elif user.is_customer:
            obj = get_object_or_404(Invoice.objects.select_related('customer'), pk=pk, customer__user=user)
        else:
            raise PermissionDenied('You do not have permission to access invoice documents.')
        return obj.eway_bill_document

    if resource == 'trip' and field in {'delivery_proof', 'customer_signature'}:
        if role in STAFF_ROLES:
            obj = get_org_object_or_404(Trip, request, pk=pk)
        elif user.is_driver:
            obj = get_object_or_404(Trip.objects.select_related('driver'), pk=pk, driver__user=user)
        elif user.is_customer:
            obj = get_object_or_404(Trip.objects.select_related('booking__customer'), pk=pk, booking__customer__user=user)
        else:
            raise PermissionDenied('You do not have permission to access trip proof documents.')
        return getattr(obj, field)

    if resource == 'fuel' and field == 'receipt':
        if role in STAFF_ROLES:
            obj = get_org_object_or_404(FuelEntry, request, pk=pk)
        elif user.is_driver:
            obj = get_object_or_404(FuelEntry.objects.select_related('driver'), pk=pk, driver__user=user)
        else:
            raise PermissionDenied('You do not have permission to access fuel receipts.')
        return obj.receipt

    if resource == 'expense' and field == 'receipt':
        if role not in STAFF_ROLES:
            raise PermissionDenied('You do not have permission to access expense receipts.')
        obj = get_org_object_or_404(Expense, request, pk=pk)
        return obj.receipt

    if resource == 'maintenance' and field == 'receipt':
        if role not in (*OPERATIONS_ROLES, User.Role.ACCOUNTANT):
            raise PermissionDenied('You do not have permission to access maintenance receipts.')
        obj = get_org_object_or_404(MaintenanceRecord, request, pk=pk)
        return obj.receipt

    if resource == 'booking_doc' and field == 'file':
        if role in STAFF_ROLES:
            obj = get_org_object_or_404(BookingDocument, request, pk=pk)
        elif user.is_customer:
            obj = get_object_or_404(
                BookingDocument.objects.select_related('booking__customer'),
                pk=pk,
                booking__customer__user=user,
                is_customer_visible=True,
            )
        else:
            raise PermissionDenied('You do not have permission to access booking documents.')
        return obj.file

    raise Http404('Document not found.')


@login_required
def secure_media_access(request, resource, pk, field):
    """Serve private media via short-lived signed Cloudinary URLs or protected local FileResponse."""
    file_field = _resolve_authorized_file_field(request, resource, pk, field)
    if not file_field or not file_field.name:
        raise Http404('Document not uploaded.')

    download = request.GET.get('download') in ('1', 'true', 'yes')

    if isinstance(file_field.storage, SmartTMSCloudinaryStorage):
        signed_url = get_signed_private_media_url(
            file_field.name,
            expires_seconds=120,
            download=download,
        )
        response = HttpResponseRedirect(signed_url)
        response['Cache-Control'] = 'no-store, private'
        return response

    try:
        with file_field.open('rb') as fh:
            data = fh.read()
    except FileNotFoundError as exc:
        raise Http404('Document file is missing from storage.') from exc

    content_type, _ = mimetypes.guess_type(file_field.name)
    filename = os.path.basename(file_field.name).replace('"', '')
    disposition = 'attachment' if download else 'inline'
    response = HttpResponse(data, content_type=content_type or 'application/octet-stream')
    response['Content-Disposition'] = f'{disposition}; filename="{filename}"'
    response['Cache-Control'] = 'no-store, private'
    return response
