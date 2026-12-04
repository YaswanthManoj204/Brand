import secrets
from decimal import Decimal
from django.conf import settings
from django.contrib.auth.models import User
from django.db import models
from django.utils import timezone


class ResellerAccount(models.Model):
    """
    Represents an independent white-label reseller partner on the SmartB platform.
    """

    PUBLISHING_STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('pending_approval', 'Pending Approval'),
        ('under_review', 'Under Review'),
        ('approved', 'Approved'),
        ('live', 'Live'),
        ('rejected', 'Rejected'),
        ('suspended', 'Suspended'),
    ]

    DOMAIN_STATUS_CHOICES = [
        ('not_connected', 'Not Connected'),
        ('pending_verification', 'Pending Verification'),
        ('verified', 'Verified'),
        ('active', 'Active'),
        ('connection_issue', 'Connection Issue'),
    ]

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='reseller_account',
    )
    full_name = models.CharField(max_length=150)
    business_name = models.CharField(max_length=200)
    email = models.EmailField(unique=True, db_index=True)
    phone = models.CharField(max_length=30)

    # Publishing & Subdomain
    subdomain = models.SlugField(max_length=100, unique=True, null=True, blank=True)
    publishing_status = models.CharField(
        max_length=30,
        choices=PUBLISHING_STATUS_CHOICES,
        default='draft',
        db_index=True,
    )
    is_suspended = models.BooleanField(default=False, db_index=True)
    suspension_reason = models.TextField(blank=True)
    rejection_reason = models.TextField(blank=True)
    published_at = models.DateTimeField(null=True, blank=True)

    # White-Label Branding
    brand_name = models.CharField(max_length=200, blank=True)
    logo = models.ImageField(upload_to='resellers/logos/', null=True, blank=True)
    favicon = models.ImageField(upload_to='resellers/favicons/', null=True, blank=True)
    primary_color = models.CharField(max_length=20, default='#1EAA8A')
    secondary_color = models.CharField(max_length=20, default='#15254E')
    support_email = models.EmailField(blank=True)
    support_phone = models.CharField(max_length=30, blank=True)
    footer_text = models.CharField(max_length=255, blank=True)

    # Optional Custom Domain
    custom_domain = models.CharField(max_length=255, unique=True, null=True, blank=True)
    domain_status = models.CharField(
        max_length=30,
        choices=DOMAIN_STATUS_CHOICES,
        default='not_connected',
    )
    domain_verification_token = models.CharField(max_length=120, blank=True)
    domain_last_checked_at = models.DateTimeField(null=True, blank=True)
    domain_error_message = models.CharField(max_length=255, blank=True)

    # Prepaid Wallet Summary (ledger-backed in Phase 5)
    wallet_balance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Reseller Account'
        verbose_name_plural = 'Reseller Accounts'

    def __str__(self):
        return f"{self.business_name} ({self.email})"

    def save(self, *args, **kwargs):
        if not self.brand_name:
            self.brand_name = self.business_name
        if not self.support_email:
            self.support_email = self.email
        if not self.support_phone:
            self.support_phone = self.phone
        if not self.footer_text:
            self.footer_text = f"Powered by {self.business_name}"
        super().save(*args, **kwargs)

    @property
    def effective_brand_name(self):
        return (self.brand_name or self.business_name or 'SmartB Partner').strip()

    @property
    def is_operably_suspended(self):
        return bool(self.is_suspended or self.publishing_status == 'suspended' or not self.user.is_active)

    @property
    def is_website_live(self):
        return bool(self.publishing_status == 'live' and not self.is_operably_suspended)

    @property
    def primary_website_url(self):
        if self.custom_domain and self.domain_status == 'active':
            return f"https://{self.custom_domain}"
        if self.subdomain:
            base = getattr(settings, 'CARD_BASE_DOMAIN', '').strip() or 'smartb.com'
            return f"https://{self.subdomain}.{base}"
        return ''

    @property
    def publishing_status_badge(self):
        mapping = {
            'draft': 'secondary',
            'pending_approval': 'warning',
            'under_review': 'info',
            'approved': 'primary',
            'live': 'success',
            'rejected': 'danger',
            'suspended': 'dark',
        }
        return mapping.get(self.publishing_status, 'secondary')

    def ensure_domain_verification_token(self):
        if not self.domain_verification_token:
            self.domain_verification_token = f"smartb-verify-{secrets.token_hex(12)}"
        return self.domain_verification_token


class WebsitePublishingRequest(models.Model):
    """
    Tracks reseller website publishing submissions for Super Admin review and approval.
    """

    STATUS_CHOICES = [
        ('pending_approval', 'Pending Approval'),
        ('under_review', 'Under Review'),
        ('approved', 'Approved'),
        ('live', 'Live'),
        ('rejected', 'Rejected'),
    ]

    reseller = models.ForeignKey(
        ResellerAccount,
        on_delete=models.CASCADE,
        related_name='publishing_requests',
    )
    requested_subdomain = models.SlugField(max_length=100)
    branding_snapshot = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=30,
        choices=STATUS_CHOICES,
        default='pending_approval',
        db_index=True,
    )
    rejection_reason = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reviewed_reseller_requests',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    submitted_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-submitted_at']
        verbose_name = 'Website Publishing Request'
        verbose_name_plural = 'Website Publishing Requests'

    def __str__(self):
        return f"{self.reseller.business_name} -> {self.requested_subdomain} ({self.get_status_display()})"


class ResellerNotification(models.Model):
    """
    Dashboard notifications for resellers (approval updates, domain status, low wallet balance, pending ops).
    """

    TYPE_CHOICES = [
        ('info', 'Info'),
        ('success', 'Success'),
        ('warning', 'Warning'),
        ('danger', 'Danger'),
    ]

    reseller = models.ForeignKey(
        ResellerAccount,
        on_delete=models.CASCADE,
        related_name='notifications',
    )
    title = models.CharField(max_length=180)
    message = models.TextField()
    notification_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default='info')
    action_url = models.CharField(max_length=255, blank=True)
    is_read = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"[{self.reseller.business_name}] {self.title}"


class ResellerCustomer(models.Model):
    """
    Associates end-customers with a specific ResellerAccount for strict tenant isolation.
    """
    reseller = models.ForeignKey(
        ResellerAccount,
        on_delete=models.CASCADE,
        related_name='customers',
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='reseller_memberships',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('reseller', 'user')
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.user.username} @ {self.reseller.business_name}"


class GlobalResellerPricing(models.Model):
    """
    Platform-wide deduction rates controlled exclusively by SmartB Super Admin.
    """
    personal_card_deduction = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('300.00'))
    enterprise_slot_deduction = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('500.00'))
    low_balance_threshold = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('500.00'))
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Global Reseller Pricing'
        verbose_name_plural = 'Global Reseller Pricing'

    @classmethod
    def get_pricing(cls):
        obj, _ = cls.objects.get_or_create(id=1)
        return obj

    def __str__(self):
        return f"Global Pricing (Personal: ₹{self.personal_card_deduction}, Enterprise Slot: ₹{self.enterprise_slot_deduction})"


class GlobalPricingHistory(models.Model):
    personal_card_deduction = models.DecimalField(max_digits=10, decimal_places=2)
    enterprise_slot_deduction = models.DecimalField(max_digits=10, decimal_places=2)
    changed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    note = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class ResellerWalletTransaction(models.Model):
    """
    Immutable-style ledger for reseller wallet recharges and platform deductions.
    """
    TX_TYPES = [
        ('credit', 'Credit'),
        ('debit', 'Debit'),
    ]
    CATEGORIES = [
        ('recharge', 'Wallet Recharge'),
        ('personal_card_deduction', 'Personal Card Deduction'),
        ('enterprise_slot_deduction', 'Enterprise Slot Deduction'),
        ('adjustment', 'Admin Adjustment'),
    ]
    STATUSES = [
        ('pending', 'Pending'),
        ('success', 'Success'),
        ('failed', 'Failed'),
    ]

    reseller = models.ForeignKey(
        ResellerAccount,
        on_delete=models.CASCADE,
        related_name='wallet_transactions',
    )
    tx_type = models.CharField(max_length=10, choices=TX_TYPES, db_index=True)
    category = models.CharField(max_length=40, choices=CATEGORIES, db_index=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    balance_before = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    balance_after = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    status = models.CharField(max_length=20, choices=STATUSES, default='pending', db_index=True)
    idempotency_key = models.CharField(max_length=160, unique=True)
    gateway = models.CharField(max_length=40, default='razorpay_test')
    razorpay_order_id = models.CharField(max_length=120, blank=True, db_index=True)
    razorpay_payment_id = models.CharField(max_length=120, blank=True)
    razorpay_signature = models.CharField(max_length=255, blank=True)
    reference_type = models.CharField(max_length=50, blank=True)
    reference_id = models.CharField(max_length=100, blank=True)
    description = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.reseller.business_name} | {self.tx_type} ₹{self.amount} ({self.status})"


class ResellerPaymentGatewayConfig(models.Model):
    """
    Stores the reseller's preferred customer-checkout payment gateway toggles and API credentials.
    """
    GATEWAY_CHOICES = [
        ('razorpay', 'Razorpay'),
        ('cashfree', 'Cashfree'),
        ('stripe', 'Stripe'),
        ('manual', 'Manual / Offline'),
    ]

    reseller = models.OneToOneField(
        ResellerAccount,
        on_delete=models.CASCADE,
        related_name='payment_gateway_config',
    )
    active_gateway = models.CharField(max_length=30, choices=GATEWAY_CHOICES, default='razorpay')
    razorpay_enabled = models.BooleanField(default=True)
    razorpay_test_mode = models.BooleanField(default=True)
    razorpay_key_id = models.CharField(max_length=150, blank=True)
    razorpay_key_secret = models.CharField(max_length=150, blank=True)

    cashfree_enabled = models.BooleanField(default=False)
    cashfree_app_id = models.CharField(max_length=150, blank=True)
    cashfree_secret_key = models.CharField(max_length=150, blank=True)

    stripe_enabled = models.BooleanField(default=False)
    stripe_publishable_key = models.CharField(max_length=150, blank=True)
    stripe_secret_key = models.CharField(max_length=150, blank=True)

    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Gateway Config ({self.reseller.business_name}: {self.active_gateway})"


class ResellerCustomerPricing(models.Model):
    """
    Retail prices shown to end-customers on a reseller's white-label website.
    Separate from GlobalResellerPricing (which controls SmartB's wallet deduction).
    """
    reseller = models.OneToOneField(
        ResellerAccount,
        on_delete=models.CASCADE,
        related_name='customer_pricing',
    )
    personal_digital_price = models.PositiveIntegerField(default=999)
    personal_nfc_price = models.PositiveIntegerField(default=999)
    enterprise_5_digital_price = models.PositiveIntegerField(default=3745)
    enterprise_10_digital_price = models.PositiveIntegerField(default=7490)
    enterprise_15_digital_price = models.PositiveIntegerField(default=11235)
    enterprise_5_nfc_price = models.PositiveIntegerField(default=4999)
    enterprise_10_nfc_price = models.PositiveIntegerField(default=8999)
    enterprise_15_nfc_price = models.PositiveIntegerField(default=12999)
    enterprise_extra_card_price = models.PositiveIntegerField(default=749)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def get_for_reseller(cls, reseller):
        from apps.cards.models import PlatformPricing
        base = PlatformPricing.get_pricing()
        obj, _ = cls.objects.get_or_create(
            reseller=reseller,
            defaults={
                'personal_digital_price': base.personal_digital_price,
                'personal_nfc_price': base.personal_nfc_price,
                'enterprise_5_digital_price': base.enterprise_5_digital_price,
                'enterprise_10_digital_price': base.enterprise_10_digital_price,
                'enterprise_15_digital_price': base.enterprise_15_digital_price,
                'enterprise_5_nfc_price': base.enterprise_5_nfc_price,
                'enterprise_10_nfc_price': base.enterprise_10_nfc_price,
                'enterprise_15_nfc_price': base.enterprise_15_nfc_price,
                'enterprise_extra_card_price': base.enterprise_extra_card_price,
            },
        )
        return obj

    @property
    def personal_nfc_upgrade_price(self):
        return max(0, self.personal_nfc_price - self.personal_digital_price)

    def get_enterprise_bundles(self):
        return [
            {
                'id': '5', 'cards': 5, 'nfc_cards': 0, 'has_nfc': False,
                'price': self.enterprise_5_digital_price,
                'per_card': f"{int(round(float(self.enterprise_5_digital_price) / 5))}",
                'team_cards': 4, 'title': '5 Business Cards', 'badge': 'Starter',
                'billing_cycle': 'yearly',
                'meta': 'Includes your own card + 4 team member cards · Yearly Renewable',
            },
            {
                'id': '10', 'cards': 10, 'nfc_cards': 0, 'has_nfc': False,
                'price': self.enterprise_10_digital_price,
                'per_card': f"{int(round(float(self.enterprise_10_digital_price) / 10))}",
                'team_cards': 9, 'title': '10 Business Cards', 'badge': 'Most Popular',
                'billing_cycle': 'yearly',
                'meta': 'Includes your own card + 9 team member cards · Yearly Renewable',
            },
            {
                'id': '15', 'cards': 15, 'nfc_cards': 0, 'has_nfc': False,
                'price': self.enterprise_15_digital_price,
                'per_card': f"{int(round(float(self.enterprise_15_digital_price) / 15))}",
                'team_cards': 14, 'title': '15 Business Cards', 'badge': 'Best Value',
                'billing_cycle': 'yearly',
                'meta': 'Includes your own card + 14 team member cards · Yearly Renewable',
            },
            {
                'id': '5_nfc', 'cards': 5, 'nfc_cards': 5, 'has_nfc': True,
                'price': self.enterprise_5_nfc_price,
                'per_card': f"{float(self.enterprise_5_nfc_price) / 5:.2f}",
                'team_cards': 4, 'title': '5 Business Cards + 5 NFC Cards', 'badge': '5 Cards + 5 NFC',
                'billing_cycle': 'yearly',
                'meta': 'Includes 5 Digital Cards + 5 Custom Smart NFC Cards with Free Express Delivery · Yearly Renewable',
            },
            {
                'id': '10_nfc', 'cards': 10, 'nfc_cards': 10, 'has_nfc': True,
                'price': self.enterprise_10_nfc_price,
                'per_card': f"{float(self.enterprise_10_nfc_price) / 10:.2f}",
                'team_cards': 9, 'title': '10 Business Cards + 10 NFC Cards', 'badge': '10 Cards + 10 NFC',
                'billing_cycle': 'yearly',
                'meta': 'Includes 10 Digital Cards + 10 Custom Smart NFC Cards with Free Express Delivery · Yearly Renewable',
            },
            {
                'id': '15_nfc', 'cards': 15, 'nfc_cards': 15, 'has_nfc': True,
                'price': self.enterprise_15_nfc_price,
                'per_card': f"{float(self.enterprise_15_nfc_price) / 15:.2f}",
                'team_cards': 14, 'title': '15 Business Cards + 15 NFC Cards', 'badge': '15 Cards + 15 NFC',
                'billing_cycle': 'yearly',
                'meta': 'Includes 15 Digital Cards + 15 Custom Smart NFC Cards with Free Express Delivery · Yearly Renewable',
            },
        ]


class PendingPublishOperation(models.Model):
    """
    Preserves paid customer publishing/slot operations blocked by insufficient reseller wallet balance,
    allowing seamless resumption after wallet recharge without charging the customer again.
    """
    OPERATION_TYPES = [
        ('personal_card_publish', 'Personal Card Publish'),
        ('enterprise_bundle_activation', 'Enterprise Bundle Activation'),
        ('enterprise_topup_activation', 'Enterprise Slot Top-up'),
    ]
    STATUSES = [
        ('pending', 'Pending Recharge'),
        ('completed', 'Completed'),
        ('cancelled', 'Cancelled'),
    ]

    reseller = models.ForeignKey(
        ResellerAccount,
        on_delete=models.CASCADE,
        related_name='pending_operations',
    )
    customer = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='pending_reseller_operations',
    )
    operation_type = models.CharField(max_length=40, choices=OPERATION_TYPES)
    business_card = models.ForeignKey(
        'cards.BusinessCard',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='pending_reseller_ops',
    )
    enterprise_company = models.ForeignKey(
        'cards.EnterpriseCompany',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='pending_reseller_ops',
    )
    slots_count = models.PositiveIntegerField(default=1)
    required_amount = models.DecimalField(max_digits=12, decimal_places=2)
    wallet_balance_at_attempt = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    shortfall_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    customer_payment_reference = models.CharField(max_length=150, blank=True)
    payload_snapshot = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, choices=STATUSES, default='pending', db_index=True)
    idempotency_key = models.CharField(max_length=160, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"{self.reseller.business_name} | {self.operation_type} (₹{self.required_amount} - {self.status})"
