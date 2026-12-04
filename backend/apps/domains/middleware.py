import re
from django.conf import settings
from django.shortcuts import render
from apps.cards.models import BusinessCard
from apps.frontend import views as frontend_views

RESERVED_SUBDOMAINS = {
    'www', 'api', 'admin', 'dashboard', 'enterprise', 'enterprise-admin',
    'reseller', 'resellers', 'static', 'media', 'mail', 'cname', 'app',
    'stage', 'test', 'dev', 'support', 'blog', 'help', 'status', 'auth',
    'login', 'signup', 'landing', 'checkout', 'cards', 'card'
}


class SubdomainRoutingMiddleware:
    """
    Subdomain Routing Engine:
    Inspects incoming requests and routes subdomains (e.g. https://raj.qkbiz.com/
    or http://raj.localhost:8000/) directly to the matching digital business card.
    """
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        host = request.get_host().split(':')[0].lower()
        request.reseller = None
        request.preview_reseller = None

        # Let static, media, favicon and well-known assets pass through untouched
        if request.path.startswith(('/static/', '/media/', '/favicon.ico', '/.well-known/')):
            return self.get_response(request)

        # Support persistent white-label preview across customer routes on main host
        is_portal_path = request.path.startswith(('/reseller', '/enterprise-admin', '/dashboard', '/admin', '/become-a-reseller'))
        if not is_portal_path and hasattr(request, 'session'):
            if request.GET.get('exit_preview') == '1':
                request.session.pop('preview_reseller_id', None)
                request.session.pop('preview_from_admin', None)
            elif request.GET.get('reseller_preview'):
                from apps.resellers.models import ResellerAccount
                try:
                    rid = int(request.GET.get('reseller_preview'))
                    prev_r = ResellerAccount.objects.filter(pk=rid).first()
                    if prev_r:
                        request.session['preview_reseller_id'] = prev_r.id
                        request.session['preview_from_admin'] = request.GET.get('from_admin') == '1'
                        request.preview_reseller = prev_r
                        request.is_superadmin_preview = request.session['preview_from_admin']
                except (TypeError, ValueError):
                    pass
            elif request.session.get('preview_reseller_id'):
                from apps.resellers.models import ResellerAccount
                prev_r = ResellerAccount.objects.filter(pk=request.session['preview_reseller_id']).first()
                if prev_r:
                    request.preview_reseller = prev_r
                    request.is_superadmin_preview = bool(request.session.get('preview_from_admin'))

        # 1. Check Reseller Custom Domain or Reseller Subdomain first
        from apps.resellers.models import ResellerAccount
        custom_reseller = ResellerAccount.objects.filter(custom_domain__iexact=host).first()
        if custom_reseller:
            if not custom_reseller.is_website_live or custom_reseller.domain_status != 'active':
                return render(request, 'resellers/website_unavailable.html', {
                    'host': host,
                    'status_label': custom_reseller.get_publishing_status_display(),
                }, status=404)
            request.reseller = custom_reseller
            return self.get_response(request)

        subdomain = self.extract_subdomain(host)

        if subdomain and subdomain not in RESERVED_SUBDOMAINS:
            sub_reseller = ResellerAccount.objects.filter(subdomain__iexact=subdomain).first()
            if sub_reseller:
                if not sub_reseller.is_website_live:
                    return render(request, 'resellers/website_unavailable.html', {
                        'host': host,
                        'subdomain': subdomain,
                        'status_label': sub_reseller.get_publishing_status_display(),
                    }, status=404)
                request.reseller = sub_reseller
                return self.get_response(request)

            card = BusinessCard.objects.filter(slug__iexact=subdomain).first()
            if card:
                request.subdomain = subdomain
                request.is_subdomain_card = True
                request.card = card

                path = request.path.rstrip('/')
                # 1. Subdomain Root -> Live Digital Business Card
                if path in ('', '/'):
                    return frontend_views.card_standalone(request, slug=card.slug)

                # 2. Subdomain QR Code image
                elif path in ('/qr.png', '/qr'):
                    return frontend_views.card_qr_image(request, slug=card.slug)

                # 3. Subdomain Lead Capture Form
                elif path == '/lead':
                    return frontend_views.record_card_lead(request, slug=card.slug)

                # 4. Subdomain Analytics & Event Tracking
                elif path.startswith('/track/'):
                    parts = [p for p in path.split('/') if p]
                    event_type = parts[1] if len(parts) > 1 else 'click'
                    return frontend_views.record_card_event(request, slug=card.slug, event_type=event_type)

            else:
                # Subdomain accessed but no card exists with this slug
                if request.path.rstrip('/') in ('', '/'):
                    return render(request, 'card_not_found.html', {
                        'subdomain': subdomain,
                        'host': host,
                    }, status=404)

        return self.get_response(request)

    @classmethod
    def extract_subdomain(cls, host):
        """
        Extracts the card subdomain from a host string.
        Examples:
        - 'medowa-global-4.192.168.1.34' -> 'medowa-global-4'
        - 'raj.192.168.1.34' -> 'raj'
        - 'raj.localhost' -> 'raj'
        - 'raj.mybrand.com' -> 'raj'
        - '192.168.1.34' -> None (pure IP address)
        - 'localhost' -> None
        """
        host = host.split(':')[0].strip().lower()

        # 1. Pure IP address or bare IP wildcard host (e.g. 54.210.12.34, 54.210.12.34.nip.io, 54-210-12-34.nip.io, 127.0.0.1) -> No subdomain
        if re.match(r'^\d{1,3}(?:\.|-)\d{1,3}(?:\.|-)\d{1,3}(?:\.|-)\d{1,3}(?:\.(?:nip|sslip|xip)\.io)?$', host):
            return None

        # 2. AWS platform hostnames (e.g. ec2-xx-xx.compute-1.amazonaws.com, *.elasticbeanstalk.com) -> No subdomain
        for aws_suffix in ('.amazonaws.com', '.elasticbeanstalk.com', '.elb.amazonaws.com', '.cloudfront.net', '.aws'):
            if host.endswith(aws_suffix):
                return None

        # 3. Subdomain on server IP or nip.io/sslip.io (e.g. raj.54.66.177.57, raj.54-66-177-57.nip.io)
        ip_sub_match = re.match(r'^([a-zA-Z0-9_\-]+)\.\d{1,3}(?:\.|-)\d{1,3}(?:\.|-)\d{1,3}(?:\.|-)\d{1,3}(?:\.(?:nip|sslip|xip)\.io)?$', host)
        if ip_sub_match:
            return ip_sub_match.group(1).lower()

        # 3. Check configured base domain if set in production (e.g. raj.mybrand.com)
        base_domain = getattr(settings, 'CARD_BASE_DOMAIN', '').strip().lower()
        if base_domain and host.endswith('.' + base_domain):
            prefix = host[:-len('.' + base_domain)]
            sub = prefix.split('.')[0].strip()
            return sub if sub else None

        # 4. Check localhost (e.g. raj.localhost)
        if host.endswith('.localhost'):
            prefix = host[:-len('.localhost')]
            sub = prefix.split('.')[0].strip()
            return sub if sub else None

        # 5. Cloud / Serverless platform domains (*.vercel.app, *.onrender.com, *.railway.app)
        for platform_suffix in ('.vercel.app', '.onrender.com', '.railway.app', '.appspot.com'):
            if host.endswith(platform_suffix):
                parts = host.split('.')
                # 3 parts (e.g. brandnest-black.vercel.app) is the main platform website
                # 4+ parts (e.g. alex.brandnest-black.vercel.app) is a card subdomain
                if len(parts) >= 4:
                    return parts[0]
                return None

        # 7. Fallback for generic domains with 3+ parts (e.g. raj.hostingdomain.com)
        parts = host.split('.')
        if len(parts) >= 3 and not parts[-1].isdigit():
            if parts[-2] in ('co', 'com', 'org', 'net', 'edu', 'gov') and len(parts) >= 4:
                return parts[0]
            elif len(parts) == 3:
                return parts[0]

        return None

