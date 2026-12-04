import uuid
from django.db import models
from django.contrib.auth.models import User
from django.utils.text import slugify
from apps.domains.models import Domain


class EnterpriseCompany(models.Model):
    reseller = models.ForeignKey(
        'resellers.ResellerAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='enterprise_companies',
    )
    name = models.CharField(max_length=200, unique=True)
    slug = models.SlugField(max_length=220, unique=True, blank=True)
    head_name = models.CharField(max_length=150, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=30, blank=True)
    tax_id = models.CharField(max_length=80, blank=True)
    website = models.CharField(max_length=200, blank=True)
    plan_tier = models.CharField(max_length=100, default='Starter (5 Cards Yearly)')
    card_quota = models.PositiveIntegerField(default=10)
    total_paid = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)
    billing_cycle = models.CharField(max_length=30, default='yearly')
    expires_at = models.DateTimeField(null=True, blank=True)
    last_notification_sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name_plural = 'Enterprise Companies'

    def __str__(self):
        return f"{self.name} ({self.card_quota} cards)"

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
            base_slug = self.slug
            counter = 1
            while EnterpriseCompany.objects.filter(slug=self.slug).exclude(pk=self.pk).exists():
                self.slug = f"{base_slug}-{counter}"
                counter += 1
        super().save(*args, **kwargs)

    @property
    def cards_used(self):
        return self.cards.count()

    @property
    def cards_remaining(self):
        return max(0, self.card_quota - self.cards_used)

    @property
    def usage_percentage(self):
        if self.card_quota == 0:
            return 100
        return min(100, int((self.cards_used / self.card_quota) * 100))

    @property
    def effective_expires_at(self):
        from datetime import timedelta
        if self.expires_at:
            return self.expires_at
        if self.created_at:
            return self.created_at + timedelta(days=365)
        return None

    @property
    def is_expired(self):
        from django.utils import timezone
        exp = self.effective_expires_at
        if not exp:
            return False
        return timezone.now() > exp

    @property
    def days_remaining(self):
        from django.utils import timezone
        exp = self.effective_expires_at
        if not exp:
            return 365
        diff = (exp - timezone.now()).total_seconds() / 86400
        return max(0, int(diff))

    @property
    def status_label(self):
        if self.is_expired:
            return 'Expired'
        days = self.days_remaining
        if days is not None and days <= 30:
            return 'Expiring Soon'
        return 'Active'


class BusinessCard(models.Model):
    card_id = models.CharField(max_length=64, unique=True, db_index=True, blank=True)
    slug = models.SlugField(max_length=120, unique=True, blank=True)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='cards')
    reseller = models.ForeignKey(
        'resellers.ResellerAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='cards',
    )
    enterprise_company = models.ForeignKey(EnterpriseCompany, on_delete=models.SET_NULL, null=True, blank=True, related_name='cards')
    domain = models.ForeignKey(Domain, on_delete=models.SET_NULL, null=True, blank=True, related_name='cards')

    # Basic business info
    business_name = models.CharField(max_length=150)
    owner_name = models.CharField(max_length=150, blank=True)
    tagline = models.CharField(max_length=255, blank=True)
    description = models.TextField(blank=True)
    services = models.TextField(blank=True, help_text="Comma-separated or bullet points of services offered")

    # Visual assets
    logo = models.ImageField(upload_to='cards/logos/', null=True, blank=True)
    banner_image = models.ImageField(upload_to='cards/banners/', null=True, blank=True)
    profile_image = models.ImageField(upload_to='cards/profiles/', null=True, blank=True)
    theme_color = models.CharField(max_length=20, default='#2563EB')

    # Direct contact actions
    phone = models.CharField(max_length=30, blank=True)
    email = models.EmailField(blank=True)
    whatsapp = models.CharField(max_length=30, blank=True)
    address = models.CharField(max_length=255, blank=True)
    google_maps_url = models.URLField(max_length=500, blank=True)
    existing_website = models.URLField(blank=True)

    # Social links structured as JSON
    social_links = models.JSONField(default=dict, blank=True, help_text="Dict of platform: url (linkedin, instagram, etc.)")

    # Drag & drop customizable layout order and section configurations
    layout_config = models.JSONField(default=dict, blank=True, help_text="Custom section order, capabilities, brands, tabs and theme")

    # Publishing and sharing
    is_published = models.BooleanField(default=False)
    views_count = models.PositiveIntegerField(default=0)
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.business_name} ({self.card_id})"

    @property
    def bio(self):
        return self.description

    @property
    def name(self):
        return self.owner_name or self.business_name

    def save(self, *args, **kwargs):
        if not self.card_id:
            self.card_id = f"CARD-{uuid.uuid4().hex[:8].upper()}"

        # Prefer owner_name (user name) for slug if available, falling back to business_name
        if not self.slug or self.slug.startswith('business-card'):
            name_for_slug = (self.owner_name or '').strip() or (self.business_name or '').strip() or "card"
            base_slug = slugify(name_for_slug) or "card"
            candidate = base_slug
            counter = 1
            while BusinessCard.objects.filter(slug=candidate).exclude(pk=self.pk).exists():
                candidate = f"{base_slug}-{counter}"
                counter += 1
            self.slug = candidate
        super().save(*args, **kwargs)

    @property
    def share_url(self):
        if hasattr(self, '_share_url_override') and self._share_url_override:
            return self._share_url_override
        from apps.frontend.views import get_card_subdomain_url
        if self.domain and self.domain.domain_type == 'custom':
            return f"https://{self.domain.domain_name}/"
        return get_card_subdomain_url(self.slug)

    @share_url.setter
    def share_url(self, value):
        self._share_url_override = value

    @property
    def subdomain_url(self):
        return self.share_url


class UserPlan(models.Model):
    """
    Tracks whether a user is on Personal or Enterprise card bundle plan and their allowed card quota.
    """
    PLAN_TYPES = [
        ('personal', 'Personal'),
        ('enterprise', 'Enterprise'),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='card_plan')
    reseller = models.ForeignKey(
        'resellers.ResellerAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='customer_plans',
    )
    enterprise_parent = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='enterprise_employees')
    plan_type = models.CharField(max_length=20, choices=PLAN_TYPES, default='personal')
    is_ceo = models.BooleanField(default=False)
    company_name = models.CharField(max_length=180, blank=True)
    company_head_name = models.CharField(max_length=150, blank=True)
    company_phone = models.CharField(max_length=30, blank=True)
    company_email = models.EmailField(blank=True)
    employee_role = models.CharField(max_length=120, blank=True)
    initial_password = models.CharField(max_length=128, blank=True)
    card_limit = models.PositiveIntegerField(default=0)
    nfc_card_limit = models.PositiveIntegerField(default=0)
    total_paid = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    # Yearly Subscription & Expiration tracking
    plan_name = models.CharField(max_length=120, default='Personal Digital (Yearly)')
    billing_cycle = models.CharField(max_length=30, default='yearly')
    expires_at = models.DateTimeField(null=True, blank=True)
    last_notification_sent_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.user.username} - {self.get_plan_type_display()} ({self.card_limit} cards)"

    @property
    def effective_expires_at(self):
        from datetime import timedelta
        if self.expires_at:
            return self.expires_at
        if self.created_at:
            return self.created_at + timedelta(days=365)
        return None

    @property
    def is_expired(self):
        from django.utils import timezone
        exp = self.effective_expires_at
        if not exp:
            return False
        return timezone.now() > exp

    @property
    def days_remaining(self):
        from django.utils import timezone
        exp = self.effective_expires_at
        if not exp:
            return 365
        diff = (exp - timezone.now()).total_seconds() / 86400
        return max(0, int(diff))

    @property
    def status_label(self):
        if self.is_expired:
            return 'Expired'
        days = self.days_remaining
        if days is not None and days <= 30:
            return 'Expiring Soon'
        return 'Active'


class Team(models.Model):
    name = models.CharField(max_length=100, unique=True)
    enterprise_company = models.ForeignKey(EnterpriseCompany, on_delete=models.SET_NULL, null=True, blank=True, related_name='teams')
    owner = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='owned_teams')
    members = models.ManyToManyField(User, related_name='teams', blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name

    @property
    def member_count(self):
        return self.members.count()


class CardLead(models.Model):
    STAGE_CHOICES = [
        ('new_lead', 'New Lead'),
        ('contacted', 'Contacted'),
        ('qualified', 'Qualified'),
        ('closed', 'Closed'),
    ]
    QUALIFICATION_CHOICES = [
        ('hot', 'HOT'),
        ('warm', 'WARM'),
        ('cold', 'COLD'),
    ]

    card = models.ForeignKey(BusinessCard, on_delete=models.CASCADE, related_name='leads', null=True, blank=True)
    name = models.CharField(max_length=150)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=30, blank=True)
    company = models.CharField(max_length=150, blank=True)
    title = models.CharField(max_length=150, blank=True)
    source = models.CharField(max_length=50, default='Lead')
    stage = models.CharField(max_length=20, choices=STAGE_CHOICES, default='new_lead')
    qualification = models.CharField(max_length=10, choices=QUALIFICATION_CHOICES, default='cold')
    message = models.TextField(blank=True)
    is_read = models.BooleanField(default=False)
    is_archived = models.BooleanField(default=False)
    is_spam = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.name} ({self.email or self.phone})"


class NFCTag(models.Model):
    MODE_CHOICES = [
        ('web_card', 'Web Card'),
        ('save_contact', 'Save Contact'),
        ('lead_generation', 'Lead Generation'),
        ('custom_url', 'Link to any URL'),
    ]

    card = models.ForeignKey(BusinessCard, on_delete=models.CASCADE, related_name='nfc_tags')
    unique_code = models.CharField(max_length=64, unique=True, db_index=True, blank=True)
    nfc_mode = models.CharField(max_length=25, choices=MODE_CHOICES, default='web_card')
    custom_url = models.URLField(max_length=500, blank=True)
    is_active = models.BooleanField(default=True)
    total_taps = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"NFC {self.unique_code} ({self.card.business_name})"

    def save(self, *args, **kwargs):
        if not self.unique_code:
            self.unique_code = f"W{uuid.uuid4().hex[:9].upper()}"
        super().save(*args, **kwargs)


class CompanySettings(models.Model):
    company_name = models.CharField(max_length=200, default='BrandNest Global Ventures')
    tax_id = models.CharField(max_length=80, blank=True)
    website = models.CharField(max_length=200, blank=True)
    total_employees = models.PositiveIntegerField(default=10)
    
    # Contact info
    contact_email = models.EmailField(blank=True, default='support@brandnest.io')
    contact_number = models.CharField(max_length=30, blank=True)
    whatsapp_number = models.CharField(max_length=30, blank=True)
    facebook_url = models.URLField(blank=True)
    instagram_url = models.URLField(blank=True)
    
    # NFC Notification Email
    nfc_order_notification_email = models.EmailField(
        blank=True,
        default='orders@brandnest.in',
        help_text="Email to receive automated notifications whenever a new NFC order is placed"
    )
    
    # Address
    address = models.TextField(blank=True)
    city = models.CharField(max_length=100, blank=True)
    state = models.CharField(max_length=100, blank=True)
    country = models.CharField(max_length=100, default='India')
    pincode = models.CharField(max_length=20, blank=True)
    
    # Branding
    logo = models.ImageField(upload_to='company/logos/', null=True, blank=True)
    primary_color = models.CharField(max_length=20, default='#10B981')
    
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = 'Company Settings'

    def __str__(self):
        return self.company_name


class WalletPassConfig(models.Model):
    card = models.OneToOneField(BusinessCard, on_delete=models.CASCADE, related_name='wallet_pass')
    color_preset = models.CharField(max_length=20, default='brand')
    custom_color = models.CharField(max_length=20, default='#1A1744')
    logo = models.ImageField(upload_to='cards/wallet_logos/', null=True, blank=True)
    banner = models.ImageField(upload_to='cards/wallet_banners/', null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Wallet Pass for {self.card.business_name}"


class CardAnalyticsEvent(models.Model):
    EVENT_TYPES = [
        ('view', 'Card View'),
        ('share_click', 'Clicks on Share Button'),
        ('main_action_click', 'Clicks on Main Action Button'),
        ('whatsapp_click', 'Clicks on WhatsApp Button'),
        ('contact_download', 'Contact Downloads'),
        ('contact_exchange', 'Contacts Exchanged'),
        ('lead_submit', 'Lead Generated'),
    ]

    card = models.ForeignKey(BusinessCard, on_delete=models.CASCADE, related_name='analytics_events')
    event_type = models.CharField(max_length=30, choices=EVENT_TYPES, db_index=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.card.business_name} - {self.event_type}"


class PlatformPricing(models.Model):
    """
    Centralized, Super Admin configurable pricing model for Personal & Enterprise
    business cards, physical NFC cards, and corporate bundles.
    """
    # Personal Plans
    personal_digital_price = models.PositiveIntegerField(default=999, help_text="Personal Smart Business Card Price (INR)")
    personal_nfc_price = models.PositiveIntegerField(default=999, help_text="Personal Digital + Physical NFC Card Bundle Price (INR)")

    # Enterprise Digital Bundles (Base rate ₹749 per user / card slot)
    enterprise_5_digital_price = models.PositiveIntegerField(default=3745, help_text="5 Cards Digital Bundle Price (INR)")
    enterprise_10_digital_price = models.PositiveIntegerField(default=7490, help_text="10 Cards Digital Bundle Price (INR)")
    enterprise_15_digital_price = models.PositiveIntegerField(default=11235, help_text="15 Cards Digital Bundle Price (INR)")

    # Enterprise Digital + Physical NFC Bundles
    enterprise_5_nfc_price = models.PositiveIntegerField(default=4999, help_text="5 Cards + 5 NFC Physical Bundle Price (INR)")
    enterprise_10_nfc_price = models.PositiveIntegerField(default=8999, help_text="10 Cards + 10 NFC Physical Bundle Price (INR)")
    enterprise_15_nfc_price = models.PositiveIntegerField(default=12999, help_text="15 Cards + 15 NFC Physical Bundle Price (INR)")

    # Enterprise Top-up per extra card
    enterprise_extra_card_price = models.PositiveIntegerField(default=749, help_text="Price per additional enterprise card slot (INR)")

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Platform Pricing'
        verbose_name_plural = 'Platform Pricing'

    def __str__(self):
        return f"Platform Pricing (Personal: ₹{self.personal_digital_price}/₹{self.personal_nfc_price})"

    @property
    def personal_nfc_upgrade_price(self):
        """
        Price difference to upgrade from Personal Digital Card to Physical NFC Hardware.
        """
        return max(0, self.personal_nfc_price - self.personal_digital_price)

    @classmethod
    def get_pricing(cls):
        obj, _ = cls.objects.get_or_create(id=1)
        return obj

    def get_enterprise_bundles(self):
        """
        Dynamically returns the list of ENTERPRISE_BUNDLES formatted with current database prices.
        """
        return [
            {
                'id': '5',
                'cards': 5,
                'nfc_cards': 0,
                'has_nfc': False,
                'price': self.enterprise_5_digital_price,
                'per_card': f"{int(round(float(self.enterprise_5_digital_price) / 5))}",
                'team_cards': 4,
                'title': '5 Business Cards',
                'badge': 'Starter',
                'billing_cycle': 'yearly',
                'meta': 'Includes your own card + 4 team member cards · Yearly Renewable',
            },
            {
                'id': '10',
                'cards': 10,
                'nfc_cards': 0,
                'has_nfc': False,
                'price': self.enterprise_10_digital_price,
                'per_card': f"{int(round(float(self.enterprise_10_digital_price) / 10))}",
                'team_cards': 9,
                'title': '10 Business Cards',
                'badge': 'Most Popular',
                'billing_cycle': 'yearly',
                'meta': 'Includes your own card + 9 team member cards · Yearly Renewable',
            },
            {
                'id': '15',
                'cards': 15,
                'nfc_cards': 0,
                'has_nfc': False,
                'price': self.enterprise_15_digital_price,
                'per_card': f"{int(round(float(self.enterprise_15_digital_price) / 15))}",
                'team_cards': 14,
                'title': '15 Business Cards',
                'badge': 'Best Value',
                'billing_cycle': 'yearly',
                'meta': 'Includes your own card + 14 team member cards · Yearly Renewable',
            },
            {
                'id': '5_nfc',
                'cards': 5,
                'nfc_cards': 5,
                'has_nfc': True,
                'price': self.enterprise_5_nfc_price,
                'per_card': f"{float(self.enterprise_5_nfc_price) / 5:.2f}",
                'team_cards': 4,
                'title': '5 Business Cards + 5 NFC Cards',
                'badge': '5 Cards + 5 NFC',
                'billing_cycle': 'yearly',
                'meta': 'Includes 5 Digital Cards + 5 Custom Smart NFC Cards with Free Express Delivery · Yearly Renewable',
            },
            {
                'id': '10_nfc',
                'cards': 10,
                'nfc_cards': 10,
                'has_nfc': True,
                'price': self.enterprise_10_nfc_price,
                'per_card': f"{float(self.enterprise_10_nfc_price) / 10:.2f}",
                'team_cards': 9,
                'title': '10 Business Cards + 10 NFC Cards',
                'badge': '10 Cards + 10 NFC',
                'billing_cycle': 'yearly',
                'meta': 'Includes 10 Digital Cards + 10 Custom Smart NFC Cards with Free Express Delivery · Yearly Renewable',
            },
            {
                'id': '15_nfc',
                'cards': 15,
                'nfc_cards': 15,
                'has_nfc': True,
                'price': self.enterprise_15_nfc_price,
                'per_card': f"{float(self.enterprise_15_nfc_price) / 15:.2f}",
                'team_cards': 14,
                'title': '15 Business Cards + 15 NFC Cards',
                'badge': '15 Cards + 15 NFC',
                'billing_cycle': 'yearly',
                'meta': 'Includes 15 Digital Cards + 15 Custom Smart NFC Cards with Free Express Delivery · Yearly Renewable',
            },
        ]


class SocialAuthAccount(models.Model):
    """
    Links external OAuth/OIDC provider identities (Google, Apple) to Django User accounts.
    Preserves stable provider subject IDs (`sub`) for Apple one-time name sharing and
    private relay emails, and prevents unsafe unverified email account takeover.
    """
    PROVIDER_CHOICES = [
        ('google', 'Google'),
        ('apple', 'Apple'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='social_accounts')
    provider = models.CharField(max_length=20, choices=PROVIDER_CHOICES, db_index=True)
    provider_user_id = models.CharField(max_length=255, db_index=True)
    email = models.EmailField(blank=True)
    email_verified = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('provider', 'provider_user_id')
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.provider}:{self.provider_user_id} -> {self.user.username}"

