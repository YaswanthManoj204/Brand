from django.contrib import admin
from .models import (
    GlobalPricingHistory,
    GlobalResellerPricing,
    ResellerAccount,
    ResellerCustomer,
    ResellerNotification,
    ResellerPaymentGatewayConfig,
    ResellerWalletTransaction,
    WebsitePublishingRequest,
)


@admin.register(ResellerAccount)
class ResellerAccountAdmin(admin.ModelAdmin):
    list_display = (
        'business_name',
        'full_name',
        'email',
        'subdomain',
        'publishing_status',
        'domain_status',
        'wallet_balance',
        'is_suspended',
        'created_at',
    )
    list_filter = ('publishing_status', 'domain_status', 'is_suspended')
    search_fields = ('business_name', 'full_name', 'email', 'subdomain', 'custom_domain')


@admin.register(WebsitePublishingRequest)
class WebsitePublishingRequestAdmin(admin.ModelAdmin):
    list_display = ('reseller', 'requested_subdomain', 'status', 'submitted_at', 'reviewed_at')
    list_filter = ('status',)
    search_fields = ('reseller__business_name', 'requested_subdomain')


@admin.register(ResellerNotification)
class ResellerNotificationAdmin(admin.ModelAdmin):
    list_display = ('reseller', 'title', 'notification_type', 'is_read', 'created_at')
    list_filter = ('notification_type', 'is_read')
    search_fields = ('reseller__business_name', 'title', 'message')


@admin.register(GlobalResellerPricing)
class GlobalResellerPricingAdmin(admin.ModelAdmin):
    list_display = ('personal_card_deduction', 'enterprise_slot_deduction', 'low_balance_threshold', 'updated_at')


@admin.register(GlobalPricingHistory)
class GlobalPricingHistoryAdmin(admin.ModelAdmin):
    list_display = ('personal_card_deduction', 'enterprise_slot_deduction', 'changed_by', 'created_at')


@admin.register(ResellerWalletTransaction)
class ResellerWalletTransactionAdmin(admin.ModelAdmin):
    list_display = ('reseller', 'tx_type', 'category', 'amount', 'balance_after', 'status', 'created_at')
    list_filter = ('tx_type', 'category', 'status')
    search_fields = ('reseller__business_name', 'razorpay_order_id', 'razorpay_payment_id', 'idempotency_key')


@admin.register(ResellerPaymentGatewayConfig)
class ResellerPaymentGatewayConfigAdmin(admin.ModelAdmin):
    list_display = ('reseller', 'active_gateway', 'razorpay_enabled', 'cashfree_enabled', 'stripe_enabled', 'updated_at')


@admin.register(ResellerCustomer)
class ResellerCustomerAdmin(admin.ModelAdmin):
    list_display = ('reseller', 'user', 'created_at')
