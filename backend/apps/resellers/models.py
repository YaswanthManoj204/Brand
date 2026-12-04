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
