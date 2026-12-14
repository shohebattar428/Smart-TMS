from decimal import Decimal
from django.db import models
from django.utils import timezone
from django.utils.text import slugify

from vehicles.models import Vehicle


def _generate_website_ref(model, field_name, prefix):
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


class WebsiteSettings(models.Model):
    """Configurable branding, hero copy, contact details, legal policies, and SEO defaults."""

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='website_settings',
        help_text='Default organization that receives public quote requests and inquiries.',
    )
    company_name = models.CharField(max_length=150, default='Smart-TMS Logistics')
    tagline = models.CharField(max_length=220, default='Enterprise Fleet Operations & Freight Intelligence')
    logo = models.ImageField(upload_to='website/branding/', blank=True, null=True)
    favicon = models.ImageField(upload_to='website/branding/', blank=True, null=True)

    # Hero & CTA
    hero_badge = models.CharField(max_length=100, default='Unified Commercial Fleet & Freight Platform')
    hero_title = models.CharField(
        max_length=220,
        default='Precision Freight Movement Across Every Mile',
    )
    hero_subtitle = models.TextField(
        default='Dependable FTL, PTL, and industrial logistics powered by structured dispatch, live telemetry visibility, and transparent customer communication.',
    )
    hero_cta_text = models.CharField(max_length=60, default='Request a Quote')
    hero_image = models.ImageField(upload_to='website/hero/', blank=True, null=True)

    cta_title = models.CharField(max_length=180, default='Ready to Move Your Next Shipment With Confidence?')
    cta_subtitle = models.TextField(
        default='Share your route, cargo specs, and schedule to receive a tailored commercial transport quote from our dispatch team.',
    )
    cta_button_text = models.CharField(max_length=60, default='Get a Transport Quote')

    # About & Why Choose Us
    about_title = models.CharField(max_length=180, default='Built for Safe, Predictable Commercial Transportation')
    about_intro = models.TextField(
        default='Smart-TMS brings together commercial fleet management, verified dispatch workflows, GST billing transparency, and real-time operational oversight.',
    )
    about_mission = models.TextField(
        default='Deliver freight safely, on schedule, and with full operational accountability from pickup scheduling through proof of delivery.',
    )
    about_vision = models.TextField(
        default='Set a clear standard for modern digital freight operations where shippers and dispatch teams work from a single source of truth.',
    )
    about_values = models.TextField(
        default='Safety Compliance\nTransparent Pricing\nPreventive Fleet Care\nAccountable Delivery Proof',
    )
    about_safety_note = models.TextField(
        default='Every dispatch follows pre-trip vehicle compliance checks, verified driver assignments, and documented delivery confirmation.',
    )
    about_image = models.ImageField(upload_to='website/about/', blank=True, null=True)

    why_choose_title = models.CharField(max_length=180, default='Operational Discipline Behind Every Delivery')
    why_choose_intro = models.TextField(
        default='Designed around real fleet workflows rather than generic promises—combining documented dispatch, customer portal visibility, and financial clarity.',
    )

    # Metrics / Showcase Numbers (honestly flag demo metrics if toggled on)
    show_demo_metrics = models.BooleanField(
        default=True,
        help_text='Display configurable demonstration metrics on the homepage clearly labeled as demo benchmarks.',
    )
    stat_1_value = models.CharField(max_length=40, default='24/7')
    stat_1_label = models.CharField(max_length=80, default='Shipment Visibility Portal')
    stat_2_value = models.CharField(max_length=40, default='6')
    stat_2_label = models.CharField(max_length=80, default='Fleet Vehicle Categories')
    stat_3_value = models.CharField(max_length=40, default='100%')
    stat_3_label = models.CharField(max_length=80, default='Verified POD & Billing Audit')
    stat_4_value = models.CharField(max_length=40, default='9')
    stat_4_label = models.CharField(max_length=80, default='Automated Service & Expiry Rules')

    # Contact & Social (leave blank unless configured; never fabricate real contact info)
    contact_email = models.EmailField(blank=True)
    contact_phone = models.CharField(max_length=30, blank=True)
    business_address = models.TextField(blank=True)
    business_hours = models.CharField(max_length=160, blank=True)
    whatsapp_number = models.CharField(max_length=25, blank=True, help_text='Digits with country code, e.g. 9198XXXXXXXX')
    contact_lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    contact_lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)

    facebook_url = models.URLField(blank=True)
    linkedin_url = models.URLField(blank=True)
    twitter_url = models.URLField(blank=True)
    instagram_url = models.URLField(blank=True)

    footer_about = models.TextField(
        default='Enterprise transport management, freight movement, and verified customer logistics portal.',
    )
    footer_copyright = models.CharField(
        max_length=160,
        default='Smart-TMS. All rights reserved.',
    )

    # Legal Policies (editable via Website Admin)
    privacy_policy_content = models.TextField(blank=True)
    terms_conditions_content = models.TextField(blank=True)

    # SEO Defaults
    meta_title = models.CharField(max_length=160, default='Smart-TMS | Commercial Transport & Freight Logistics')
    meta_description = models.CharField(
        max_length=300,
        default='Enterprise freight transportation, FTL/PTL logistics, quote requests, and secure shipment tracking powered by Smart-TMS.',
    )
    meta_keywords = models.CharField(
        max_length=300,
        default='transport management, freight logistics, FTL, PTL, shipment tracking, commercial fleet',
    )

    updated_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='website_settings_updates',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Website Settings'
        verbose_name_plural = 'Website Settings'

    def __str__(self):
        return self.company_name


class WebsiteService(models.Model):
    """Publicly showcased transportation & logistics service offerings."""

    title = models.CharField(max_length=150)
    slug = models.SlugField(max_length=170, unique=True)
    icon_class = models.CharField(max_length=60, default='bi-truck')
    short_description = models.TextField()
    full_description = models.TextField(blank=True)
    highlights = models.TextField(blank=True, help_text='One bullet point per line.')
    image = models.ImageField(upload_to='website/services/', blank=True, null=True)
    vehicle_type_hint = models.CharField(
        max_length=20,
        choices=Vehicle.VehicleType.choices,
        default=Vehicle.VehicleType.TRUCK,
    )
    display_order = models.PositiveIntegerField(default=0, db_index=True)
    is_featured = models.BooleanField(default=True, db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['display_order', 'title']

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.title)[:140] or 'service'
            slug = base
            counter = 1
            while WebsiteService.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f"{base}-{counter}"
                counter += 1
            self.slug = slug
        super().save(*args, **kwargs)

    @property
    def highlight_lines(self):
        return [line.strip() for line in (self.highlights or '').splitlines() if line.strip()]

    def __str__(self):
        return self.title


class WebsiteFleetCategory(models.Model):
    """Publicly approved vehicle category showcase (never exposes reg numbers or private fleet data)."""

    title = models.CharField(max_length=150)
    slug = models.SlugField(max_length=170, unique=True)
    vehicle_type = models.CharField(
        max_length=20,
        choices=Vehicle.VehicleType.choices,
        default=Vehicle.VehicleType.TRUCK,
        db_index=True,
    )
    capacity_range = models.CharField(max_length=80, help_text='e.g. 9 - 16 Tons')
    dimensions_info = models.CharField(max_length=120, blank=True, help_text='e.g. 20ft / 24ft Closed Body')
    suitable_cargo = models.CharField(max_length=255)
    description = models.TextField()
    image = models.ImageField(upload_to='website/fleet/', blank=True, null=True)
    display_order = models.PositiveIntegerField(default=0, db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['display_order', 'title']
        verbose_name_plural = 'Website Fleet Categories'

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.title)[:140] or 'fleet-category'
            slug = base
            counter = 1
            while WebsiteFleetCategory.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f"{base}-{counter}"
                counter += 1
            self.slug = slug
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.title} ({self.capacity_range})"


class WebsiteFAQ(models.Model):
    """Searchable and categorized public FAQs managed by staff."""

    class Category(models.TextChoices):
        BOOKING = 'booking', 'Booking & Quotes'
        TRACKING = 'tracking', 'Shipment Tracking'
        PRICING = 'pricing', 'Pricing & Billing'
        FLEET = 'fleet', 'Fleet & Cargo'
        SAFETY = 'safety', 'Safety & Compliance'
        GENERAL = 'general', 'General'

    category = models.CharField(max_length=20, choices=Category.choices, default=Category.GENERAL, db_index=True)
    question = models.CharField(max_length=255)
    answer = models.TextField()
    display_order = models.PositiveIntegerField(default=0, db_index=True)
    is_featured = models.BooleanField(default=True, db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['display_order', 'id']

    def __str__(self):
        return self.question


class WebsiteTestimonial(models.Model):
    """Configurable client testimonials (clearly tagged as Demo Sample unless verified)."""

    client_name = models.CharField(max_length=120)
    company_role = models.CharField(max_length=150)
    quote = models.TextField()
    rating = models.PositiveSmallIntegerField(default=5)
    is_demo_sample = models.BooleanField(default=True)
    display_order = models.PositiveIntegerField(default=0, db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['display_order', '-created_at']

    def __str__(self):
        return f"{self.client_name} ({self.company_role})"


class WebsiteBlogPost(models.Model):
    """SEO-ready logistics news, updates, and operational insights CMS."""

    class Status(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        PUBLISHED = 'published', 'Published'

    title = models.CharField(max_length=200)
    slug = models.SlugField(max_length=220, unique=True)
    category = models.CharField(max_length=80, default='Logistics Insights', db_index=True)
    excerpt = models.TextField(max_length=360)
    content = models.TextField()
    featured_image = models.ImageField(upload_to='website/blog/', blank=True, null=True)
    author = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='website_blog_posts',
    )
    meta_title = models.CharField(max_length=160, blank=True)
    meta_description = models.CharField(max_length=300, blank=True)
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.DRAFT, db_index=True)
    published_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-published_at', '-created_at']

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.title)[:180] or 'post'
            slug = base
            counter = 1
            while WebsiteBlogPost.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f"{base}-{counter}"
                counter += 1
            self.slug = slug
        if self.status == self.Status.PUBLISHED and not self.published_at:
            self.published_at = timezone.now()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.title


class QuoteRequest(models.Model):
    """Public or portal-submitted transportation quote request awaiting staff review."""

    class Status(models.TextChoices):
        PENDING_REVIEW = 'pending_review', 'Pending Review'
        UNDER_REVIEW = 'under_review', 'Under Review'
        QUOTED = 'quoted', 'Quote Prepared'
        APPROVED = 'approved', 'Approved'
        REJECTED = 'rejected', 'Rejected'
        CONVERTED = 'converted', 'Converted to Booking'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='quote_requests',
    )
    branch = models.ForeignKey(
        'organizations.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='quote_requests',
    )
    quote_reference = models.CharField(max_length=30, unique=True, editable=False, db_index=True)
    user = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='quote_requests',
    )
    customer = models.ForeignKey(
        'customers.Customer',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='quote_requests',
    )
    customer_name = models.CharField(max_length=150)
    email = models.EmailField(db_index=True)
    phone = models.CharField(max_length=25)
    company_name = models.CharField(max_length=180, blank=True)
    pickup_location = models.TextField()
    delivery_location = models.TextField()
    goods_description = models.CharField(max_length=255)
    approximate_weight = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    weight_unit = models.CharField(max_length=10, choices=[('Tons', 'Tons'), ('KG', 'KG')], default='Tons')
    vehicle_type_preference = models.CharField(
        max_length=20,
        choices=Vehicle.VehicleType.choices,
        default=Vehicle.VehicleType.TRUCK,
    )
    expected_pickup_date = models.DateField(db_index=True)
    additional_requirements = models.TextField(blank=True)
    privacy_consent = models.BooleanField(default=False)
    submission_fingerprint = models.CharField(max_length=64, blank=True, db_index=True)

    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING_REVIEW,
        db_index=True,
    )
    proposed_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    quote_notes = models.TextField(blank=True)
    internal_notes = models.TextField(blank=True)
    assigned_to = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_quote_requests',
    )
    converted_booking = models.OneToOneField(
        'bookings.Booking',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='source_quote_request',
    )
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['organization', 'status', 'created_at']),
        ]

    def save(self, *args, **kwargs):
        if not self.quote_reference:
            self.quote_reference = _generate_website_ref(QuoteRequest, 'quote_reference', 'QT')
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.quote_reference} - {self.customer_name}"


class ContactInquiry(models.Model):
    """Public contact form inquiry tracked through read, assignment, reply, and resolution."""

    class Status(models.TextChoices):
        NEW = 'new', 'New'
        READ = 'read', 'Read'
        ASSIGNED = 'assigned', 'Assigned'
        RESOLVED = 'resolved', 'Resolved'
        ARCHIVED = 'archived', 'Archived'

    organization = models.ForeignKey(
        'organizations.Organization',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='contact_inquiries',
    )
    branch = models.ForeignKey(
        'organizations.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='contact_inquiries',
    )
    inquiry_reference = models.CharField(max_length=30, unique=True, editable=False, db_index=True)
    name = models.CharField(max_length=150)
    email = models.EmailField(db_index=True)
    phone = models.CharField(max_length=25)
    subject = models.CharField(max_length=200)
    message = models.TextField()

    status = models.CharField(max_length=20, choices=Status.choices, default=Status.NEW, db_index=True)
    is_read = models.BooleanField(default=False, db_index=True)
    assigned_to = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_inquiries',
    )
    internal_notes = models.TextField(blank=True)
    last_reply_subject = models.CharField(max_length=200, blank=True)
    last_reply_message = models.TextField(blank=True)
    replied_by = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='replied_inquiries',
    )
    replied_at = models.DateTimeField(null=True, blank=True)
    submission_fingerprint = models.CharField(max_length=64, blank=True, db_index=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name_plural = 'Contact Inquiries'
        indexes = [
            models.Index(fields=['organization', 'status', 'is_read']),
        ]

    def save(self, *args, **kwargs):
        if not self.inquiry_reference:
            self.inquiry_reference = _generate_website_ref(ContactInquiry, 'inquiry_reference', 'INQ')
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.inquiry_reference} - {self.subject}"
