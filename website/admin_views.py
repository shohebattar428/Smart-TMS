from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.validators import URLValidator
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.text import slugify

from accounts.models import ActivityLog, User
from accounts.permissions import (
    OPERATIONS_ROLES,
    STAFF_ROLES,
    get_active_organization,
    get_org_object_or_404,
    role_required,
    scope_queryset_to_org,
)
from accounts.utils import ALLOWED_IMAGE_EXTENSIONS, log_activity, parse_date_safe, parse_int, validate_uploaded_file
from notifications.models import Notification
from notifications.services import notify_user, send_email_reliable
from organizations.models import Branch, Organization
from vehicles.models import Vehicle
from .models import (
    ContactInquiry,
    QuoteRequest,
    WebsiteBlogPost,
    WebsiteFAQ,
    WebsiteFleetCategory,
    WebsiteService,
    WebsiteTestimonial,
)
from .services import convert_quote_to_booking_atomic, ensure_website_defaults, get_website_settings


def _scope_website_leads(queryset, request):
    """Apply both organization and optional branch isolation for internal quote/inquiry views."""
    scoped = scope_queryset_to_org(queryset, request)
    if not request.user.is_super_admin and request.user.branch_id:
        scoped = scoped.filter(Q(branch_id=request.user.branch_id) | Q(branch__isnull=True))
    return scoped


@role_required(*OPERATIONS_ROLES)
def admin_dashboard(request):
    ensure_website_defaults() if not WebsiteService.objects.exists() else None
    quotes_qs = _scope_website_leads(QuoteRequest.objects.all(), request)
    inquiries_qs = _scope_website_leads(ContactInquiry.objects.all(), request)

    metrics = {
        'total_quotes': quotes_qs.count(),
        'pending_quotes': quotes_qs.filter(status__in=[QuoteRequest.Status.PENDING_REVIEW, QuoteRequest.Status.UNDER_REVIEW]).count(),
        'approved_quotes': quotes_qs.filter(status__in=[QuoteRequest.Status.APPROVED, QuoteRequest.Status.CONVERTED]).count(),
        'rejected_quotes': quotes_qs.filter(status=QuoteRequest.Status.REJECTED).count(),
        'total_inquiries': inquiries_qs.count(),
        'unread_inquiries': inquiries_qs.filter(is_read=False).count(),
        'resolved_inquiries': inquiries_qs.filter(status=ContactInquiry.Status.RESOLVED).count(),
    }
    return render(request, 'website/admin/dashboard.html', {
        'metrics': metrics,
        'recent_quotes': quotes_qs.select_related('assigned_to', 'converted_booking')[:8],
        'recent_inquiries': inquiries_qs.select_related('assigned_to')[:8],
    })


@role_required(*OPERATIONS_ROLES)
def admin_quote_list(request):
    qs = _scope_website_leads(
        QuoteRequest.objects.select_related('organization', 'branch', 'assigned_to', 'converted_booking'),
        request,
    )
    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip()
    date_from = parse_date_safe(request.GET.get('date_from'))
    date_to = parse_date_safe(request.GET.get('date_to'))

    if q:
        qs = qs.filter(
            Q(quote_reference__icontains=q)
            | Q(customer_name__icontains=q)
            | Q(email__icontains=q)
            | Q(pickup_location__icontains=q)
            | Q(delivery_location__icontains=q)
        )
    if status:
        qs = qs.filter(status=status)
    if date_from:
        qs = qs.filter(created_at__date__gte=date_from)
    if date_to:
        qs = qs.filter(created_at__date__lte=date_to)

    paginator = Paginator(qs, 20)
    page_obj = paginator.get_page(request.GET.get('page'))
    return render(request, 'website/admin/quote_list.html', {
        'page_obj': page_obj,
        'status_choices': QuoteRequest.Status.choices,
        'selected_status': status,
        'q': q,
        'date_from': request.GET.get('date_from', ''),
        'date_to': request.GET.get('date_to', ''),
    })


@role_required(*OPERATIONS_ROLES)
def admin_quote_detail(request, pk):
    quote = get_org_object_or_404(_scope_website_leads(QuoteRequest.objects.select_related('organization', 'branch', 'assigned_to', 'converted_booking', 'customer'), request), request, pk=pk)
    staff_users = User.objects.filter(
        is_active=True,
        role__in=STAFF_ROLES,
    )
    if quote.organization_id:
        staff_users = staff_users.filter(Q(organization_id=quote.organization_id) | Q(is_superuser=True) | Q(role=User.Role.SUPER_ADMIN))
    branches = Branch.objects.filter(organization=quote.organization, is_active=True) if quote.organization_id else Branch.objects.none()

    if request.method == 'POST':
        action = request.POST.get('action', '').strip()

        if action == 'update_quote':
            if quote.status == QuoteRequest.Status.CONVERTED:
                messages.error(request, 'Converted quotes cannot be modified after booking creation.')
                return redirect('website:admin_quote_detail', pk=quote.pk)

            new_status = request.POST.get('status', quote.status).strip()
            valid_statuses = {c[0] for c in QuoteRequest.Status.choices if c[0] != QuoteRequest.Status.CONVERTED}
            if new_status in valid_statuses:
                quote.status = new_status
            assigned_id = parse_int(request.POST.get('assigned_to'))
            if assigned_id:
                assignee = staff_users.filter(pk=assigned_id).first()
                quote.assigned_to = assignee
            else:
                quote.assigned_to = None

            raw_price = request.POST.get('proposed_price', '').strip()
            if raw_price:
                try:
                    price = Decimal(raw_price)
                    if price < Decimal('0.00'):
                        raise ValueError('Proposed price cannot be negative.')
                    quote.proposed_price = price
                except (InvalidOperation, ValueError):
                    messages.error(request, 'Enter a valid non-negative proposed quote price.')
                    return redirect('website:admin_quote_detail', pk=quote.pk)

            quote.quote_notes = request.POST.get('quote_notes', '').strip()
            quote.internal_notes = request.POST.get('internal_notes', '').strip()
            quote.save()

            log_activity(request, ActivityLog.Action.UPDATE, 'website', f'Updated quote {quote.quote_reference} ({quote.get_status_display()})', obj=quote, organization=quote.organization)

            if quote.assigned_to_id and quote.assigned_to_id != request.user.pk:
                notify_user(
                    quote.assigned_to,
                    f"Quote Assigned: {quote.quote_reference}",
                    f"You were assigned quote request {quote.quote_reference} ({quote.customer_name}).",
                    category=Notification.Category.BOOKING,
                    link=f"/website-admin/quotes/{quote.pk}/",
                    organization=quote.organization,
                    unique_key=f"qt:assign:{quote.pk}:{quote.assigned_to_id}",
                    send_email=True,
                )

            if request.POST.get('notify_customer') == 'on' and quote.email:
                price_line = f"Rs.{quote.proposed_price}" if quote.proposed_price is not None else 'Pending Final Calculation'
                send_email_reliable(
                    to_email=quote.email,
                    subject=f"Smart-TMS Quote Update: {quote.quote_reference}",
                    template_name='transactional_notification',
                    context={
                        'recipient_name': quote.customer_name,
                        'title': f"Quote Update: {quote.quote_reference}",
                        'message': f"Your transport quote request status is now {quote.get_status_display()}. {quote.quote_notes}".strip(),
                        'badge_text': quote.get_status_display(),
                        'organization_name': quote.organization.name if quote.organization else 'Smart-TMS Logistics',
                        'details': [
                            ('Quote Reference', quote.quote_reference),
                            ('Status', quote.get_status_display()),
                            ('Proposed Price', price_line),
                            ('Route', f"{quote.pickup_location[:80]} -> {quote.delivery_location[:80]}"),
                        ],
                    },
                    recipient=quote.user,
                    organization=quote.organization,
                    category=Notification.Category.BOOKING,
                    is_critical=False,
                )
            messages.success(request, f"Quote {quote.quote_reference} updated cleanly.")

        elif action == 'convert_booking':
            raw_charge = request.POST.get('transport_charges', '').strip()
            charge = None
            if raw_charge:
                try:
                    charge = Decimal(raw_charge)
                except InvalidOperation:
                    messages.error(request, 'Invalid booking transport charge amount.')
                    return redirect('website:admin_quote_detail', pk=quote.pk)
            branch_id = parse_int(request.POST.get('branch_id'))
            try:
                booking, _ = convert_quote_to_booking_atomic(
                    quote.pk,
                    actor_user=request.user,
                    transport_charges=charge,
                    branch_id=branch_id,
                    request=request,
                )
                messages.success(request, f"Quote converted cleanly to confirmed Booking {booking.booking_id}.")
                return redirect('bookings:detail', pk=booking.pk)
            except ValueError as exc:
                messages.error(request, str(exc))

        return redirect('website:admin_quote_detail', pk=quote.pk)

    return render(request, 'website/admin/quote_detail.html', {
        'quote': quote,
        'status_choices': [c for c in QuoteRequest.Status.choices if c[0] != QuoteRequest.Status.CONVERTED],
        'staff_users': staff_users.order_by('username'),
        'branches': branches,
    })


@role_required(*OPERATIONS_ROLES)
def admin_inquiry_list(request):
    qs = _scope_website_leads(
        ContactInquiry.objects.select_related('organization', 'branch', 'assigned_to'),
        request,
    )
    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip()
    date_from = parse_date_safe(request.GET.get('date_from'))
    date_to = parse_date_safe(request.GET.get('date_to'))

    if q:
        qs = qs.filter(
            Q(inquiry_reference__icontains=q)
            | Q(name__icontains=q)
            | Q(email__icontains=q)
            | Q(subject__icontains=q)
        )
    if status:
        qs = qs.filter(status=status)
    if date_from:
        qs = qs.filter(created_at__date__gte=date_from)
    if date_to:
        qs = qs.filter(created_at__date__lte=date_to)

    paginator = Paginator(qs, 20)
    page_obj = paginator.get_page(request.GET.get('page'))
    return render(request, 'website/admin/inquiry_list.html', {
        'page_obj': page_obj,
        'status_choices': ContactInquiry.Status.choices,
        'selected_status': status,
        'q': q,
        'date_from': request.GET.get('date_from', ''),
        'date_to': request.GET.get('date_to', ''),
    })


@role_required(*OPERATIONS_ROLES)
def admin_inquiry_detail(request, pk):
    inquiry = get_org_object_or_404(_scope_website_leads(ContactInquiry.objects.select_related('organization', 'assigned_to', 'replied_by'), request), request, pk=pk)
    if not inquiry.is_read:
        inquiry.is_read = True
        if inquiry.status == ContactInquiry.Status.NEW:
            inquiry.status = ContactInquiry.Status.READ
            inquiry.save(update_fields=['is_read', 'status', 'updated_at'])
        else:
            inquiry.save(update_fields=['is_read', 'updated_at'])

    staff_users = User.objects.filter(is_active=True, role__in=STAFF_ROLES)
    if inquiry.organization_id:
        staff_users = staff_users.filter(Q(organization_id=inquiry.organization_id) | Q(is_superuser=True) | Q(role=User.Role.SUPER_ADMIN))

    if request.method == 'POST':
        action = request.POST.get('action', '').strip()
        if action == 'update_inquiry':
            new_status = request.POST.get('status', inquiry.status).strip()
            if new_status in dict(ContactInquiry.Status.choices):
                inquiry.status = new_status
            assigned_id = parse_int(request.POST.get('assigned_to'))
            inquiry.assigned_to = staff_users.filter(pk=assigned_id).first() if assigned_id else None
            inquiry.internal_notes = request.POST.get('internal_notes', '').strip()
            inquiry.save()
            log_activity(request, ActivityLog.Action.UPDATE, 'website', f'Updated inquiry {inquiry.inquiry_reference} ({inquiry.get_status_display()})', obj=inquiry, organization=inquiry.organization)
            if inquiry.assigned_to_id and inquiry.assigned_to_id != request.user.pk:
                notify_user(
                    inquiry.assigned_to,
                    f"Inquiry Assigned: {inquiry.inquiry_reference}",
                    f"Inquiry '{inquiry.subject}' from {inquiry.name} was assigned to you.",
                    category=Notification.Category.SYSTEM,
                    link=f"/website-admin/inquiries/{inquiry.pk}/",
                    organization=inquiry.organization,
                    unique_key=f"inq:assign:{inquiry.pk}:{inquiry.assigned_to_id}",
                    send_email=True,
                )
            messages.success(request, f"Inquiry {inquiry.inquiry_reference} updated.")

        elif action == 'reply_email':
            reply_subject = request.POST.get('reply_subject', '').strip() or f"Re: {inquiry.subject} ({inquiry.inquiry_reference})"
            reply_message = request.POST.get('reply_message', '').strip()
            if not reply_message:
                messages.error(request, 'Reply message cannot be empty.')
            else:
                ok, err = send_email_reliable(
                    to_email=inquiry.email,
                    subject=reply_subject,
                    template_name='transactional_notification',
                    context={
                        'recipient_name': inquiry.name,
                        'title': reply_subject,
                        'message': reply_message,
                        'badge_text': f'Inquiry Reply ({inquiry.inquiry_reference})',
                        'organization_name': inquiry.organization.name if inquiry.organization else 'Smart-TMS Logistics',
                    },
                    organization=inquiry.organization,
                    category=Notification.Category.SYSTEM,
                    is_critical=False,
                )
                if ok:
                    inquiry.last_reply_subject = reply_subject
                    inquiry.last_reply_message = reply_message
                    inquiry.replied_by = request.user
                    inquiry.replied_at = timezone.now()
                    if inquiry.status in (ContactInquiry.Status.NEW, ContactInquiry.Status.READ, ContactInquiry.Status.ASSIGNED):
                        inquiry.status = ContactInquiry.Status.RESOLVED
                    inquiry.save()
                    log_activity(request, ActivityLog.Action.UPDATE, 'website', f'Replied via email to inquiry {inquiry.inquiry_reference}', obj=inquiry, organization=inquiry.organization)
                    messages.success(request, f"Email reply sent successfully to {inquiry.email}.")
                else:
                    messages.error(request, f"Email could not be delivered: {err}")

        return redirect('website:admin_inquiry_detail', pk=inquiry.pk)

    return render(request, 'website/admin/inquiry_detail.html', {
        'inquiry': inquiry,
        'status_choices': ContactInquiry.Status.choices,
        'staff_users': staff_users.order_by('username'),
    })


@role_required(User.Role.SUPER_ADMIN, User.Role.ADMIN)
def admin_content_hub(request):
    ensure_website_defaults() if not WebsiteService.objects.exists() else None
    active_tab = request.GET.get('tab', 'services').strip()

    if request.method == 'POST':
        item_type = request.POST.get('item_type', '').strip()
        action = request.POST.get('action', 'save').strip()
        item_id = parse_int(request.POST.get('item_id'))

        if item_type == 'service':
            active_tab = 'services'
            if action == 'delete' and item_id:
                get_object_or_404(WebsiteService, pk=item_id).delete()
                messages.success(request, 'Service deleted.')
            else:
                obj = get_object_or_404(WebsiteService, pk=item_id) if item_id else WebsiteService()
                title = request.POST.get('title', '').strip()
                short_desc = request.POST.get('short_description', '').strip()
                img = request.FILES.get('image')
                valid_img, img_err = validate_uploaded_file(img, allowed_extensions=ALLOWED_IMAGE_EXTENSIONS)
                if not title or not short_desc:
                    messages.error(request, 'Service title and short description are required.')
                elif not valid_img:
                    messages.error(request, img_err)
                else:
                    obj.title = title
                    if request.POST.get('slug', '').strip():
                        obj.slug = slugify(request.POST.get('slug', '').strip())[:160]
                    obj.icon_class = request.POST.get('icon_class', 'bi-truck').strip() or 'bi-truck'
                    obj.short_description = short_desc
                    obj.full_description = request.POST.get('full_description', '').strip()
                    obj.highlights = request.POST.get('highlights', '').strip()
                    vtype = request.POST.get('vehicle_type_hint', Vehicle.VehicleType.TRUCK)
                    if vtype in dict(Vehicle.VehicleType.choices):
                        obj.vehicle_type_hint = vtype
                    obj.display_order = parse_int(request.POST.get('display_order')) or 0
                    obj.is_featured = request.POST.get('is_featured') == 'on'
                    obj.is_active = request.POST.get('is_active') == 'on'
                    if img:
                        obj.image = img
                    obj.save()
                    messages.success(request, f'Service "{obj.title}" saved.')

        elif item_type == 'fleet':
            active_tab = 'fleet'
            if action == 'delete' and item_id:
                get_object_or_404(WebsiteFleetCategory, pk=item_id).delete()
                messages.success(request, 'Fleet category deleted.')
            else:
                obj = get_object_or_404(WebsiteFleetCategory, pk=item_id) if item_id else WebsiteFleetCategory()
                title = request.POST.get('title', '').strip()
                cap = request.POST.get('capacity_range', '').strip()
                cargo = request.POST.get('suitable_cargo', '').strip()
                desc = request.POST.get('description', '').strip()
                img = request.FILES.get('image')
                valid_img, img_err = validate_uploaded_file(img, allowed_extensions=ALLOWED_IMAGE_EXTENSIONS)
                if not title or not cap or not cargo or not desc:
                    messages.error(request, 'Title, capacity range, suitable cargo, and description are required.')
                elif not valid_img:
                    messages.error(request, img_err)
                else:
                    obj.title = title
                    vtype = request.POST.get('vehicle_type', Vehicle.VehicleType.TRUCK)
                    if vtype in dict(Vehicle.VehicleType.choices):
                        obj.vehicle_type = vtype
                    obj.capacity_range = cap
                    obj.dimensions_info = request.POST.get('dimensions_info', '').strip()
                    obj.suitable_cargo = cargo
                    obj.description = desc
                    obj.display_order = parse_int(request.POST.get('display_order')) or 0
                    obj.is_active = request.POST.get('is_active') == 'on'
                    if img:
                        obj.image = img
                    obj.save()
                    messages.success(request, f'Fleet category "{obj.title}" saved.')

        elif item_type == 'faq':
            active_tab = 'faqs'
            if action == 'delete' and item_id:
                get_object_or_404(WebsiteFAQ, pk=item_id).delete()
                messages.success(request, 'FAQ deleted.')
            else:
                obj = get_object_or_404(WebsiteFAQ, pk=item_id) if item_id else WebsiteFAQ()
                q_txt = request.POST.get('question', '').strip()
                a_txt = request.POST.get('answer', '').strip()
                if not q_txt or not a_txt:
                    messages.error(request, 'FAQ question and answer are required.')
                else:
                    cat = request.POST.get('category', WebsiteFAQ.Category.GENERAL)
                    if cat in dict(WebsiteFAQ.Category.choices):
                        obj.category = cat
                    obj.question = q_txt
                    obj.answer = a_txt
                    obj.display_order = parse_int(request.POST.get('display_order')) or 0
                    obj.is_featured = request.POST.get('is_featured') == 'on'
                    obj.is_active = request.POST.get('is_active') == 'on'
                    obj.save()
                    messages.success(request, 'FAQ saved.')

        elif item_type == 'testimonial':
            active_tab = 'testimonials'
            if action == 'delete' and item_id:
                get_object_or_404(WebsiteTestimonial, pk=item_id).delete()
                messages.success(request, 'Testimonial deleted.')
            else:
                obj = get_object_or_404(WebsiteTestimonial, pk=item_id) if item_id else WebsiteTestimonial()
                cname = request.POST.get('client_name', '').strip()
                quote_txt = request.POST.get('quote', '').strip()
                if not cname or not quote_txt:
                    messages.error(request, 'Client name and quote text are required.')
                else:
                    obj.client_name = cname
                    obj.company_role = request.POST.get('company_role', '').strip() or 'Verified Client'
                    obj.quote = quote_txt
                    obj.rating = max(1, min(5, parse_int(request.POST.get('rating')) or 5))
                    obj.is_demo_sample = request.POST.get('is_demo_sample') == 'on'
                    obj.display_order = parse_int(request.POST.get('display_order')) or 0
                    obj.is_active = request.POST.get('is_active') == 'on'
                    obj.save()
                    messages.success(request, 'Testimonial saved.')

        elif item_type == 'blog':
            active_tab = 'blog'
            if action == 'delete' and item_id:
                get_object_or_404(WebsiteBlogPost, pk=item_id).delete()
                messages.success(request, 'Blog post deleted.')
            else:
                obj = get_object_or_404(WebsiteBlogPost, pk=item_id) if item_id else WebsiteBlogPost()
                title = request.POST.get('title', '').strip()
                excerpt = request.POST.get('excerpt', '').strip()
                content = request.POST.get('content', '').strip()
                img = request.FILES.get('featured_image')
                valid_img, img_err = validate_uploaded_file(img, allowed_extensions=ALLOWED_IMAGE_EXTENSIONS)
                if not title or not excerpt or not content:
                    messages.error(request, 'Post title, excerpt, and content are required.')
                elif not valid_img:
                    messages.error(request, img_err)
                else:
                    obj.title = title
                    if request.POST.get('slug', '').strip():
                        obj.slug = slugify(request.POST.get('slug', '').strip())[:200]
                    obj.category = request.POST.get('category', 'Logistics Insights').strip() or 'Logistics Insights'
                    obj.excerpt = excerpt[:360]
                    obj.content = content
                    obj.meta_title = request.POST.get('meta_title', '').strip()
                    obj.meta_description = request.POST.get('meta_description', '').strip()
                    status_val = request.POST.get('status', WebsiteBlogPost.Status.DRAFT)
                    if status_val in dict(WebsiteBlogPost.Status.choices):
                        obj.status = status_val
                    if not obj.author_id:
                        obj.author = request.user
                    if img:
                        obj.featured_image = img
                    obj.save()
                    messages.success(request, f'Blog post "{obj.title}" saved.')

        log_activity(request, ActivityLog.Action.UPDATE, 'website', f'Updated website CMS content ({item_type})')
        return redirect(f"{request.path}?tab={active_tab}")

    return render(request, 'website/admin/content_hub.html', {
        'active_tab': active_tab,
        'services': WebsiteService.objects.all(),
        'fleet_categories': WebsiteFleetCategory.objects.all(),
        'faqs': WebsiteFAQ.objects.all(),
        'testimonials': WebsiteTestimonial.objects.all(),
        'blog_posts': WebsiteBlogPost.objects.all(),
        'vehicle_types': Vehicle.VehicleType.choices,
        'faq_categories': WebsiteFAQ.Category.choices,
        'blog_statuses': WebsiteBlogPost.Status.choices,
    })


@role_required(User.Role.SUPER_ADMIN, User.Role.ADMIN)
def admin_website_settings(request):
    site = get_website_settings()
    organizations = Organization.objects.filter(is_active=True).order_by('name')
    if request.method == 'POST':
        uploads = {
            'logo': request.FILES.get('logo'),
            'favicon': request.FILES.get('favicon'),
            'hero_image': request.FILES.get('hero_image'),
            'about_image': request.FILES.get('about_image'),
        }
        for field_name, file_obj in uploads.items():
            valid, err = validate_uploaded_file(file_obj, allowed_extensions=ALLOWED_IMAGE_EXTENSIONS)
            if not valid:
                messages.error(request, f"{field_name.replace('_', ' ').title()}: {err}")
                return redirect('website:admin_settings')

        if request.user.is_super_admin:
            org_id = parse_int(request.POST.get('organization'))
            site.organization = Organization.objects.filter(pk=org_id, is_active=True).first() if org_id else None

        text_fields = [
            'company_name', 'tagline', 'hero_badge', 'hero_title', 'hero_subtitle', 'hero_cta_text',
            'cta_title', 'cta_subtitle', 'cta_button_text',
            'about_title', 'about_intro', 'about_mission', 'about_vision', 'about_values', 'about_safety_note',
            'why_choose_title', 'why_choose_intro',
            'stat_1_value', 'stat_1_label', 'stat_2_value', 'stat_2_label',
            'stat_3_value', 'stat_3_label', 'stat_4_value', 'stat_4_label',
            'contact_email', 'contact_phone', 'business_address', 'business_hours', 'whatsapp_number',
            'facebook_url', 'linkedin_url', 'twitter_url', 'instagram_url',
            'footer_about', 'footer_copyright',
            'privacy_policy_content', 'terms_conditions_content',
            'meta_title', 'meta_description', 'meta_keywords',
        ]
        social_fields = {'facebook_url', 'linkedin_url', 'twitter_url', 'instagram_url'}
        url_validator = URLValidator(schemes=['http', 'https'])
        for fname in text_fields:
            if fname in request.POST:
                val = request.POST.get(fname, '').strip()
                if fname in social_fields and val:
                    try:
                        url_validator(val)
                    except ValidationError:
                        messages.error(request, f"{fname.replace('_', ' ').title()} must be a valid http(s) URL.")
                        return redirect('website:admin_settings')
                setattr(site, fname, val)

        site.show_demo_metrics = request.POST.get('show_demo_metrics') == 'on'

        for coord_field in ('contact_lat', 'contact_lng'):
            raw_coord = request.POST.get(coord_field, '').strip()
            if raw_coord:
                try:
                    setattr(site, coord_field, Decimal(raw_coord))
                except InvalidOperation:
                    messages.error(request, f'Invalid coordinate value for {coord_field}.')
                    return redirect('website:admin_settings')
            else:
                setattr(site, coord_field, None)

        for field_name, file_obj in uploads.items():
            if file_obj:
                setattr(site, field_name, file_obj)

        site.updated_by = request.user
        site.save()
        log_activity(request, ActivityLog.Action.UPDATE, 'website', 'Updated public website settings & legal policies', obj=site)
        messages.success(request, 'Website settings saved successfully.')
        return redirect('website:admin_settings')

    return render(request, 'website/admin/settings.html', {
        'site': site,
        'organizations': organizations,
    })
