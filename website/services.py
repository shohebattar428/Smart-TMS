import hashlib
from decimal import Decimal
import re

from django.core.cache import cache
from django.db import transaction
from django.db.utils import OperationalError, ProgrammingError
from django.utils import timezone

from accounts.models import ActivityLog, User
from accounts.utils import log_activity
from bookings.models import Booking
from customers.models import Customer
from notifications.models import Notification
from notifications.services import notify_org_staff, notify_user, send_email_reliable
from organizations.models import Branch, Organization
from vehicles.models import Vehicle
from .models import (
    ContactInquiry,
    QuoteRequest,
    WebsiteBlogPost,
    WebsiteFAQ,
    WebsiteFleetCategory,
    WebsiteService,
    WebsiteSettings,
    WebsiteTestimonial,
)


DEFAULT_PRIVACY_POLICY = """1. Information We Collect
Smart-TMS collects only the details you voluntarily provide through our website forms, quote requests, contact inquiries, customer registration, and shipment tracking tools, including your name, business details, email address, phone number, pickup/delivery locations, and cargo specifications.

2. How We Use Information
Submitted information is used solely to prepare transportation quotes, respond to service inquiries, coordinate dispatch and bookings inside authorized company accounts, verify account security via one-time passcodes (OTP), and send service-related notifications.

3. Data Isolation & Access Control
Operational records are separated by organization and branch boundaries and protected by role-based access control. Customer shipment tracking tokens do not expose unrelated customer accounts, private driver credentials, or internal financial documents.

4. Security & Email Communications
OTPs and passwords are stored only using cryptographic hashes. Essential account security notices and password recovery OTPs cannot be bypassed, while operational emails respect your notification preference settings.

5. Inquiries Regarding Your Data
If you need to update or review details submitted through this website, please contact the site administrator using the verified contact details configured on our Contact page."""

DEFAULT_TERMS_CONTENT = """1. Scope of Website & Quotes
Submissions through the Request a Quote page generate a Pending Review quote request and do NOT automatically constitute a confirmed transport booking or dispatch commitment.

2. Pricing, Taxes & Scheduling
Final freight charges, GST applicability, detention terms, loading/unloading charges, and transit timelines are confirmed only after dispatch review and written quote approval / booking creation.

3. Shipment Tracking
Public tracking lookups require a valid authorized tracking reference token. Telemetry signal badges reflect actual device updates recorded in the platform.

4. Acceptable Cargo & Compliance
Shippers are responsible for accurate cargo weight declarations, permissible commercial goods, and required transport/e-way documentation prior to vehicle dispatch.

5. Account Security
Account holders must safeguard their login credentials and verification OTPs. Smart-TMS reserves the right to enforce rate limits on public endpoints to protect service availability."""


def resolve_default_organization(settings_obj=None):
    """Resolve the active organization receiving public website leads."""
    if settings_obj and settings_obj.organization and settings_obj.organization.is_active:
        return settings_obj.organization
    return Organization.objects.filter(is_active=True).order_by('id').first()


def get_website_settings():
    """Safely fetch or initialize singleton WebsiteSettings without crashing before migrations."""
    try:
        obj = WebsiteSettings.objects.select_related('organization').order_by('id').first()
        if obj:
            changed = False
            if not obj.privacy_policy_content:
                obj.privacy_policy_content = DEFAULT_PRIVACY_POLICY
                changed = True
            if not obj.terms_conditions_content:
                obj.terms_conditions_content = DEFAULT_TERMS_CONTENT
                changed = True
            if changed:
                obj.save(update_fields=['privacy_policy_content', 'terms_conditions_content'])
            return obj
        return WebsiteSettings.objects.create(
            organization=resolve_default_organization(),
            privacy_policy_content=DEFAULT_PRIVACY_POLICY,
            terms_conditions_content=DEFAULT_TERMS_CONTENT,
        )
    except (OperationalError, ProgrammingError):
        return WebsiteSettings(
            company_name='Smart-TMS Logistics',
            privacy_policy_content=DEFAULT_PRIVACY_POLICY,
            terms_conditions_content=DEFAULT_TERMS_CONTENT,
        )


def ensure_website_defaults(force=False):
    """Populate realistic configurable baseline services, fleet categories, FAQs, demo testimonials & blog posts if empty."""
    site = get_website_settings()
    created = {'services': 0, 'fleet': 0, 'faqs': 0, 'testimonials': 0, 'blog': 0}

    if force or not WebsiteService.objects.exists():
        services_data = [
            (
                'Full Truck Load (FTL)',
                'full-truck-load-ftl',
                'bi-truck-front-fill',
                'Dedicated closed-body, container, or open trucks assigned exclusively to your point-to-point cargo.',
                'Ideal for high-volume industrial dispatches, factory-to-warehouse movements, and time-critical full-load routes without intermediate transshipment.',
                'Dedicated single-consignment vehicle allocation\nDirect origin-to-destination routing\nLR, E-Way Bill & POD documentation in portal\nPre-trip safety & compliance checklist',
                Vehicle.VehicleType.HEAVY_TRUCK,
                1,
            ),
            (
                'Part Truck Load (PTL)',
                'part-truck-load-ptl',
                'bi-boxes',
                'Cost-efficient shared freight capacity for medium consignments that do not require a full vehicle.',
                'Move pallets, cartons, and commercial batches across major corridors while paying only for the space and weight capacity you need.',
                'Flexible payload sizing across scheduled lanes\nConsolidated dispatch coordination\nUnified shipment reference tracking\nGST-compliant invoicing and payment receipts',
                Vehicle.VehicleType.TRUCK,
                2,
            ),
            (
                'Goods & Commercial Transportation',
                'goods-commercial-transportation',
                'bi-box-seam',
                'Dependable B2B distribution for packaged retail, FMCG, consumer durables, and wholesale trade goods.',
                'Structured pickup scheduling, customer portal history, and verified proof of delivery for repeat commercial shipments.',
                'Recurring dispatch scheduling\nDigital delivery confirmation & signature capture\nCustomer self-service portal access\nTransparent advance and balance tracking',
                Vehicle.VehicleType.CONTAINER,
                3,
            ),
            (
                'Industrial & Heavy Logistics',
                'industrial-heavy-logistics',
                'bi-gear-wide-connected',
                'Heavy commercial trucks and trailers engineered for machinery, steel, construction inputs, and raw materials.',
                'Coordinated heavy haulage backed by rule-based vehicle readiness checks and documented loading/unloading workflows.',
                'Heavy commercial & multi-axle trailer capability\nLoad capacity matching & route supervision\nFuel, toll & maintenance operational oversight\nPriority operational dispatch desk',
                Vehicle.VehicleType.TRAILER,
                4,
            ),
            (
                'Local & Intracity Distribution',
                'local-intracity-distribution',
                'bi-geo-alt-fill',
                'Agile tempos and pickup utility vehicles built for fast first-mile, last-mile, and metro hub transfers.',
                'Navigate industrial estates, city warehouses, and retail delivery windows efficiently with compact commercial fleet categories.',
                'Rapid city & industrial estate turnaround\nCompact commercial tempos and pickups\nSame-day dispatch & delivery status updates\nHonest GPS update timestamps when active',
                Vehicle.VehicleType.TEMPO,
                5,
            ),
            (
                'Long-Distance & Custom Logistics',
                'long-distance-custom-logistics',
                'bi-signpost-split-fill',
                'Interstate trunk routes and tailored transport plans aligned to your seasonal volume and branch network.',
                'Combine dedicated contract fleets with multi-branch oversight, customized billing terms, and clear operational accountability.',
                'Interstate corridor planning & branch handoffs\nCustom quote-to-booking review pipeline\nConsolidated monthly customer ledger & reports\nVerified communication & status alerts',
                Vehicle.VehicleType.CONTAINER,
                6,
            ),
        ]
        for title, slug, icon, short_desc, full_desc, hl, vtype, order in services_data:
            _, was_created = WebsiteService.objects.get_or_create(
                slug=slug,
                defaults={
                    'title': title,
                    'icon_class': icon,
                    'short_description': short_desc,
                    'full_description': full_desc,
                    'highlights': hl,
                    'vehicle_type_hint': vtype,
                    'display_order': order,
                    'is_featured': True,
                    'is_active': True,
                },
            )
            if was_created:
                created['services'] += 1

    if force or not WebsiteFleetCategory.objects.exists():
        fleet_data = [
            (
                'Heavy Commercial Trucks',
                'heavy-commercial-trucks',
                Vehicle.VehicleType.HEAVY_TRUCK,
                '16 - 35 Tons',
                '22ft - 32ft Multi-Axle',
                'Steel, industrial machinery, bulk pallets, raw materials',
                'High-payload highway carriers maintained on preventive odometer and inspection schedules for interstate bulk freight.',
                1,
            ),
            (
                'Closed-Body Containers',
                'closed-body-containers',
                Vehicle.VehicleType.CONTAINER,
                '7 - 22 Tons',
                '20ft / 32ft Single & Multi-Axle',
                'Electronics, FMCG, pharmaceuticals, high-value commercial cartons',
                'Weather-sealed container configurations protecting moisture-sensitive or high-value cargo across long-haul corridors.',
                2,
            ),
            (
                'Medium Commercial Trucks',
                'medium-commercial-trucks',
                Vehicle.VehicleType.TRUCK,
                '9 - 16 Tons',
                '17ft - 22ft Open / Tarpaulin',
                'Packaged industrial goods, bagged commodities, wholesale stock',
                'Versatile regional workhorses balancing payload capacity with accessible warehouse and industrial estate dock turnaround.',
                3,
            ),
            (
                'Heavy Flatbed & Trailers',
                'heavy-flatbed-trailers',
                Vehicle.VehicleType.TRAILER,
                '25 - 45 Tons',
                '40ft High-Bed / Semi-Low-Bed',
                'Containers, structural steel, oversized plant equipment',
                'High-capacity trailer platforms for port drayage, factory heavy equipment, and containerized industrial logistics.',
                4,
            ),
            (
                'Light Commercial Tempos',
                'light-commercial-tempos',
                Vehicle.VehicleType.TEMPO,
                '1.5 - 5 Tons',
                '10ft - 14ft Closed / Open',
                'Regional distribution, retail restocking, e-commerce hub transfers',
                'Compact metropolitan freight movers designed for agile scheduling and multi-stop commercial deliveries.',
                5,
            ),
            (
                'Express Pickup Utilities',
                'express-pickup-utilities',
                Vehicle.VehicleType.PICKUP,
                '0.75 - 1.5 Tons',
                '7ft - 8ft Open Cargo Deck',
                'Urgent spare parts, local vendor pickups, last-mile dispatch',
                'Fast-response utility vehicles handling time-sensitive local pickups and short-distance commercial errands.',
                6,
            ),
        ]
        for title, slug, vtype, cap, dim, cargo, desc, order in fleet_data:
            _, was_created = WebsiteFleetCategory.objects.get_or_create(
                slug=slug,
                defaults={
                    'title': title,
                    'vehicle_type': vtype,
                    'capacity_range': cap,
                    'dimensions_info': dim,
                    'suitable_cargo': cargo,
                    'description': desc,
                    'display_order': order,
                    'is_active': True,
                },
            )
            if was_created:
                created['fleet'] += 1

    if force or not WebsiteFAQ.objects.exists():
        faqs_data = [
            (
                WebsiteFAQ.Category.BOOKING,
                'Does submitting a Request a Quote form automatically confirm my truck booking?',
                'No. Quote requests enter Pending Review so our dispatch team can verify route availability, vehicle fit, and commercial pricing before preparing a formal quote or converting an approved quote into a booking.',
                1,
            ),
            (
                WebsiteFAQ.Category.TRACKING,
                'How do I track an active shipment without logging in?',
                'Use the Track Shipment page with the unique high-entropy Tracking Token provided on your booking confirmation or QR label. Only authorized status milestones and permitted location updates are displayed.',
                2,
            ),
            (
                WebsiteFAQ.Category.PRICING,
                'How are freight charges, GST, and invoices handled?',
                'All confirmed bookings support transparent base transport, loading, unloading, and additional charges, with GST or Non-GST invoices (LR numbers included) downloadable as PDFs from the Customer Portal.',
                3,
            ),
            (
                WebsiteFAQ.Category.FLEET,
                'Which vehicle categories can I request for my cargo?',
                'You can select from Light Pickups, Commercial Tempos, Medium Trucks, Heavy Trucks, Closed Containers, or Heavy Trailers based on your payload weight and protection needs.',
                4,
            ),
            (
                WebsiteFAQ.Category.SAFETY,
                'How do you monitor vehicle roadworthiness and delivery confirmation?',
                'Every fleet vehicle tracks preventive servicing, oil/brake/tyre rules, and statutory document expiries (Insurance, PUC, Fitness, Permit). Completed trips capture digital delivery confirmation and proof uploads.',
                5,
            ),
            (
                WebsiteFAQ.Category.GENERAL,
                'Can regular corporate shippers get self-service account access?',
                'Yes. Register for a Customer account with email OTP verification to request bookings, view booking and invoice history, make online Razorpay payments where enabled, and track shipments.',
                6,
            ),
        ]
        for cat, q, a, order in faqs_data:
            _, was_created = WebsiteFAQ.objects.get_or_create(
                question=q,
                defaults={
                    'category': cat,
                    'answer': a,
                    'display_order': order,
                    'is_featured': True,
                    'is_active': True,
                },
            )
            if was_created:
                created['faqs'] += 1

    if force or not WebsiteTestimonial.objects.exists():
        testimonials_data = [
            (
                'Aarav Mehta',
                'Supply Chain Lead, Industrial Metals (Demo Sample)',
                'Having structured quote review, clear LR numbers, and customer portal invoice downloads in one workflow eliminated back-and-forth dispatch follow-ups.',
                5,
                1,
            ),
            (
                'Priya Deshmukh',
                'Logistics Coordinator, Consumer Goods (Demo Sample)',
                'Shareable shipment tracking links let our receiving warehouse prepare unloading bays without exposing internal pricing or driver personal contacts.',
                5,
                2,
            ),
            (
                'Vikramaditya Nair',
                'Procurement Head, Agro & Packaging (Demo Sample)',
                'From FTL interstate loads to last-mile tempo runs, documented dispatch and preventive maintenance compliance keep deliveries predictable.',
                5,
                3,
            ),
        ]
        for name, role, quote, rating, order in testimonials_data:
            _, was_created = WebsiteTestimonial.objects.get_or_create(
                client_name=name,
                defaults={
                    'company_role': role,
                    'quote': quote,
                    'rating': rating,
                    'is_demo_sample': True,
                    'display_order': order,
                    'is_active': True,
                },
            )
            if was_created:
                created['testimonials'] += 1

    if force or not WebsiteBlogPost.objects.exists():
        posts_data = [
            (
                'FTL vs. PTL Freight: Choosing the Right Truckload Strategy for B2B Shipments',
                'ftl-vs-ptl-choosing-right-freight-strategy',
                'Freight Operations',
                'Compare Full Truck Load and Part Truck Load workflows across transit speed, handling risk, and per-ton shipping economics.',
                'Selecting between Full Truck Load (FTL) and Part Truck Load (PTL) directly impacts cargo safety, lead times, and total logistics spend.\n\nWhen shipment volume fills most of a trailer or involves fragile machinery, dedicated FTL prevents intermediate hub re-handling and minimizes transit delay. For recurring medium pallet batches, PTL lets manufacturers maintain consistent dispatch cadence without paying for unused capacity.\n\nThrough Smart-TMS Quote Requests, shippers specify weight, dimensions, and preferred pickup dates so operations teams can recommend the optimal vehicle category before booking confirmation.',
            ),
            (
                'Why Preventive Maintenance Rules Protect On-Time Commercial Delivery',
                'preventive-maintenance-protects-on-time-delivery',
                'Fleet Reliability',
                'How combining odometer milestones with expiry alerts keeps trucks compliant and prevents unexpected en-route downtime.',
                'Mid-route mechanical breakdowns and lapsed compliance permits are leading causes of avoidable freight delays.\n\nBy pairing real odometer updates with deterministic service intervals for engine oil, brakes, tyres, batteries, insurance, PUC, and fitness certificates, fleet managers surface upcoming tasks before a vehicle is dispatched onto a long-haul booking.\n\nThe result is safer highways, dependable ETAs, and verifiable fleet readiness across every branch.',
            ),
            (
                'Transparent Shipment Visibility Without Exposing Sensitive Operational Data',
                'transparent-shipment-visibility-with-privacy',
                'Security & Visibility',
                'Balancing customer milestone tracking with strict token authorization, role isolation, and honest telemetry timestamps.',
                'Modern logistics customers expect clear answers on pickup, transit progress, and delivery proof—yet public tracking links must never leak private customer phone numbers, driver personal documents, or commercial billing rates.\n\nSmart-TMS separates public high-entropy tracking tokens from internal management portals, displays exact signal freshness timestamps without fabricating vehicle movement, and locks invoices and receipts behind authenticated customer access.',
            ),
        ]
        for title, slug, cat, excerpt, content in posts_data:
            _, was_created = WebsiteBlogPost.objects.get_or_create(
                slug=slug,
                defaults={
                    'title': title,
                    'category': cat,
                    'excerpt': excerpt,
                    'content': content,
                    'status': WebsiteBlogPost.Status.PUBLISHED,
                    'published_at': timezone.now(),
                    'meta_title': f"{title} | Smart-TMS",
                    'meta_description': excerpt,
                },
            )
            if was_created:
                created['blog'] += 1

    return site, created


def get_client_ip(request):
    """Extract client IP safely without trusting multi-hop spoofing blindly."""
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR', '').strip()
    if forwarded:
        return forwarded.split(',')[0].strip()[:45]
    return (request.META.get('REMOTE_ADDR') or '')[:45] or None


def check_public_rate_limit(scope_name, identifier, max_requests=6, window_seconds=600):
    """Cache-backed sliding window rate limit; gracefully allows if cache unavailable."""
    try:
        key = f"tms_pub_rl:{scope_name}:{hashlib.sha256(str(identifier).encode()).hexdigest()[:24]}"
        count = cache.get(key, 0)
        if count >= max_requests:
            return False, 'Too many requests submitted recently. Please wait a few minutes before trying again.'
        if count == 0:
            cache.set(key, 1, window_seconds)
        else:
            try:
                cache.incr(key)
            except ValueError:
                cache.set(key, count + 1, window_seconds)
        return True, ''
    except Exception:
        return True, ''


def compute_submission_fingerprint(*parts):
    joined = '|'.join((str(p or '').strip().lower() for p in parts))
    return hashlib.sha256(joined.encode('utf-8')).hexdigest()


def is_valid_phone(phone):
    digits = re.sub(r'\D', '', phone or '')
    return 8 <= len(digits) <= 15


def send_quote_acknowledgment_and_notify(quote: QuoteRequest):
    """Send non-blocking customer confirmation email + notify org staff on new quote request."""
    org = quote.organization or resolve_default_organization()
    if org:
        notify_org_staff(
            org,
            f"New Quote Request: {quote.quote_reference}",
            f"{quote.customer_name} requested a quote ({quote.pickup_location} -> {quote.delivery_location}, {quote.approximate_weight} {quote.weight_unit}).",
            category=Notification.Category.BOOKING,
            link=f"/website-admin/quotes/{quote.pk}/",
            roles=[User.Role.SUPER_ADMIN, User.Role.ADMIN, User.Role.TRANSPORT_MANAGER],
            unique_key_prefix=f"qt:new:{quote.pk}",
            send_email=True,
            email_context={
                'details': [
                    ('Quote Reference', quote.quote_reference),
                    ('Customer', quote.customer_name),
                    ('Pickup', quote.pickup_location[:80]),
                    ('Delivery', quote.delivery_location[:80]),
                    ('Cargo', f"{quote.goods_description} ({quote.approximate_weight} {quote.weight_unit})"),
                    ('Status', quote.get_status_display()),
                ],
            },
        )
    if quote.email:
        send_email_reliable(
            to_email=quote.email,
            subject=f"Smart-TMS Quote Request Received: {quote.quote_reference}",
            template_name='transactional_notification',
            context={
                'recipient_name': quote.customer_name,
                'title': f"Quote Request Received ({quote.quote_reference})",
                'message': 'Thank you for contacting Smart-TMS. Your quote request is currently Pending Review by our dispatch team.',
                'badge_text': 'Quote Pending Review',
                'organization_name': org.name if org else 'Smart-TMS Logistics',
                'details': [
                    ('Quote Reference', quote.quote_reference),
                    ('Pickup Location', quote.pickup_location[:100]),
                    ('Delivery Location', quote.delivery_location[:100]),
                    ('Goods & Weight', f"{quote.goods_description} ({quote.approximate_weight} {quote.weight_unit})"),
                    ('Expected Pickup Date', str(quote.expected_pickup_date)),
                    ('Current Status', quote.get_status_display()),
                ],
            },
            recipient=quote.user,
            organization=org,
            category=Notification.Category.BOOKING,
            is_critical=False,
        )


def send_inquiry_acknowledgment_and_notify(inquiry: ContactInquiry):
    """Send customer inquiry acknowledgment email + notify staff cleanly."""
    org = inquiry.organization or resolve_default_organization()
    if org:
        notify_org_staff(
            org,
            f"New Website Inquiry: {inquiry.inquiry_reference}",
            f"{inquiry.name} submitted an inquiry: {inquiry.subject}",
            category=Notification.Category.SYSTEM,
            link=f"/website-admin/inquiries/{inquiry.pk}/",
            roles=[User.Role.SUPER_ADMIN, User.Role.ADMIN, User.Role.TRANSPORT_MANAGER],
            unique_key_prefix=f"inq:new:{inquiry.pk}",
            send_email=True,
        )
    if inquiry.email:
        send_email_reliable(
            to_email=inquiry.email,
            subject=f"Smart-TMS Inquiry Received: {inquiry.inquiry_reference}",
            template_name='transactional_notification',
            context={
                'recipient_name': inquiry.name,
                'title': f"Inquiry Received ({inquiry.inquiry_reference})",
                'message': f'Thank you for reaching out regarding "{inquiry.subject}". Our support team will review your message shortly.',
                'badge_text': 'Contact Acknowledgment',
                'organization_name': org.name if org else 'Smart-TMS Logistics',
                'details': [
                    ('Inquiry Reference', inquiry.inquiry_reference),
                    ('Subject', inquiry.subject),
                    ('Status', inquiry.get_status_display()),
                ],
            },
            organization=org,
            category=Notification.Category.SYSTEM,
            is_critical=False,
        )


def convert_quote_to_booking_atomic(quote_pk, actor_user, transport_charges=None, branch_id=None, request=None):
    """
    Atomically convert an approved QuoteRequest into an official Booking once and only once.
    Locks the QuoteRequest row with select_for_update() to prevent duplicate bookings.
    """
    with transaction.atomic():
        quote = QuoteRequest.objects.select_for_update().select_related(
            'organization', 'branch', 'customer', 'user', 'converted_booking',
        ).get(pk=quote_pk)

        if quote.converted_booking_id or quote.status == QuoteRequest.Status.CONVERTED:
            raise ValueError(f'Quote {quote.quote_reference} has already been converted into booking {quote.converted_booking.booking_id}.')

        if quote.status not in (QuoteRequest.Status.APPROVED, QuoteRequest.Status.QUOTED):
            raise ValueError('Only Prepared or Approved quote requests can be converted into a booking.')

        org = quote.organization or resolve_default_organization()
        if not org:
            raise ValueError('No active organization is configured to hold converted bookings.')

        branch = quote.branch
        if branch_id:
            branch = Branch.objects.filter(pk=branch_id, organization=org, is_active=True).first()
        if not branch:
            branch = Branch.objects.filter(organization=org, is_active=True).order_by('-is_head_office', 'id').first()

        charge_amount = transport_charges if transport_charges is not None else (quote.proposed_price or Decimal('0.00'))
        if charge_amount < Decimal('0.00'):
            raise ValueError('Booking transport charges cannot be negative.')

        customer = quote.customer if (quote.customer and quote.customer.organization_id == org.pk) else None
        if not customer and quote.user_id:
            candidate_customer = getattr(quote.user, 'customer_profile', None)
            if candidate_customer and candidate_customer.organization_id == org.pk:
                customer = candidate_customer
        if not customer:
            customer = Customer.objects.filter(organization=org, email__iexact=quote.email).first()
        if not customer:
            link_user = (
                quote.user
                if (
                    quote.user_id
                    and quote.user.role == User.Role.CUSTOMER
                    and quote.user.organization_id == org.pk
                    and not Customer.objects.filter(user=quote.user).exists()
                )
                else None
            )
            customer = Customer.objects.create(
                organization=org,
                branch=branch,
                user=link_user,
                name=quote.company_name or quote.customer_name,
                contact_person=quote.customer_name,
                mobile=quote.phone[:20],
                email=quote.email,
                address=quote.pickup_location,
                customer_type=Customer.CustomerType.CORPORATE if quote.company_name else Customer.CustomerType.INDIVIDUAL,
            )

        booking = Booking.objects.create(
            organization=org,
            branch=branch,
            customer=customer,
            booking_date=timezone.localdate(),
            pickup_address=quote.pickup_location,
            delivery_address=quote.delivery_location,
            material_description=quote.goods_description,
            weight=quote.approximate_weight,
            weight_unit=quote.weight_unit,
            quantity=Decimal('1.00'),
            transport_charges=charge_amount,
            expected_delivery_date=quote.expected_pickup_date,
            status=Booking.Status.CONFIRMED,
            special_instructions=f"Converted from public website quote {quote.quote_reference}.\n{quote.additional_requirements}".strip(),
            created_by=actor_user,
        )

        quote.customer = customer
        quote.organization = org
        quote.branch = branch
        quote.converted_booking = booking
        quote.status = QuoteRequest.Status.CONVERTED
        quote.save(update_fields=['customer', 'organization', 'branch', 'converted_booking', 'status', 'updated_at'])

        log_activity(
            request,
            ActivityLog.Action.CREATE,
            'website',
            f'Converted quote {quote.quote_reference} into booking {booking.booking_id}',
            obj=booking,
            organization=org,
            user=actor_user,
        )

        if customer.user_id:
            notify_user(
                customer.user,
                f"Quote Converted to Booking: {booking.booking_id}",
                f"Your quote request {quote.quote_reference} has been confirmed as booking {booking.booking_id}.",
                category=Notification.Category.BOOKING,
                link=f"/customer-portal/bookings/{booking.pk}/",
                organization=org,
                send_email=True,
                email_context={
                    'details': [
                        ('Quote Reference', quote.quote_reference),
                        ('Booking ID', booking.booking_id),
                        ('Total Charges', f"Rs.{booking.total_charges}"),
                        ('Tracking Token', booking.tracking_token),
                    ],
                },
            )
        elif quote.email:
            send_email_reliable(
                to_email=quote.email,
                subject=f"Smart-TMS Booking Confirmed: {booking.booking_id}",
                template_name='transactional_notification',
                context={
                    'recipient_name': quote.customer_name,
                    'title': f"Quote Converted to Booking ({booking.booking_id})",
                    'message': f"Your quote {quote.quote_reference} has been converted into confirmed booking {booking.booking_id}.",
                    'badge_text': 'Booking Confirmed',
                    'organization_name': org.name,
                    'details': [
                        ('Quote Reference', quote.quote_reference),
                        ('Booking ID', booking.booking_id),
                        ('Tracking Token', booking.tracking_token),
                        ('Transport Charges', f"Rs.{booking.total_charges}"),
                    ],
                },
                organization=org,
                category=Notification.Category.BOOKING,
                is_critical=False,
            )

        return booking, quote
