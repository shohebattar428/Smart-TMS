import json
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from accounts.models import ActivityLog, User
from accounts.permissions import STAFF_ROLES
from accounts.utils import log_activity, parse_date_safe
from bookings.models import Booking
from trips.services import compute_gps_freshness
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
from .services import (
    check_public_rate_limit,
    compute_submission_fingerprint,
    ensure_website_defaults,
    get_client_ip,
    get_website_settings,
    is_valid_phone,
    resolve_default_organization,
    send_inquiry_acknowledgment_and_notify,
    send_quote_acknowledgment_and_notify,
)


def _public_base_context():
    site, _ = ensure_website_defaults() if not WebsiteService.objects.exists() else (get_website_settings(), None)
    featured_services = WebsiteService.objects.filter(is_active=True)[:6]
    return {
        'site': site,
        'footer_services': featured_services[:5],
    }


def home(request):
    site, _ = ensure_website_defaults() if not WebsiteService.objects.exists() else (get_website_settings(), None)
    services = WebsiteService.objects.filter(is_active=True, is_featured=True)[:6]
    fleet_categories = WebsiteFleetCategory.objects.filter(is_active=True)[:6]
    testimonials = WebsiteTestimonial.objects.filter(is_active=True)[:3]
    faqs = WebsiteFAQ.objects.filter(is_active=True, is_featured=True)[:5]
    recent_posts = WebsiteBlogPost.objects.filter(status=WebsiteBlogPost.Status.PUBLISHED)[:3]

    return render(request, 'website/home.html', {
        **_public_base_context(),
        'services': services,
        'fleet_categories': fleet_categories,
        'testimonials': testimonials,
        'faqs': faqs,
        'recent_posts': recent_posts,
        'page_title': site.meta_title or f"{site.company_name} | Enterprise Transport & Logistics",
        'meta_description': site.meta_description,
    })


def about(request):
    site, _ = ensure_website_defaults() if not WebsiteService.objects.exists() else (get_website_settings(), None)
    values = [v.strip() for v in (site.about_values or '').splitlines() if v.strip()]
    return render(request, 'website/about.html', {
        **_public_base_context(),
        'about_values': values,
        'page_title': f"About Us | {site.company_name}",
        'meta_description': site.about_intro[:260],
    })


def services_list(request):
    site = get_website_settings()
    if not WebsiteService.objects.exists():
        ensure_website_defaults()
    services = WebsiteService.objects.filter(is_active=True)
    return render(request, 'website/services.html', {
        **_public_base_context(),
        'services': services,
        'page_title': f"Transportation Services | {site.company_name}",
        'meta_description': 'Explore Full Truck Load (FTL), Part Truck Load (PTL), commercial goods transport, industrial haulage, and customized fleet logistics.',
    })


def service_detail(request, slug):
    site = get_website_settings()
    service = get_object_or_404(WebsiteService, slug=slug, is_active=True)
    other_services = WebsiteService.objects.filter(is_active=True).exclude(pk=service.pk)[:4]
    return render(request, 'website/service_detail.html', {
        **_public_base_context(),
        'service': service,
        'other_services': other_services,
        'page_title': f"{service.title} | {site.company_name}",
        'meta_description': service.short_description[:260],
    })


def fleet_list(request):
    site = get_website_settings()
    if not WebsiteFleetCategory.objects.exists():
        ensure_website_defaults()
    selected_type = request.GET.get('type', '').strip()
    categories = WebsiteFleetCategory.objects.filter(is_active=True)
    if selected_type:
        categories = categories.filter(vehicle_type=selected_type)
    return render(request, 'website/fleet.html', {
        **_public_base_context(),
        'categories': categories,
        'vehicle_types': Vehicle.VehicleType.choices,
        'selected_type': selected_type,
        'page_title': f"Our Fleet Capabilities | {site.company_name}",
        'meta_description': 'Browse public vehicle categories, payload capacities, and cargo suitability across our commercial transport fleet.',
    })


def why_choose_us(request):
    site = get_website_settings()
    return render(request, 'website/why_choose_us.html', {
        **_public_base_context(),
        'page_title': f"Why Choose Us | {site.company_name}",
        'meta_description': site.why_choose_intro[:260],
    })


def request_quote(request):
    site = get_website_settings()
    prefill_service = request.GET.get('service', '').strip()
    prefill_vtype = request.GET.get('vehicle_type', '').strip()
    valid_vtypes = {c[0] for c in Vehicle.VehicleType.choices}
    if prefill_vtype not in valid_vtypes:
        prefill_vtype = Vehicle.VehicleType.TRUCK

    initial = {
        'customer_name': '',
        'email': '',
        'phone': '',
        'company_name': '',
        'pickup_location': '',
        'delivery_location': '',
        'goods_description': prefill_service or '',
        'approximate_weight': '',
        'weight_unit': 'Tons',
        'vehicle_type_preference': prefill_vtype,
        'expected_pickup_date': (timezone.localdate() + timezone.timedelta(days=1)).isoformat(),
        'additional_requirements': '',
        'privacy_consent': False,
    }
    if request.user.is_authenticated:
        initial['customer_name'] = request.user.get_full_name() or request.user.username
        initial['email'] = request.user.email or ''
        initial['phone'] = request.user.phone or ''
        cust = getattr(request.user, 'customer_profile', None)
        if cust:
            initial['company_name'] = cust.name or ''
            if not initial['phone']:
                initial['phone'] = cust.mobile or ''

    created_quote = None
    if request.method == 'POST':
        # Spam honeypot protection
        if request.POST.get('website_url', '').strip():
            messages.error(request, 'Invalid form submission detected.')
            return render(request, 'website/request_quote.html', {
                **_public_base_context(),
                'form_data': initial,
                'vehicle_types': Vehicle.VehicleType.choices,
                'page_title': f"Request a Quote | {site.company_name}",
            })

        ip_addr = get_client_ip(request)
        rl_key = ip_addr or request.session.session_key or 'anon'
        allowed, rl_msg = check_public_rate_limit('quote', rl_key, max_requests=6, window_seconds=600)
        if not allowed:
            messages.error(request, rl_msg)
            return render(request, 'website/request_quote.html', {
                **_public_base_context(),
                'form_data': request.POST,
                'vehicle_types': Vehicle.VehicleType.choices,
                'page_title': f"Request a Quote | {site.company_name}",
            }, status=429)

        customer_name = request.POST.get('customer_name', '').strip()
        email = request.POST.get('email', '').strip().lower()
        phone = request.POST.get('phone', '').strip()
        company_name = request.POST.get('company_name', '').strip()
        pickup_location = request.POST.get('pickup_location', '').strip()
        delivery_location = request.POST.get('delivery_location', '').strip()
        goods_description = request.POST.get('goods_description', '').strip()
        raw_weight = request.POST.get('approximate_weight', '').strip()
        weight_unit = request.POST.get('weight_unit', 'Tons').strip()
        vehicle_type = request.POST.get('vehicle_type_preference', Vehicle.VehicleType.TRUCK).strip()
        raw_date = request.POST.get('expected_pickup_date', '').strip()
        additional_requirements = request.POST.get('additional_requirements', '').strip()
        privacy_consent = request.POST.get('privacy_consent') == 'on'

        form_data = {
            'customer_name': customer_name,
            'email': email,
            'phone': phone,
            'company_name': company_name,
            'pickup_location': pickup_location,
            'delivery_location': delivery_location,
            'goods_description': goods_description,
            'approximate_weight': raw_weight,
            'weight_unit': weight_unit if weight_unit in ('Tons', 'KG') else 'Tons',
            'vehicle_type_preference': vehicle_type if vehicle_type in valid_vtypes else Vehicle.VehicleType.TRUCK,
            'expected_pickup_date': raw_date,
            'additional_requirements': additional_requirements,
            'privacy_consent': privacy_consent,
        }

        errors = []
        if not customer_name or not email or not phone or not pickup_location or not delivery_location or not goods_description:
            errors.append('Please complete all required contact, route, and cargo fields.')
        try:
            validate_email(email)
        except ValidationError:
            errors.append('Please enter a valid email address.')
        if not is_valid_phone(phone):
            errors.append('Please enter a valid phone number (8 to 15 digits).')

        try:
            approx_weight = Decimal(raw_weight)
            if approx_weight <= Decimal('0'):
                errors.append('Approximate cargo weight must be greater than zero.')
        except (InvalidOperation, TypeError):
            approx_weight = None
            errors.append('Enter a valid numeric weight.')

        pickup_date = parse_date_safe(raw_date)
        if not pickup_date:
            errors.append('Please select a valid expected pickup date.')
        elif pickup_date < timezone.localdate():
            errors.append('Expected pickup date cannot be in the past.')

        if not privacy_consent:
            errors.append('You must accept the Privacy Policy before submitting a quote request.')

        if errors:
            for err in errors:
                messages.error(request, err)
            return render(request, 'website/request_quote.html', {
                **_public_base_context(),
                'form_data': form_data,
                'vehicle_types': Vehicle.VehicleType.choices,
                'page_title': f"Request a Quote | {site.company_name}",
            })

        fingerprint = compute_submission_fingerprint(
            email, pickup_location, delivery_location, goods_description, raw_weight, raw_date
        )
        five_mins_ago = timezone.now() - timezone.timedelta(minutes=5)
        duplicate = QuoteRequest.objects.filter(
            submission_fingerprint=fingerprint,
            created_at__gte=five_mins_ago,
        ).first()
        if duplicate:
            messages.info(
                request,
                f"Your identical quote request was already received (Reference: {duplicate.quote_reference}).",
            )
            created_quote = duplicate
        else:
            org = (
                request.user.organization
                if (request.user.is_authenticated and request.user.organization_id)
                else resolve_default_organization(site)
            )
            cust_profile = getattr(request.user, 'customer_profile', None) if request.user.is_authenticated else None
            created_quote = QuoteRequest.objects.create(
                organization=org,
                branch=getattr(cust_profile, 'branch', None) if cust_profile else None,
                user=request.user if request.user.is_authenticated else None,
                customer=cust_profile,
                customer_name=customer_name,
                email=email,
                phone=phone,
                company_name=company_name,
                pickup_location=pickup_location,
                delivery_location=delivery_location,
                goods_description=goods_description,
                approximate_weight=approx_weight,
                weight_unit=form_data['weight_unit'],
                vehicle_type_preference=form_data['vehicle_type_preference'],
                expected_pickup_date=pickup_date,
                additional_requirements=additional_requirements,
                privacy_consent=True,
                submission_fingerprint=fingerprint,
                status=QuoteRequest.Status.PENDING_REVIEW,
                ip_address=ip_addr,
            )
            log_activity(
                request,
                ActivityLog.Action.CREATE,
                'website',
                f'Submitted website quote request {created_quote.quote_reference}',
                obj=created_quote,
                organization=org,
                user=request.user if request.user.is_authenticated else None,
            )
            send_quote_acknowledgment_and_notify(created_quote)
            messages.success(
                request,
                f"Quote request {created_quote.quote_reference} submitted! It is now Pending Review by our dispatch team.",
            )

        return render(request, 'website/request_quote.html', {
            **_public_base_context(),
            'form_data': initial,
            'created_quote': created_quote,
            'vehicle_types': Vehicle.VehicleType.choices,
            'my_quotes': QuoteRequest.objects.filter(user=request.user)[:5] if request.user.is_authenticated else [],
            'page_title': f"Quote Submitted | {site.company_name}",
        })

    return render(request, 'website/request_quote.html', {
        **_public_base_context(),
        'form_data': initial,
        'vehicle_types': Vehicle.VehicleType.choices,
        'my_quotes': QuoteRequest.objects.filter(user=request.user)[:5] if request.user.is_authenticated else [],
        'page_title': f"Request a Quote | {site.company_name}",
        'meta_description': 'Submit route, cargo, weight, and vehicle type details to request a transportation quote.',
    })


def track_shipment(request):
    """IDOR-safe public shipment tracking reusing Booking tracking_token and trip telemetry."""
    site = get_website_settings()
    ref = (request.POST.get('token') or request.GET.get('token') or request.GET.get('ref') or '').strip()

    booking = None
    trips = []
    latest_log = None
    freshness = None
    gps_points = []
    error_message = ''
    can_view_telemetry = False

    if ref:
        ip_addr = get_client_ip(request)
        rl_key = ip_addr or request.session.session_key or 'anon'
        allowed, rl_msg = check_public_rate_limit('track_lookup', rl_key, max_requests=30, window_seconds=300)
        if not allowed:
            error_message = rl_msg
        elif len(ref) < 8:
            error_message = 'Invalid tracking reference. Please enter the full high-entropy Tracking Token provided on your shipment confirmation.'
        else:
            # Public visitors must use high-entropy tracking_token (anti-IDOR).
            booking = Booking.objects.select_related('organization').filter(tracking_token__iexact=ref).first()

            # Logged-in owning customer or authorized staff may also look up by Booking ID (strictly scoped!).
            if not booking and request.user.is_authenticated:
                if request.user.is_customer:
                    booking = Booking.objects.select_related('organization').filter(
                        booking_id__iexact=ref,
                        customer__user=request.user,
                    ).first()
                elif request.user.effective_role in STAFF_ROLES:
                    qs = Booking.objects.select_related('organization').filter(booking_id__iexact=ref)
                    if not request.user.is_super_admin:
                        qs = qs.filter(organization=request.user.organization)
                    booking = qs.first()

            if not booking:
                error_message = 'No matching shipment was found for that tracking token. Please verify the code from your dispatch confirmation.'
            else:
                # Re-use authorized GPS telemetry only if customer owns it, staff owns org, or valid tracking token was presented
                is_token_match = booking.tracking_token.lower() == ref.lower()
                if is_token_match:
                    can_view_telemetry = True
                elif request.user.is_authenticated:
                    if request.user.is_customer and getattr(booking.customer, 'user_id', None) == request.user.pk:
                        can_view_telemetry = True
                    elif request.user.effective_role in STAFF_ROLES and (
                        request.user.is_super_admin or booking.organization_id == request.user.organization_id
                    ):
                        can_view_telemetry = True

                trips = list(
                    booking.trips.prefetch_related('location_logs').order_by('-created_at')
                )
                if can_view_telemetry:
                    for t in trips:
                        logs = list(t.location_logs.order_by('-recorded_at')[:50])
                        if logs and not latest_log:
                            latest_log = logs[0]
                        for pt in reversed(logs):
                            gps_points.append({
                                'lat': float(pt.latitude),
                                'lng': float(pt.longitude),
                                'note': pt.location_note,
                                'recorded_at': pt.recorded_at.strftime('%Y-%m-%d %H:%M'),
                            })
                freshness = compute_gps_freshness(latest_log.recorded_at if latest_log else None)

    return render(request, 'website/track.html', {
        **_public_base_context(),
        'ref': ref,
        'booking': booking,
        'trips': trips,
        'latest_log': latest_log,
        'freshness': freshness,
        'can_view_telemetry': can_view_telemetry,
        'gps_points': gps_points,
        'gps_points_json': json.dumps(gps_points),
        'error_message': error_message,
        'page_title': f"Track Shipment | {site.company_name}",
        'meta_description': 'Track shipment dispatch milestones and permitted route updates using your Smart-TMS Tracking Token.',
    })


def contact(request):
    site = get_website_settings()
    initial = {'name': '', 'email': '', 'phone': '', 'subject': '', 'message': ''}
    if request.user.is_authenticated:
        initial['name'] = request.user.get_full_name() or request.user.username
        initial['email'] = request.user.email or ''
        initial['phone'] = request.user.phone or ''

    created_inquiry = None
    if request.method == 'POST':
        if request.POST.get('website_url', '').strip():
            messages.error(request, 'Invalid submission detected.')
            return render(request, 'website/contact.html', {
                **_public_base_context(),
                'form_data': initial,
                'page_title': f"Contact Us | {site.company_name}",
            })

        ip_addr = get_client_ip(request)
        rl_key = ip_addr or request.session.session_key or 'anon'
        allowed, rl_msg = check_public_rate_limit('contact', rl_key, max_requests=6, window_seconds=600)
        if not allowed:
            messages.error(request, rl_msg)
            return render(request, 'website/contact.html', {
                **_public_base_context(),
                'form_data': request.POST,
                'page_title': f"Contact Us | {site.company_name}",
            }, status=429)

        name = request.POST.get('name', '').strip()
        email = request.POST.get('email', '').strip().lower()
        phone = request.POST.get('phone', '').strip()
        subject = request.POST.get('subject', '').strip()
        message_text = request.POST.get('message', '').strip()

        form_data = {
            'name': name,
            'email': email,
            'phone': phone,
            'subject': subject,
            'message': message_text,
        }

        errors = []
        if not name or not email or not phone or not subject or not message_text:
            errors.append('All contact fields are required.')
        try:
            validate_email(email)
        except ValidationError:
            errors.append('Please enter a valid email address.')
        if not is_valid_phone(phone):
            errors.append('Please enter a valid phone number.')

        if errors:
            for err in errors:
                messages.error(request, err)
            return render(request, 'website/contact.html', {
                **_public_base_context(),
                'form_data': form_data,
                'page_title': f"Contact Us | {site.company_name}",
            })

        fingerprint = compute_submission_fingerprint(email, subject, message_text)
        five_mins_ago = timezone.now() - timezone.timedelta(minutes=5)
        duplicate = ContactInquiry.objects.filter(
            submission_fingerprint=fingerprint,
            created_at__gte=five_mins_ago,
        ).first()
        if duplicate:
            messages.info(request, f"Your inquiry was already received (Reference: {duplicate.inquiry_reference}).")
            created_inquiry = duplicate
        else:
            org = (
                request.user.organization
                if (request.user.is_authenticated and request.user.organization_id)
                else resolve_default_organization(site)
            )
            created_inquiry = ContactInquiry.objects.create(
                organization=org,
                name=name,
                email=email,
                phone=phone,
                subject=subject,
                message=message_text,
                submission_fingerprint=fingerprint,
                ip_address=ip_addr,
            )
            log_activity(
                request,
                ActivityLog.Action.CREATE,
                'website',
                f'Submitted website contact inquiry {created_inquiry.inquiry_reference}',
                obj=created_inquiry,
                organization=org,
                user=request.user if request.user.is_authenticated else None,
            )
            send_inquiry_acknowledgment_and_notify(created_inquiry)
            messages.success(
                request,
                f"Inquiry {created_inquiry.inquiry_reference} received! We have sent an acknowledgment to {email}.",
            )

        return render(request, 'website/contact.html', {
            **_public_base_context(),
            'form_data': initial,
            'created_inquiry': created_inquiry,
            'page_title': f"Inquiry Sent | {site.company_name}",
        })

    return render(request, 'website/contact.html', {
        **_public_base_context(),
        'form_data': initial,
        'page_title': f"Contact Us | {site.company_name}",
        'meta_description': 'Get in touch with Smart-TMS dispatch, billing, or enterprise transport operations.',
    })


def faqs(request):
    site = get_website_settings()
    if not WebsiteFAQ.objects.exists():
        ensure_website_defaults()
    q = request.GET.get('q', '').strip()
    cat = request.GET.get('category', '').strip()
    qs = WebsiteFAQ.objects.filter(is_active=True)
    if cat:
        qs = qs.filter(category=cat)
    if q:
        qs = qs.filter(Q(question__icontains=q) | Q(answer__icontains=q))
    return render(request, 'website/faqs.html', {
        **_public_base_context(),
        'faqs': qs,
        'categories': WebsiteFAQ.Category.choices,
        'selected_category': cat,
        'search_query': q,
        'page_title': f"Frequently Asked Questions | {site.company_name}",
        'meta_description': 'Answers about quote requests, shipment tracking tokens, GST invoices, vehicle types, and customer portal accounts.',
    })


def privacy_policy(request):
    site = get_website_settings()
    return render(request, 'website/legal.html', {
        **_public_base_context(),
        'heading': 'Privacy Policy',
        'subtitle': 'How Smart-TMS collects, isolates, and protects website and customer data.',
        'body_text': site.privacy_policy_content,
        'page_title': f"Privacy Policy | {site.company_name}",
        'meta_description': 'Read the Smart-TMS Privacy Policy covering quote submissions, contact inquiries, tracking, and security controls.',
    })


def terms_conditions(request):
    site = get_website_settings()
    return render(request, 'website/legal.html', {
        **_public_base_context(),
        'heading': 'Terms & Conditions',
        'subtitle': 'Guidelines governing website quotes, booking confirmations, and shipment visibility.',
        'body_text': site.terms_conditions_content,
        'page_title': f"Terms & Conditions | {site.company_name}",
        'meta_description': 'Review Smart-TMS website Terms and Conditions for freight quote requests and shipment tracking.',
    })


def blog_list(request):
    site = get_website_settings()
    if not WebsiteBlogPost.objects.exists():
        ensure_website_defaults()
    category = request.GET.get('category', '').strip()
    qs = WebsiteBlogPost.objects.filter(status=WebsiteBlogPost.Status.PUBLISHED)
    if category:
        qs = qs.filter(category__iexact=category)
    categories = (
        WebsiteBlogPost.objects.filter(status=WebsiteBlogPost.Status.PUBLISHED)
        .values_list('category', flat=True)
        .distinct()
    )
    paginator = Paginator(qs, 9)
    page_obj = paginator.get_page(request.GET.get('page'))
    return render(request, 'website/blog_list.html', {
        **_public_base_context(),
        'page_obj': page_obj,
        'categories': categories,
        'selected_category': category,
        'page_title': f"News & Logistics Insights | {site.company_name}",
        'meta_description': 'Guides and updates on FTL/PTL logistics, preventive fleet care, and secure shipment visibility.',
    })


def blog_detail(request, slug):
    site = get_website_settings()
    post = get_object_or_404(WebsiteBlogPost, slug=slug, status=WebsiteBlogPost.Status.PUBLISHED)
    related_posts = WebsiteBlogPost.objects.filter(status=WebsiteBlogPost.Status.PUBLISHED).exclude(pk=post.pk)[:3]
    return render(request, 'website/blog_detail.html', {
        **_public_base_context(),
        'post': post,
        'related_posts': related_posts,
        'page_title': post.meta_title or f"{post.title} | {site.company_name}",
        'meta_description': post.meta_description or post.excerpt,
    })


def sitemap_xml(request):
    """Generate clean XML sitemap of public SEO routes, active services, and published blog posts."""
    urls = [
        request.build_absolute_uri(reverse('website:home')),
        request.build_absolute_uri(reverse('website:about')),
        request.build_absolute_uri(reverse('website:services')),
        request.build_absolute_uri(reverse('website:fleet')),
        request.build_absolute_uri(reverse('website:why_choose_us')),
        request.build_absolute_uri(reverse('website:request_quote')),
        request.build_absolute_uri(reverse('website:track')),
        request.build_absolute_uri(reverse('website:contact')),
        request.build_absolute_uri(reverse('website:faqs')),
        request.build_absolute_uri(reverse('website:blog_list')),
        request.build_absolute_uri(reverse('website:privacy_policy')),
        request.build_absolute_uri(reverse('website:terms')),
    ]
    for s in WebsiteService.objects.filter(is_active=True):
        urls.append(request.build_absolute_uri(reverse('website:service_detail', args=[s.slug])))
    for p in WebsiteBlogPost.objects.filter(status=WebsiteBlogPost.Status.PUBLISHED):
        urls.append(request.build_absolute_uri(reverse('website:blog_detail', args=[p.slug])))

    xml_items = ''.join(f"<url><loc>{u}</loc></url>" for u in urls)
    xml_body = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{xml_items}</urlset>'
    return HttpResponse(xml_body, content_type='application/xml')


def robots_txt(request):
    sitemap_url = request.build_absolute_uri(reverse('website:sitemap'))
    lines = [
        'User-agent: *',
        'Disallow: /admin/',
        'Disallow: /website-admin/',
        'Disallow: /dashboard/',
        'Disallow: /accounts/',
        'Disallow: /bookings/',
        'Disallow: /trips/',
        'Disallow: /finance/',
        f'Sitemap: {sitemap_url}',
    ]
    return HttpResponse('\n'.join(lines), content_type='text/plain')
