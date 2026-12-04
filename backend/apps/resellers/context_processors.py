def reseller_branding(request):
    """
    Injects white-label reseller branding into all templates when serving a live
    reseller website or a reseller/Super Admin preview. Main SmartB defaults are preserved.
    """
    preview_reseller = getattr(request, 'preview_reseller', None)
    host_reseller = getattr(request, 'reseller', None)
    active_reseller = preview_reseller or host_reseller

    if active_reseller:
        from .models import GlobalResellerPricing
        g_pricing = GlobalResellerPricing.get_pricing()
        logo_url = active_reseller.logo.url if active_reseller.logo else ''
        favicon_url = active_reseller.favicon.url if active_reseller.favicon else ''
        return {
            'active_reseller': active_reseller,
            'is_reseller_preview': bool(preview_reseller),
            'is_superadmin_preview': bool(getattr(request, 'is_superadmin_preview', False)),
            'reseller_personal_blocked': active_reseller.wallet_balance < g_pricing.personal_card_deduction,
            'reseller_enterprise_blocked': active_reseller.wallet_balance < g_pricing.enterprise_slot_deduction,
            'site_brand_name': active_reseller.effective_brand_name,
            'site_logo_url': logo_url,
            'site_favicon_url': favicon_url,
            'site_primary_color': active_reseller.primary_color or '#1EAA8A',
            'site_secondary_color': active_reseller.secondary_color or '#15254E',
            'site_footer_text': active_reseller.footer_text or f"Powered by {active_reseller.effective_brand_name}",
            'site_support_email': active_reseller.support_email or '',
            'site_support_phone': active_reseller.support_phone or '',
        }

    return {
        'active_reseller': None,
        'is_reseller_preview': False,
        'is_superadmin_preview': False,
        'reseller_personal_blocked': False,
        'reseller_enterprise_blocked': False,
        'site_brand_name': 'Smartb',
        'site_logo_url': '',
        'site_favicon_url': '',
        'site_primary_color': '#1eaa8a',
        'site_secondary_color': '#15254e',
        'site_footer_text': 'Powered by Medowa Global',
        'site_support_email': '',
        'site_support_phone': '',
    }
