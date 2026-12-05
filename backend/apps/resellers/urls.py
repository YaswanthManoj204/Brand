from django.urls import path
from . import views

urlpatterns = [
    path('become-a-reseller/', views.become_reseller, name='become_reseller'),
    path('reseller/signup/', views.reseller_signup, name='reseller_signup'),
    path('reseller/login/', views.reseller_login, name='reseller_login'),
    path('reseller/logout/', views.reseller_logout, name='reseller_logout'),
    path('reseller/', views.reseller_overview, name='reseller_overview'),
    path('reseller/branding/', views.reseller_branding, name='reseller_branding'),
    path('reseller/preview/', views.reseller_preview, name='reseller_preview'),
    path('reseller/website/', views.reseller_website, name='reseller_website'),
    path('reseller/domains/', views.reseller_domains, name='reseller_domains'),
    path('reseller/wallet/', views.reseller_wallet, name='reseller_wallet'),
    path('reseller/wallet/create-order/', views.reseller_wallet_create_order, name='reseller_wallet_create_order'),
    path('reseller/wallet/verify/', views.reseller_wallet_verify, name='reseller_wallet_verify'),
    path('reseller/transactions/', views.reseller_transactions, name='reseller_transactions'),
    path('reseller/pricing/', views.reseller_pricing, name='reseller_pricing'),
    path('reseller/cards/', views.reseller_cards, name='reseller_cards'),
    path('reseller/enterprise/', views.reseller_enterprise, name='reseller_enterprise'),
    path('reseller/nfc/', views.reseller_nfc, name='reseller_nfc'),
    path('reseller/nfc/print/<str:card_id>/', views.reseller_nfc_print_sheet, name='reseller_nfc_print_sheet'),
    path('reseller/plans/', views.reseller_plans, name='reseller_plans'),
    path('reseller/customers/', views.reseller_customers, name='reseller_customers'),
    path('reseller/settings/', views.reseller_settings, name='reseller_settings'),
    path(
        'reseller/notifications/mark-read/',
        views.reseller_notifications_mark_read,
        name='reseller_notifications_mark_read',
    ),
    # Super Admin Website Publishing Requests (Phase 3)
    path(
        'enterprise-admin/resellers/publishing-requests/',
        views.superadmin_publishing_requests,
        name='superadmin_publishing_requests',
    ),
    path(
        'enterprise-admin/resellers/publishing-requests/<int:req_id>/action/',
        views.superadmin_publishing_request_action,
        name='superadmin_publishing_request_action',
    ),
    path(
        'enterprise-admin/resellers/preview/<int:reseller_id>/',
        views.superadmin_reseller_preview,
        name='superadmin_reseller_preview',
    ),
    path(
        'enterprise-admin/resellers/pricing/',
        views.superadmin_reseller_pricing,
        name='superadmin_reseller_pricing',
    ),
    path(
        'enterprise-admin/resellers/',
        views.superadmin_resellers_list,
        name='superadmin_resellers_list',
    ),
    path(
        'enterprise-admin/resellers/wallets/',
        views.superadmin_reseller_wallets,
        name='superadmin_reseller_wallets',
    ),
    path(
        'enterprise-admin/resellers/domains/',
        views.superadmin_reseller_domains,
        name='superadmin_reseller_domains',
    ),
    path(
        'enterprise-admin/resellers/analytics/',
        views.superadmin_reseller_analytics,
        name='superadmin_reseller_analytics',
    ),
    path(
        'enterprise-admin/resellers/nfc-orders/',
        views.superadmin_reseller_nfc,
        name='superadmin_reseller_nfc',
    ),
    path(
        'enterprise-admin/resellers/nfc-orders/print/<str:card_id>/',
        views.superadmin_reseller_nfc_print_sheet,
        name='superadmin_reseller_nfc_print_sheet',
    ),
]
