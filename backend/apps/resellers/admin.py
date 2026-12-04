from django.contrib import admin
from .models import ResellerAccount, ResellerNotification, WebsitePublishingRequest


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
