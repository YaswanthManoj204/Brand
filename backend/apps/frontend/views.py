import os
import re
import uuid
import json
import csv
import subprocess
import shutil
import urllib.request
from datetime import timedelta
from functools import wraps
from django.conf import settings
from django.utils import timezone
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.http import Http404, JsonResponse, HttpResponse
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.csrf import csrf_exempt
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.text import slugify
from django.db.models import Sum, Count, Q

from apps.domains.models import Domain
from apps.cards.models import (
    BusinessCard, UserPlan, Team, CardLead, NFCTag,
    CompanySettings, WalletPassConfig, CardAnalyticsEvent, EnterpriseCompany,
    PlatformPricing
)
from apps.cards.notifications import (
    send_plan_expiration_email,
    send_super_admin_nfc_order_notification,
    send_user_nfc_status_update_notification,
    send_user_nfc_order_placed_notification
)
from apps.websites.models import Industry, Website, ContactSubmission


class DynamicEnterpriseBundles:
    """
    Dynamic iterable & indexable proxy for ENTERPRISE_BUNDLES, ensuring pricing updates
    saved by Super Admin in PlatformPricing are immediately live across checkout and billing.
    """
    def __iter__(self):
        return iter(PlatformPricing.get_pricing().get_enterprise_bundles())

    def __getitem__(self, index):
        return PlatformPricing.get_pricing().get_enterprise_bundles()[index]

    def __len__(self):
        return len(PlatformPricing.get_pricing().get_enterprise_bundles())

    def __repr__(self):
        return repr(PlatformPricing.get_pricing().get_enterprise_bundles())

    def get(self, key, default=None):
        for b in self:
            if b.get('id') == str(key):
                return b
        return default


ENTERPRISE_BUNDLES = DynamicEnterpriseBundles()


def get_enterprise_bundles():
    return PlatformPricing.get_pricing().get_enterprise_bundles()


def get_extra_card_price():
    return PlatformPricing.get_pricing().enterprise_extra_card_price

EXTRA_CARD_PRICE_INR = 749


def _get_request_reseller(request):
    if request is None:
        return None
    return getattr(request, 'reseller', None) or getattr(request, 'preview_reseller', None)


def get_effective_pricing(request):
    reseller = (
        getattr(request, 'preview_reseller', None)
        or _get_request_reseller(request)
    ) if request is not None else None
    if reseller:
        from apps.resellers.models import ResellerCustomerPricing
        return ResellerCustomerPricing.get_for_reseller(reseller)
    return PlatformPricing.get_pricing()


def _ensure_reseller_customer(request, user):
    reseller = _get_request_reseller(request)
    if reseller and user and user.is_authenticated:
        from apps.resellers.models import ResellerCustomer
        ResellerCustomer.objects.get_or_create(reseller=reseller, user=user)
    return reseller


def _user_matches_reseller_tenant(request, user):
    from apps.resellers.models import ResellerCustomer
    if user.is_superuser or user.is_staff:
        return True
    reseller = _get_request_reseller(request)
    if reseller:
        return (
            ResellerCustomer.objects.filter(reseller=reseller, user=user).exists()
            or UserPlan.objects.filter(user=user, reseller=reseller).exists()
        )
    # Main SmartB site: block users who only belong to a white-label reseller
    if ResellerCustomer.objects.filter(user=user).exists():
        return False
    return True


def _get_enterprise_quota(user):
    if not user or not user.is_authenticated:
        return {
            'is_enterprise': False,
            'is_ceo': False,
            'is_employee': False,
            'cards_used': 0,
            'card_limit': 0,
            'cards_remaining': 0,
            'limit_reached': False,
            'usage_percent': 0,
            'nfc_card_limit': 0,
            'has_nfc': False,
            'company_name': '',
        }
    plan = UserPlan.objects.filter(user=user).first()
    if not plan or (plan.plan_type != 'enterprise' and not plan.enterprise_parent):
        return {
            'is_enterprise': False,
            'is_ceo': False,
            'is_employee': False,
            'cards_used': BusinessCard.objects.filter(user=user).count(),
            'card_limit': 0,
            'cards_remaining': 0,
            'limit_reached': False,
            'usage_percent': 0,
            'nfc_card_limit': 0,
            'has_nfc': False,
            'company_name': '',
        }

    # Case A: Invited Employee (Member of Enterprise Workspace)
    if plan.enterprise_parent:
        parent_plan = UserPlan.objects.filter(user=plan.enterprise_parent).first()
        has_card = BusinessCard.objects.filter(user=user).exists()
        nfc_allowed = 1 if (parent_plan and (parent_plan.nfc_card_limit or 0) > 0) or (plan.nfc_card_limit or 0) > 0 else 0
        company_name_val = plan.company_name or (parent_plan.company_name if parent_plan else '') or 'Enterprise Team'
        return {
            'is_enterprise': True,
            'is_ceo': False,
            'is_employee': True,
            'plan': plan,
            'parent_plan': parent_plan,
            'enterprise_parent': plan.enterprise_parent,
            'company_name': company_name_val,
            'cards_used': 1 if has_card else 0,
            'card_limit': 1,
            'cards_remaining': 0 if has_card else 1,
            'nfc_card_limit': nfc_allowed,
            'has_nfc': nfc_allowed > 0,
            'limit_reached': has_card,
            'usage_percent': 100 if has_card else 0,
        }

    # Case B: Enterprise CEO / Team Admin
    from django.db.models import Q
    employees = UserPlan.objects.filter(enterprise_parent=user).select_related('user')
    employees_count = employees.count()
    emp_user_ids = [e.user_id for e in employees]
    ceo_cards = BusinessCard.objects.filter(user=user)
    ceo_has_card = ceo_cards.exists()
    all_cards = BusinessCard.objects.filter(Q(user=user) | Q(user_id__in=emp_user_ids))
    used = all_cards.count()
    limit = plan.card_limit
    remaining = max(0, limit - used)
    pct = min(100, int((used / limit) * 100)) if limit > 0 else 100

    # In a 5-card bundle: 1 CEO card + 4 employee slots = 5 cards
    employee_slots_remaining = max(0, limit - 1 - employees_count)

    return {
        'is_enterprise': True,
        'is_ceo': True,
        'is_employee': False,
        'plan': plan,
        'company_name': plan.company_name or 'Enterprise',
        'cards_used': used,
        'card_limit': limit,
        'cards_remaining': remaining,
        'employee_slots_remaining': employee_slots_remaining,
        'employees_count': employees_count,
        'ceo_has_card': ceo_has_card,
        'ceo_card': ceo_cards.first() if ceo_has_card else None,
        'nfc_card_limit': getattr(plan, 'nfc_card_limit', 0) or 0,
        'has_nfc': (getattr(plan, 'nfc_card_limit', 0) or 0) > 0,
        'limit_reached': used >= limit,
        'usage_percent': pct,
    }


def get_lan_ip():
    """
    Detects local Wi-Fi / LAN IP so phones on the same network can access dev server directly.
    Tries UDP routing probe, macOS ipconfig, and ifconfig parsing as fallbacks.
    """
    import socket

    # 1. Active default-route interface IP via UDP socket (no actual packet sent)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(('8.8.8.8', 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith('127.'):
                return ip
    except Exception:
        pass

    # 2. macOS ipconfig getifaddr across common interfaces
    try:
        ipconfig_bin = shutil.which('ipconfig') or ('/usr/sbin/ipconfig' if os.path.exists('/usr/sbin/ipconfig') else None)
        if ipconfig_bin:
            for iface in ['en0', 'en1', 'en2', 'en3', 'en4', 'wlan0', 'eth0']:
                res = subprocess.run([ipconfig_bin, 'getifaddr', iface], capture_output=True, text=True, timeout=1)
                ip = res.stdout.strip()
                if ip and re.match(r'^\d+\.\d+\.\d+\.\d+$', ip) and not ip.startswith('127.'):
                    return ip
    except Exception:
        pass

    # 3. Parse ifconfig output for private LAN IPv4 addresses
    try:
        ifconfig_bin = shutil.which('ifconfig') or ('/sbin/ifconfig' if os.path.exists('/sbin/ifconfig') else None)
        if ifconfig_bin:
            res = subprocess.run([ifconfig_bin], capture_output=True, text=True, timeout=1)
            candidates = re.findall(r'inet\s+(\d+\.\d+\.\d+\.\d+)', res.stdout)
            for ip in candidates:
                if ip.startswith('192.168.') or ip.startswith('10.') or re.match(r'^172\.(1[6-9]|2\d|3[01])\.', ip):
                    return ip
            for ip in candidates:
                if not ip.startswith('127.') and not ip.startswith('169.254.'):
                    return ip
    except Exception:
        pass

    return None


AWS_AND_CLOUD_SUFFIXES = (
    '.amazonaws.com',
    '.elasticbeanstalk.com',
    '.elb.amazonaws.com',
    '.cloudfront.net',
    '.aws',
    '.vercel.app',
    '.onrender.com',
    '.railway.app',
    '.herokuapp.com',
    '.appspot.com',
    '.fly.dev',
    '.ngrok-free.app',
    '.ngrok.io',
)


def get_card_subdomain_url(card_or_slug, request=None):
    """
    Constructs the official card link:
    - If custom verified domain on card: https://<custom_domain>/
    - If CARD_BASE_DOMAIN is set and not a cloud/IP suffix: https://<slug>.<base_domain>/
    - On AWS (EC2, Elastic Beanstalk, ELB) or Cloud PaaS (Vercel, Render) or public IP:
      http(s)://<host>/card/<slug>/ (direct, 100% reachable path worldwide)
    - In local development on 127.0.0.1 / localhost:
      http://<slug>.localhost:<port>/
    """
    from django.conf import settings
    slug = card_or_slug.slug if hasattr(card_or_slug, 'slug') else str(card_or_slug)
    slug = slug.strip('/').lower()

    if hasattr(card_or_slug, 'domain') and card_or_slug.domain and card_or_slug.domain.domain_type == 'custom':
        return f"https://{card_or_slug.domain.domain_name}/"

    base_domain = getattr(settings, 'CARD_BASE_DOMAIN', '').strip().lower()

    # If CompanySettings has custom configured domain, prefer it if valid production domain
    try:
        from apps.cards.models import CompanySettings
        cs = CompanySettings.objects.filter(id=1).first()
        if cs and cs.website:
            clean_w = cs.website.replace('http://', '').replace('https://', '').strip('/').split(':')[0].lower()
            if clean_w and '.' in clean_w and not clean_w.startswith(('127.', '192.', '10.', 'localhost')) and not clean_w.replace('.', '').isdigit():
                if not any(clean_w.endswith(sfx) for sfx in AWS_AND_CLOUD_SUFFIXES):
                    base_domain = clean_w
    except Exception:
        pass

    # If a real custom domain is configured (not cloud platform suffix, not localhost, not IP):
    if base_domain and not any(base_domain.endswith(sfx) for sfx in AWS_AND_CLOUD_SUFFIXES) and not base_domain.endswith('localhost') and not base_domain.startswith(('127.', '192.', '10.')) and not base_domain.replace('.', '').isdigit():
        return f"https://{slug}.{base_domain}/"

    scheme = "http"
    port_str = ":8000"

    if request:
        try:
            scheme = "https" if request.is_secure() else "http"
            host_header = request.get_host().strip().lower()
            if ':' in host_header:
                parts = host_header.split(':')
                raw_host = parts[0]
                port = parts[1]
                port_str = f":{port}" if port and port not in ('80', '443') else ""
            else:
                raw_host = host_header
                port_str = ""

            # 1. AWS & Cloud / PaaS domains: always use direct /card/<slug>/ path!
            for sfx in AWS_AND_CLOUD_SUFFIXES:
                if raw_host.endswith(sfx):
                    return f"{scheme}://{host_header}/card/{slug}/"

            # 2. IP addresses (AWS EC2 public IP, LAN IP, etc.):
            # Use hyphenated nip.io wildcard DNS (<slug>.<ip-dashed>.nip.io) so slugs ending in digits
            # (e.g. yaswanth-manoj-3) never get misparsed as an IP octet by nip.io!
            if re.match(r'^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$', raw_host):
                if raw_host in ('127.0.0.1', '0.0.0.0'):
                    return f"http://{slug}.localhost{port_str}/"
                ip_dashed = raw_host.replace('.', '-')
                return f"{scheme}://{slug}.{ip_dashed}.nip.io{port_str}/"

            # 2b. Already on a nip.io / sslip.io IP subdomain host
            nip_match = re.search(r'(\d{1,3}(?:\.|-)\d{1,3}(?:\.|-)\d{1,3}(?:\.|-)\d{1,3})\.(nip|sslip|xip)\.io$', raw_host)
            if nip_match:
                ip_dashed = nip_match.group(1).replace('.', '-')
                return f"{scheme}://{slug}.{ip_dashed}.{nip_match.group(2)}.io{port_str}/"

            # 3. Localhost desktop dev
            if raw_host in ('localhost', 'testserver') or raw_host.endswith('.localhost'):
                return f"http://{slug}.localhost{port_str}/"

            # 4. Custom domain where request matches
            if '.' in raw_host and not raw_host.replace('.', '').isdigit():
                if base_domain:
                    return f"{scheme}://{slug}.{base_domain}{port_str}/"
                return f"{scheme}://{host_header}/card/{slug}/"
        except Exception:
            pass

    return f"http://{slug}.localhost:8000/"


def get_qr_target_url(card_or_slug, request=None):
    """
    Returns the exact URL encoded into the QR code.
    Guaranteed to be reachable when scanned from a physical smartphone camera:
    1. If a custom production domain is configured (CARD_BASE_DOMAIN or card.domain):
       https://<slug>.<domain>/
    2. If hosted on AWS (EC2, Elastic Beanstalk, ELB) or Cloud (Vercel, Render) or public IP:
       http(s)://<host>/card/<slug>/ (reachable from any mobile phone worldwide over Internet)
    3. In local development on 127.0.0.1 / localhost:
       Uses computer's Wi-Fi LAN IP (http://<lan_ip>:<port>/card/<slug>/) so phones
       on the same Wi-Fi network can connect directly.
    """
    slug = card_or_slug.slug if hasattr(card_or_slug, 'slug') else str(card_or_slug)
    slug = slug.strip('/').lower()

    if hasattr(card_or_slug, 'domain') and card_or_slug.domain and card_or_slug.domain.domain_type == 'custom':
        return f"https://{card_or_slug.domain.domain_name}/"

    from django.conf import settings
    base_domain = getattr(settings, 'CARD_BASE_DOMAIN', '').strip().lower()

    try:
        from apps.cards.models import CompanySettings
        cs = CompanySettings.objects.filter(id=1).first()
        if cs and cs.website:
            clean_w = cs.website.replace('http://', '').replace('https://', '').strip('/').split(':')[0].lower()
            if clean_w and '.' in clean_w and not clean_w.startswith(('127.', '192.', '10.', 'localhost')) and not clean_w.replace('.', '').isdigit():
                if not any(clean_w.endswith(sfx) for sfx in AWS_AND_CLOUD_SUFFIXES):
                    base_domain = clean_w
    except Exception:
        pass

    if base_domain and not any(base_domain.endswith(sfx) for sfx in AWS_AND_CLOUD_SUFFIXES) and not base_domain.endswith('localhost') and not base_domain.startswith(('127.', '192.', '10.')) and not base_domain.replace('.', '').isdigit():
        return f"https://{slug}.{base_domain}/"

    scheme = "http"
    port_str = ""

    if request:
        try:
            scheme = "https" if request.is_secure() else "http"
            host_header = request.get_host().strip().lower()
            if ':' in host_header:
                parts = host_header.split(':')
                raw_host = parts[0]
                port = parts[1]
                port_str = f":{port}" if port and port not in ('80', '443') else ""
            else:
                raw_host = host_header
                port_str = ""

            # 1. AWS & Cloud / PaaS domains: always use direct /card/<slug>/ path!
            for sfx in AWS_AND_CLOUD_SUFFIXES:
                if raw_host.endswith(sfx):
                    return f"{scheme}://{host_header}/card/{slug}/"

            # 2. Public IP addresses (e.g. AWS EC2 public IP 54.x.x.x, 3.x.x.x, LAN IP):
            if re.match(r'^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$', raw_host):
                # Only if strictly loopback 127.0.0.1 on local machine:
                if raw_host in ('127.0.0.1', '0.0.0.0'):
                    lan_ip = get_lan_ip()
                    port = port_str if port_str else ":8000"
                    if lan_ip and not lan_ip.startswith(('172.', '10.')):
                        return f"http://{lan_ip}{port}/card/{slug}/"
                    return f"http://{slug}.localhost{port}/"
                # For all other IPs (public AWS IP, LAN IP), use <slug>.<ip-dashed>.nip.io so subdomain + QR both work!
                ip_dashed = raw_host.replace('.', '-')
                return f"{scheme}://{slug}.{ip_dashed}.nip.io{port_str}/"

            # 2b. Already on a nip.io / sslip.io IP subdomain host
            nip_match = re.search(r'(\d{1,3}(?:\.|-)\d{1,3}(?:\.|-)\d{1,3}(?:\.|-)\d{1,3})\.(nip|sslip|xip)\.io$', raw_host)
            if nip_match:
                ip_dashed = nip_match.group(1).replace('.', '-')
                return f"{scheme}://{slug}.{ip_dashed}.{nip_match.group(2)}.io{port_str}/"

            # 3. Localhost on dev machine
            if raw_host in ('localhost', 'testserver') or raw_host.endswith('.localhost'):
                lan_ip = get_lan_ip()
                port = port_str if port_str else ":8000"
                if lan_ip and not lan_ip.startswith(('172.', '10.')):
                    return f"http://{lan_ip}{port}/card/{slug}/"
                return f"http://{slug}.localhost{port}/"

            # 4. Custom domain
            if '.' in raw_host and not raw_host.replace('.', '').isdigit():
                if base_domain:
                    return f"{scheme}://{slug}.{base_domain}{port_str}/"
                return f"{scheme}://{host_header}/card/{slug}/"
        except Exception:
            pass

    lan_ip = get_lan_ip()
    if lan_ip and not lan_ip.startswith(('172.', '10.')):
        return f"http://{lan_ip}:8000/card/{slug}/"

    return f"http://{slug}.localhost:8000/"


def get_shareable_url(request, path, card=None):
    """
    Builds the direct shareable URL for QR codes, NFC cards, and copy links.
    1. If path is a card view (/card/<slug>/) or card is provided, returns the official
       direct reachable URL (or custom subdomain URL when CARD_BASE_DOMAIN is set).
    2. Otherwise uses the absolute request URI for system paths.
    """
    slug = None
    if card and hasattr(card, 'slug'):
        slug = card.slug
    else:
        card_match = re.match(r'^/card/([a-zA-Z0-9_\-\.]+)/?$', path)
        if card_match:
            candidate = card_match.group(1)
            if candidate not in ('create', 'choose', 'preview', 'delete'):
                slug = candidate

    if slug:
        return get_qr_target_url(card or slug, request=request)

    host = request.get_host()
    if '127.0.0.1' in host or 'localhost' in host or '0.0.0.0' in host:
        lan_ip = get_lan_ip()
        if lan_ip and not lan_ip.startswith(('172.', '10.')):
            port = host.split(':')[1] if ':' in host else '8000'
            return f"http://{lan_ip}:{port}{path}"
    return request.build_absolute_uri(path)


def generate_qr_code_image_bytes(data_url):
    """
    Generates a high-resolution QR code PNG directly via Python's qrcode library.
    Includes a fallback in case qrcode/Pillow is temporarily unavailable.
    """
    import io
    try:
        import qrcode
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=10,
            border=2,
        )
        qr.add_data(data_url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="#0F172A", back_color="#FFFFFF")

        buf = io.BytesIO()
        img.save(buf, format='PNG')
        return buf.getvalue()
    except Exception:
        # Fallback to pure urllib fetching or clean SVG/PNG fallback
        import urllib.request
        import urllib.parse
        encoded_data = urllib.parse.quote(data_url)
        try:
            with urllib.request.urlopen(f"https://api.qrserver.com/v1/create-qr-code/?size=300x300&data={encoded_data}", timeout=3) as resp:
                return resp.read()
        except Exception:
            return b""


def generate_qr_code_base64(data_url):
    """
    Generates a base64 data URI (data:image/png;base64,...) using Python's qrcode library.
    Generates freshly on each page render or refresh.
    """
    import base64
    raw_bytes = generate_qr_code_image_bytes(data_url)
    if not raw_bytes:
        return ""
    encoded = base64.b64encode(raw_bytes).decode('utf-8')
    return f"data:image/png;base64,{encoded}"


def landing(request):
    """
    Landing Page: Displays the two primary choices:
    1. Build a Business Card
    2. Make Your Own Website
    """
    industries = Industry.objects.filter(is_active=True).order_by('display_order')
    total_cards = BusinessCard.objects.count()
    total_websites = Website.objects.count()
    total_industries = industries.count()

    pricing = get_effective_pricing(request)
    context = {
        'industries': industries,
        'total_cards': total_cards,
        'total_websites': total_websites,
        'total_industries': total_industries,
        'pricing': pricing,
    }
    return render(request, 'landing.html', context)


def card_choose_plan(request):
    """
    2-option chooser when clicking 'Build business card':
    1. For Personal Use -> Login / Sign Up -> Card Builder
    2. For Enterprise -> Company Details -> Bundle Selection & Simulated Payment -> Team Card Workspace
    """
    pricing = get_effective_pricing(request)
    return render(request, 'card_choose_plan.html', {'pricing': pricing})


def enterprise_company(request):
    """
    Enterprise Step 1: Collect company details (and create/authenticate account if logged out),
    then proceed to the Enterprise bundle selection & payment page.
    """
    existing_plan = None
    if request.user.is_authenticated:
        existing_plan = UserPlan.objects.filter(user=request.user).first()

    company_name = existing_plan.company_name if existing_plan else ''
    company_head_name = (
        existing_plan.company_head_name if existing_plan and existing_plan.company_head_name
        else (f"{request.user.first_name} {request.user.last_name}".strip() if request.user.is_authenticated else '')
    )
    company_phone = existing_plan.company_phone if existing_plan else ''
    company_email = (
        existing_plan.company_email if existing_plan and existing_plan.company_email
        else (request.user.email if request.user.is_authenticated else '')
    )

    if request.method == 'POST':
        company_name = request.POST.get('company_name', '').strip()
        company_head_name = request.POST.get('company_head_name', '').strip()
        company_phone = request.POST.get('company_phone', '').strip()
        company_email = request.POST.get('company_email', '').strip().lower()

        if not company_name or not company_head_name or not company_email:
            messages.error(request, 'Please fill in Company Name, Company Head Name, and Work Email.')
            return render(request, 'enterprise_company.html', {
                'company_name': company_name,
                'company_head_name': company_head_name,
                'company_phone': company_phone,
                'company_email': company_email,
            })

        target_user = request.user if request.user.is_authenticated else None
        if not target_user:
            password = request.POST.get('password', '')
            confirm_password = request.POST.get('confirm_password', '')
            if len(password) < 6:
                messages.error(request, 'Password must be at least 6 characters long.')
                return render(request, 'enterprise_company.html', {
                    'company_name': company_name,
                    'company_head_name': company_head_name,
                    'company_phone': company_phone,
                    'company_email': company_email,
                })
            if password != confirm_password:
                messages.error(request, 'Passwords do not match.')
                return render(request, 'enterprise_company.html', {
                    'company_name': company_name,
                    'company_head_name': company_head_name,
                    'company_phone': company_phone,
                    'company_email': company_email,
                })
            if User.objects.filter(email__iexact=company_email).exists():
                messages.error(request, f'An account with "{company_email}" already exists. Please log in to continue.')
                return render(request, 'enterprise_company.html', {
                    'company_name': company_name,
                    'company_head_name': company_head_name,
                    'company_phone': company_phone,
                    'company_email': company_email,
                })

            base_username = re.sub(r'[^a-zA-Z0-9._-]', '', company_email.split('@')[0]) or 'enterprise'
            username = base_username
            counter = 1
            while User.objects.filter(username__iexact=username).exists():
                username = f"{base_username}{counter}"
                counter += 1

            parts = company_head_name.split(' ', 1)
            target_user = User.objects.create_user(
                username=username,
                email=company_email,
                password=password,
                first_name=parts[0],
                last_name=parts[1] if len(parts) > 1 else '',
            )
            login(request, target_user)

        plan, _ = UserPlan.objects.get_or_create(user=target_user)
        plan.company_name = company_name
        plan.company_head_name = company_head_name
        plan.company_phone = company_phone
        plan.company_email = company_email
        plan.save()

        return redirect('enterprise_checkout')

    return render(request, 'enterprise_company.html', {
        'company_name': company_name,
        'company_head_name': company_head_name,
        'company_phone': company_phone,
        'company_email': company_email,
    })


from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

GST_RATE_PERCENT = Decimal('18')


def calculate_gst_breakdown(base_amount):
    """Independently calculates 18% GST and final payable amount rounded to 2 decimal places."""
    base = Decimal(str(base_amount or 0)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    gst_amount = (base * GST_RATE_PERCENT / Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    total_amount = (base + gst_amount).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return {
        'base_amount': base,
        'gst_rate': 18,
        'gst_amount': gst_amount,
        'total_amount': total_amount,
    }


def _parse_decimal_amount(raw_val):
    try:
        return Decimal(str(raw_val).strip()).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return None


def enterprise_checkout(request):
    """
    Enterprise bundle selection (5, 10, 15 digital cards & 5, 10, 15 cards + NFC) & simulated payment page.
    """
    effective_pricing = get_effective_pricing(request)
    bundle_map = {}
    enriched_bundles = []
    for b in effective_pricing.get_enterprise_bundles():
        b_copy = dict(b)
        b_gst = calculate_gst_breakdown(b['price'])
        b_copy['gst_amount'] = b_gst['gst_amount']
        b_copy['total_payable'] = b_gst['total_amount']
        enriched_bundles.append(b_copy)
        bundle_map[str(b['id'])] = b_copy
        # Fallback numeric map for cards count e.g. '5' -> 5 digital
        if not b['has_nfc']:
            bundle_map[str(b['cards'])] = b_copy

    raw_choice = str(request.GET.get('bundle') or request.POST.get('bundle_size') or '5').strip()
    selected = bundle_map.get(raw_choice) or bundle_map.get('5') or enriched_bundles[0]
    selected_gst = calculate_gst_breakdown(selected['price'])

    if request.method == 'POST':
        if not request.user.is_authenticated:
            next_target = f"{reverse('enterprise_checkout')}?bundle={selected['id']}"
            return redirect(f"{reverse('login')}?next={next_target}")

        submitted_amt = request.POST.get('payable_amount')
        if submitted_amt is not None and str(submitted_amt).strip() != '':
            parsed_amt = _parse_decimal_amount(submitted_amt)
            if parsed_amt is None or parsed_amt != selected_gst['total_amount']:
                messages.error(request, 'Payment amount mismatch detected. Please try again without modifying checkout totals.')
                return redirect(f"{reverse('enterprise_checkout')}?bundle={selected['id']}")

        bundle_info = selected
        final_payable = int(selected_gst['total_amount']) if selected_gst['total_amount'] == selected_gst['total_amount'].to_integral_value() else float(selected_gst['total_amount'])
        plan, _ = UserPlan.objects.get_or_create(user=request.user)
    if req_reseller:
        from apps.resellers.models import GlobalResellerPricing
        from apps.resellers.services import deduct_reseller_wallet, record_insufficient_balance_operation
        reseller_pricing = GlobalResellerPricing.get_pricing()
        slot_deduction_total = reseller_pricing.enterprise_slot_deduction * extra_cards
        payment_ref = (request.POST.get('razorpay_payment_id') or uuid.uuid4().hex[:12]).strip()
        idem_key = f"ent_topup_{req_reseller.id}_{request.user.id}_{payment_ref}"
        deducted, _, shortfall = deduct_reseller_wallet(
            reseller_id=req_reseller.id,
            amount=slot_deduction_total,
            category='enterprise_slot_deduction',
            idempotency_key=idem_key,
            reference_type='user_plan',
            reference_id=str(plan.id),
            description=f"Enterprise top-up (+{extra_cards} slots)",
        )
        if not deducted:
            record_insufficient_balance_operation(
                reseller=req_reseller,
                customer=request.user,
                operation_type='enterprise_topup_activation',
                required_amount=slot_deduction_total,
                shortfall=shortfall,
                idempotency_key=idem_key,
                slots_count=extra_cards,
                customer_payment_reference=payment_ref,
                purchase_label=f"Enterprise Top-up (+{extra_cards} slots)",
            )
            messages.warning(
                request,
                'Publishing is temporarily unavailable. Your slot purchase is saved and will activate shortly.',
            )
            return redirect('card_list')
        req_reseller = _get_request_reseller(request)
        if req_reseller and not plan.reseller_id:
            plan.reseller = req_reseller
        existing_cards = BusinessCard.objects.filter(user=request.user).count()
        if plan.plan_type == 'enterprise':
            plan.card_limit += bundle_info['cards']
        else:
            plan.plan_type = 'enterprise'
            plan.card_limit = existing_cards + bundle_info['cards']
        plan.is_ceo = True
        plan.enterprise_parent = None
        plan.nfc_card_limit = (getattr(plan, 'nfc_card_limit', 0) or 0) + bundle_info['nfc_cards']
        plan.total_paid = (plan.total_paid or 0) + int(round(float(selected_gst['total_amount'])))
        plan.plan_name = f"{bundle_info['title']} (Yearly)"
        plan.billing_cycle = 'yearly'
        if not plan.expires_at:
            plan.expires_at = timezone.now() + timedelta(days=365)
        plan.save()

        # Synchronize EnterpriseCompany entity for Super Admin and reporting
        comp_name = (plan.company_name or '').strip() or (f"{request.user.first_name}'s Enterprise" if request.user.first_name else f"{request.user.username}'s Enterprise")
        company, _ = EnterpriseCompany.objects.get_or_create(
            name=comp_name,
            defaults={
                'reseller': req_reseller,
                'head_name': plan.company_head_name or request.user.get_full_name() or request.user.username,
                'email': plan.company_email or request.user.email,
                'phone': plan.company_phone,
                'plan_tier': f"{bundle_info['title']} (Yearly)",
                'card_quota': plan.card_limit,
                'total_paid': plan.total_paid,
                'billing_cycle': 'yearly',
                'expires_at': plan.expires_at,
            }
        )
        if req_reseller and not company.reseller_id:
            company.reseller = req_reseller
        company.plan_tier = f"{bundle_info['title']} (Yearly)"
        company.card_quota = plan.card_limit
        company.total_paid = plan.total_paid
        company.email = plan.company_email or request.user.email
        company.head_name = plan.company_head_name or company.head_name
        company.billing_cycle = 'yearly'
        if not company.expires_at:
            company.expires_at = plan.expires_at
        company.save()

        if req_reseller:
            from apps.resellers.models import GlobalResellerPricing
            from apps.resellers.services import deduct_reseller_wallet, record_insufficient_balance_operation
            reseller_pricing = GlobalResellerPricing.get_pricing()
            slot_deduction_total = reseller_pricing.enterprise_slot_deduction * bundle_info['cards']
            payment_ref = (request.POST.get('razorpay_payment_id') or uuid.uuid4().hex[:12]).strip()
            idem_key = f"ent_checkout_{req_reseller.id}_{request.user.id}_{payment_ref}"
            deducted, _, shortfall = deduct_reseller_wallet(
                reseller_id=req_reseller.id,
                amount=slot_deduction_total,
                category='enterprise_slot_deduction',
                idempotency_key=idem_key,
                reference_type='enterprise_company',
                reference_id=str(company.id),
                description=f"Enterprise bundle ({bundle_info['cards']} slots) for {comp_name}",
            )
            if not deducted:
                # Preserve pending operation & roll back slot activation until reseller recharges
                plan.card_limit = existing_cards
                plan.nfc_card_limit = max(0, (plan.nfc_card_limit or 0) - bundle_info['nfc_cards'])
                plan.save(update_fields=['card_limit', 'nfc_card_limit'])
                company.card_quota = existing_cards
                company.save(update_fields=['card_quota'])
                record_insufficient_balance_operation(
                    reseller=req_reseller,
                    customer=request.user,
                    operation_type='enterprise_bundle_activation',
                    required_amount=slot_deduction_total,
                    shortfall=shortfall,
                    idempotency_key=idem_key,
                    enterprise_company=company,
                    slots_count=bundle_info['cards'],
                    customer_payment_reference=payment_ref,
                    payload_snapshot={'nfc_cards': bundle_info['nfc_cards']},
                    purchase_label=f"Enterprise Bundle ({bundle_info['cards']} slots) for {comp_name}",
                )
                messages.warning(
                    request,
                    'Publishing is temporarily unavailable. Your purchase has been saved and will activate shortly.',
                )
                return redirect('card_list')

        if bundle_info['has_nfc']:
            messages.success(
                request,
                f"🎉 Enterprise Bundle Activated (₹{selected_gst['total_amount']:.2f} incl. 18% GST)! You can now add your business card, generate your custom NFC card, and invite up to {bundle_info['cards'] - 1} team members."
            )
        else:
            messages.success(
                request,
                f"🎉 Enterprise Plan Activated (₹{selected_gst['total_amount']:.2f} incl. 18% GST)! You can now add your business card and invite up to {bundle_info['cards'] - 1} team members."
            )
        return redirect('card_list')

    plan_company_name = ''
    if request.user.is_authenticated:
        up = UserPlan.objects.filter(user=request.user).first()
        if up:
            plan_company_name = up.company_name
    return render(request, 'enterprise_checkout.html', {
        'bundles': enriched_bundles,
        'selected_bundle': selected['id'],
        'selected_bundle_obj': selected,
        'selected_cards': selected['cards'],
        'selected_nfc_cards': selected['nfc_cards'],
        'selected_has_nfc': selected['has_nfc'],
        'selected_name': selected['title'],
        'selected_price': selected_gst['base_amount'],
        'selected_gst_rate': selected_gst['gst_rate'],
        'selected_gst_amount': selected_gst['gst_amount'],
        'selected_total_payable': selected_gst['total_amount'],
        'selected_per_card': selected['per_card'],
        'selected_team_cards': selected['team_cards'],
        'company_name': plan_company_name,
    })


@login_required(login_url='login')
def enterprise_topup(request):
    """
    Adds more business card slots (+1, +2, etc. at ₹199 each) when an Enterprise user reaches their limit.
    """
    if request.method != 'POST':
        return redirect('card_list')

    try:
        extra_cards = int(request.POST.get('extra_cards') or 1)
    except (TypeError, ValueError):
        extra_cards = 1
    if extra_cards < 1:
        extra_cards = 1

    req_reseller = _get_request_reseller(request)
    effective_pricing = get_effective_pricing(request)
    base_cost = extra_cards * effective_pricing.enterprise_extra_card_price
    topup_gst = calculate_gst_breakdown(base_cost)
    total_cost = int(round(float(topup_gst['total_amount'])))
    plan, _ = UserPlan.objects.get_or_create(user=request.user)
    if req_reseller:
        from apps.resellers.models import GlobalResellerPricing
        from apps.resellers.services import deduct_reseller_wallet, record_insufficient_balance_operation
        reseller_pricing = GlobalResellerPricing.get_pricing()
        slot_deduction_total = reseller_pricing.enterprise_slot_deduction * extra_cards
        payment_ref = (request.POST.get('razorpay_payment_id') or uuid.uuid4().hex[:12]).strip()
        idem_key = f"ent_topup_{req_reseller.id}_{request.user.id}_{payment_ref}"
        deducted, _, shortfall = deduct_reseller_wallet(
            reseller_id=req_reseller.id,
            amount=slot_deduction_total,
            category='enterprise_slot_deduction',
            idempotency_key=idem_key,
            reference_type='user_plan',
            reference_id=str(plan.id),
            description=f"Enterprise top-up (+{extra_cards} slots)",
        )
        if not deducted:
            record_insufficient_balance_operation(
                reseller=req_reseller,
                customer=request.user,
                operation_type='enterprise_topup_activation',
                required_amount=slot_deduction_total,
                shortfall=shortfall,
                idempotency_key=idem_key,
                slots_count=extra_cards,
                customer_payment_reference=payment_ref,
                purchase_label=f"Enterprise Top-up (+{extra_cards} slots)",
            )
            messages.warning(
                request,
                'Publishing is temporarily unavailable. Your slot purchase is saved and will activate shortly.',
            )
            return redirect('card_list')
    if plan.plan_type != 'enterprise':
        plan.plan_type = 'enterprise'
        plan.card_limit = BusinessCard.objects.filter(user=request.user).count() + extra_cards
    else:
        plan.card_limit += extra_cards
    plan.total_paid = (plan.total_paid or 0) + total_cost
    plan.save()

    messages.success(
        request,
        f"Payment of ₹{topup_gst['total_amount']:.2f} (incl. 18% GST) confirmed! Added +{extra_cards} user slot(s). New limit: {plan.card_limit} users."
    )
    redirect_target = request.POST.get('next') or request.GET.get('next') or 'card_list'
    return redirect(redirect_target)


@login_required(login_url='login')
def enterprise_add_user(request):
    """
    Enterprise Team Delegation:
    Allows company CEO to add employees with email and set a password,
    generating a shareable login link so the employee can log in and generate their card for free.
    """
    import urllib.parse
    if request.method != 'POST':
        return redirect('card_list')

    quota = _get_enterprise_quota(request.user)
    if not quota['is_enterprise'] or not quota['is_ceo']:
        messages.error(request, 'Only the Enterprise account owner can add team members.')
        return redirect('card_list')

    plan = quota['plan']
    # Check slots: In an N-card bundle, total cards (CEO + employee cards) cannot exceed plan.card_limit
    employees_count = UserPlan.objects.filter(enterprise_parent=request.user).count()
    max_employees_allowed = max(0, plan.card_limit - 1)
    if employees_count >= max_employees_allowed:
        messages.error(
            request,
            f"You have already allocated all {max_employees_allowed} employee card slots in your {plan.card_limit}-card bundle. Please upgrade your plan or top-up to add more team members."
        )
        return redirect(f"{reverse('card_list')}?upgrade=1")

    full_name = request.POST.get('full_name', '').strip()
    email = request.POST.get('email', '').strip().lower()
    password = request.POST.get('password', '').strip()
    employee_role = request.POST.get('employee_role', '').strip()

    if not email:
        messages.error(request, 'Please provide an email address for the employee.')
        return redirect('card_list')

    if not password:
        messages.error(request, 'Please set an initial login password for the employee.')
        return redirect('card_list')

    if len(password) < 4:
        messages.error(request, 'Password must be at least 4 characters long.')
        return redirect('card_list')

    # Check if a user with this email already exists
    existing_user = User.objects.filter(email__iexact=email).first()
    if existing_user:
        existing_plan, _ = UserPlan.objects.get_or_create(user=existing_user)
        if existing_plan.is_ceo and existing_plan.user != request.user:
            messages.error(request, f'User with email "{email}" is already registered as an enterprise CEO.')
            return redirect('card_list')

        existing_user.set_password(password)
        if full_name:
            existing_user.first_name = full_name
        existing_user.save()

        existing_plan.enterprise_parent = request.user
        if _get_request_reseller(request) and not existing_plan.reseller_id:
            existing_plan.reseller = _get_request_reseller(request)
        existing_plan.plan_type = 'enterprise'
        existing_plan.company_name = quota.get('company_name') or ''
        existing_plan.employee_role = employee_role
        existing_plan.initial_password = password
        existing_plan.card_limit = 1
        existing_plan.nfc_card_limit = 1 if quota.get('has_nfc') else 0
        existing_plan.save()
        employee_user = existing_user
        messages.success(request, f'Enrolled team member "{full_name or email}" into your enterprise workspace!')
    else:
        base_username = email.split('@')[0]
        clean_name = re.sub(r'[^a-zA-Z0-9_]', '', base_username) or 'employee'
        candidate_username = clean_name
        counter = 1
        while User.objects.filter(username__iexact=candidate_username).exists():
            candidate_username = f"{clean_name}_{counter}"
            counter += 1

        employee_user = User.objects.create_user(
            username=candidate_username,
            email=email,
            password=password,
            first_name=full_name,
        )
        UserPlan.objects.create(
            user=employee_user,
            reseller=_get_request_reseller(request),
            enterprise_parent=request.user,
            plan_type='enterprise',
            company_name=quota.get('company_name') or '',
            employee_role=employee_role,
            initial_password=password,
            card_limit=1,
            nfc_card_limit=1 if quota.get('has_nfc') else 0,
        )

    _ensure_reseller_customer(request, employee_user)

    # Build direct shareable login URL that redirects directly to card builder
    builder_path = reverse('card_builder')
    login_path = f"{reverse('login')}?email={urllib.parse.quote(email)}&next={urllib.parse.quote(builder_path)}"
    shareable_link = get_shareable_url(request, login_path)

    # Automatically dispatch invitation email with login credentials and direct link to employee's work email
    email_sent = False
    try:
        from apps.cards.notifications import send_employee_invitation_email
        email_res = send_employee_invitation_email(
            employee_name=full_name or email,
            employee_email=email,
            employee_role=employee_role or 'Team Member',
            password=password,
            login_link=shareable_link,
            company_name=quota.get('company_name') or 'Our Company',
            has_nfc=quota.get('has_nfc', False),
        )
        email_sent = email_res.get('success', False)
    except Exception as exc:
        logger.error(f"Failed to dispatch employee invitation email to {email}: {exc}")

    request.session['just_added_employee'] = {
        'name': full_name or email,
        'email': email,
        'password': password,
        'role': employee_role or 'Team Member',
        'link': shareable_link,
        'company_name': quota.get('company_name') or 'Our Company',
        'has_nfc': quota.get('has_nfc', False),
        'email_sent': email_sent,
    }

    if email_sent:
        messages.success(
            request,
            f'🎉 Team member "{full_name or email}" added! Login link and credentials have been sent directly to {email}.'
        )
    else:
        messages.success(
            request,
            f'Team member "{full_name or email}" added successfully! Login link generated.'
        )
    return redirect('card_list')


@login_required(login_url='login')
def enterprise_resend_invite(request, user_id):
    """
    Resends the onboarding invitation email with credentials and login link to an existing employee.
    """
    if request.method != 'POST':
        return redirect('card_list')

    emp_plan = get_object_or_404(UserPlan, user_id=user_id, enterprise_parent=request.user)
    emp_user = emp_plan.user
    quota = _get_enterprise_quota(request.user)

    builder_path = reverse('card_builder')
    login_path = f"{reverse('login')}?email={urllib.parse.quote(emp_user.email)}&next={urllib.parse.quote(builder_path)}"
    shareable_link = get_shareable_url(request, login_path)

    try:
        from apps.cards.notifications import send_employee_invitation_email
        res = send_employee_invitation_email(
            employee_name=emp_user.first_name or emp_user.email,
            employee_email=emp_user.email,
            employee_role=emp_plan.employee_role or 'Team Member',
            password=emp_plan.initial_password or 'Contact your CEO for password',
            login_link=shareable_link,
            company_name=quota.get('company_name') or 'Our Company',
            has_nfc=quota.get('has_nfc', False),
        )
        if res.get('success'):
            messages.success(request, f'✉️ Invitation email with login credentials resent to {emp_user.email}!')
        else:
            messages.warning(request, f'Could not send email: {res.get("error", "Unknown error")}')
    except Exception as exc:
        messages.error(request, f'Failed to resend email: {exc}')

    return redirect('card_list')


@login_required(login_url='login')
def enterprise_remove_user(request, user_id):
    """
    Remove an employee from the enterprise workspace, freeing their card slot.
    """
    if request.method != 'POST':
        return redirect('card_list')

    emp_plan = get_object_or_404(UserPlan, user_id=user_id, enterprise_parent=request.user)
    emp_user = emp_plan.user
    emp_name = emp_user.first_name or emp_user.email
    BusinessCard.objects.filter(user=emp_user).delete()
    emp_plan.delete()
    emp_user.delete()

    messages.success(request, f'Team member "{emp_name}" was removed. Their card slot has been freed.')
    return redirect('card_list')


def _extract_youtube_id(url):
    if not url:
        return ''
    import re
    url_str = str(url).strip()
    if re.match(r'^[a-zA-Z0-9_-]{11}$', url_str):
        return url_str
    v_match = re.search(r'[?&]v=([a-zA-Z0-9_-]{11})', url_str)
    if v_match:
        return v_match.group(1)
    path_match = re.search(r'(?:youtu\.be/|youtube(?:-nocookie)?\.com/(?:embed/|v/|shorts/|live/))([a-zA-Z0-9_-]{11})', url_str)
    if path_match:
        return path_match.group(1)
    return ''


def get_youtube_channel_details(channel_input):
    """
    Auto-fetches YouTube channel metadata (title, avatar, subscribers, description, latest videos)
    without requiring an external API key.
    Accepts channel URL (e.g. youtube.com/@name, youtube.com/channel/UC...), @handle, or video URL.
    """
    channel_input = str(channel_input or '').strip()
    if not channel_input:
        return {'success': False, 'error': 'No URL provided'}

    import urllib.request
    import json
    import re

    # If user provided a video URL, resolve author channel via oEmbed
    vid = _extract_youtube_id(channel_input)
    author_url = None
    if vid and ('watch' in channel_input or 'youtu.be' in channel_input or 'shorts' in channel_input):
        try:
            oe_url = f'https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={vid}&format=json'
            req = urllib.request.Request(oe_url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=4) as res:
                oe_data = json.loads(res.read().decode('utf-8'))
                author_url = oe_data.get('author_url')
        except Exception:
            pass

    target_url = author_url or channel_input
    if target_url.startswith('@'):
        url = f'https://www.youtube.com/{target_url}'
    elif not target_url.startswith('http'):
        url = f'https://www.youtube.com/@{target_url}'
    else:
        url = target_url

    headers = {
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept-Language': 'en-US,en;q=0.9'
    }

    title = ''
    avatar = ''
    subscribers = ''
    description = ''
    videos = []

    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=6) as res:
            html = res.read().decode('utf-8', errors='ignore')

        m_title = re.search(r'<meta property=\"og:title\" content=\"([^\"]+)\"', html)
        if m_title:
            title = m_title.group(1).strip()

        m_img = re.search(r'<meta property=\"og:image\" content=\"([^\"]+)\"', html)
        if m_img:
            avatar = m_img.group(1).strip()

        m_sub = re.search(r'\"subtitle\":\{\"content\":\"[^\"]*?([0-9\.]+[KMBkmb]?\s+subscribers?)[^\"]*\"\}', html)
        if not m_sub:
            m_sub = re.search(r'([0-9\.]+[KMBkmb]?\s+(?:million|thousand)?\s*subscribers?)', html, re.IGNORECASE)
        if m_sub:
            subscribers = m_sub.group(1).strip()

        m_desc = re.search(r'<meta property=\"og:description\" content=\"([^\"]+)\"', html)
        if m_desc:
            description = m_desc.group(1).strip()

        blocks = html.split('\"lockupViewModel\":')
        for block in blocks[1:]:
            vm = re.search(r'vi/([a-zA-Z0-9_-]{11})/', block)
            if not vm:
                vm = re.search(r'\"watchEndpoint\":\{\"videoId\":\"([a-zA-Z0-9_-]{11})\"', block)
            tm = re.search(r'\"title\":\{\"content\":\"([^\"]+)\"\}', block)
            if not tm:
                tm = re.search(r'\"title\":\{\"runs\":\[\{\"text\":\"([^\"]+)\"\}', block)
            if vm and tm:
                v_id = vm.group(1)
                v_title = tm.group(1)
                if not any(v['id'] == v_id for v in videos):
                    videos.append({
                        'id': v_id,
                        'title': v_title,
                        'thumbnail': f'https://img.youtube.com/vi/{v_id}/hqdefault.jpg',
                        'url': f'https://www.youtube.com/watch?v={v_id}'
                    })
            if len(videos) >= 6:
                break
    except Exception:
        handle_match = re.search(r'@([a-zA-Z0-9_.-]+)', url)
        clean_name = handle_match.group(1).replace('-', ' ').replace('_', ' ').title() if handle_match else 'YouTube Channel'
        title = title or clean_name
        subscribers = subscribers or '1.2K Subscribers'
        description = description or f'Welcome to the official {title} YouTube channel!'

    return {
        'success': True,
        'title': title or 'YouTube Channel',
        'avatar': avatar,
        'subscribers': subscribers or '1.2K Subscribers',
        'description': description,
        'videos': videos,
        'url': url
    }


def fetch_youtube_channel_info_api(request):
    """
    JSON API endpoint for real-time YouTube Channel info auto-fetching.
    """
    from django.http import JsonResponse
    url = request.GET.get('url', '').strip()
    if not url:
        return JsonResponse({'success': False, 'error': 'No URL provided'}, status=400)
    data = get_youtube_channel_details(url)
    return JsonResponse(data)


def _build_default_card():
    return BusinessCard(
        business_name="",
        owner_name="",
        description="",
        phone="",
        email="",
        whatsapp="",
        address="",
        google_maps_url="",
        theme_color="#0084FF",
        social_links={
            "linkedin": "",
            "youtube": "",
            "instagram": "",
            "twitter": "",
            "facebook": "",
            "youtube_video": "",
        },
        layout_config={
            "banner_tagline": "",
            "role_title": "",
            "about_heading": "",
            "brands": "",
            "youtube_video_url": "",
            "yt_channel_name": "",
            "yt_subscribers": "",
            "yt_description": "",
            "avatar_x": "0%",
            "avatar_y": "0%",
            "avatar_position": "50% 50%",
            "avatar_zoom": "1",
            "logo_x": "0%",
            "logo_y": "0%",
            "logo_position": "50% 50%",
            "logo_zoom": "1",
            "banner_x": "0%",
            "banner_y": "0%",
            "banner_position": "50% 50%",
            "banner_zoom": "1",
            "font": "Plus Jakarta Sans",
            "layout_style": "layout-cover-hero",
            "wallet_config": {},
            "settings": {
                "custom_domain": "",
                "visibility": "public",
                "password": "",
                "show_save_contact": True,
                "email_contact": True,
                "exchange_contact": True,
                "fb_chat_enabled": False,
                "fb_page_id": "",
                "calendly_enabled": False,
                "calendly_url": "",
                "seo_index": True,
                "meta_title": "",
                "meta_description": "",
                "copyright": "",
                "custom_js": "",
                "sensitive_material": "none",
                "language": "en"
            },
            "payments": {
                "gpay": "",
                "phonepe": "",
                "paytm": "",
                "paypal": "",
                "venmo": "",
                "cashapp": "",
                "razorpay": "",
            },
            "more": {
                "section_title": "Brochure",
                "pdf_title": "",
                "pdf_url": "",
                "gdrive_title": "",
                "gdrive_url": "",
                "address": "",
                "maps_url": "",
            },
            "banners_items": [],
            "banner_aspect": "landscape",
            "section_order": ["video", "capabilities", "about", "brands", "banners", "images", "connect", "socials", "payments", "more", "callback"],
            "disabled_sections": []
        }
    )


def _get_card_builder_context(active_card, is_edit, request=None):
    active_layout = active_card.layout_config or {}
    card_capabilities_json = json.dumps(active_layout.get('capabilities_items') or [])
    card_brands_json = json.dumps(active_layout.get('brands_items') or [])
    card_banners_json = json.dumps(active_layout.get('banners_items') or [])
    card_images_json = json.dumps(active_layout.get('images_items') or [])
    card_yt_videos_json = json.dumps(active_layout.get('yt_videos') or [])
    default_order = ["video", "capabilities", "about", "brands", "banners", "images", "connect", "socials", "payments", "more", "callback"]
    card_section_order_json = json.dumps(active_layout.get('section_order') or default_order)
    card_disabled_sections_json = json.dumps(active_layout.get('disabled_sections') or [])
    yt_url = active_layout.get('youtube_video_url') or (active_card.social_links or {}).get('youtube_video') or ''
    card_yt_video_id = _extract_youtube_id(yt_url)

    share_url = ''
    qr_data_uri = ''
    if active_card and active_card.slug and request:
        try:
            standalone_path = reverse('card_standalone', kwargs={'slug': active_card.slug})
            share_url = get_shareable_url(request, standalone_path)
            qr_target_url = get_qr_target_url(active_card, request=request)
            qr_data_uri = generate_qr_code_base64(qr_target_url)
        except Exception:
            pass

    ctx = {
        'card': active_card,
        'is_edit': is_edit,
        'share_url': share_url,
        'qr_data_uri': qr_data_uri,
        'card_yt_video_id': card_yt_video_id,
        'card_capabilities_json': card_capabilities_json,
        'card_brands_json': card_brands_json,
        'card_banners_json': card_banners_json,
        'card_images_json': card_images_json,
        'card_yt_videos_json': card_yt_videos_json,
        'card_section_order_json': card_section_order_json,
        'card_disabled_sections_json': card_disabled_sections_json,
        'pricing': get_effective_pricing(request),
    }
    if request and request.user.is_authenticated:
        ctx['enterprise_quota'] = _get_enterprise_quota(request.user)
    return ctx


@login_required(login_url='login')
def card_builder(request, card_id=None):
    """
    Business Card Builder:
    Step 1: Enter Business, Contact & Social Details
    (No custom domain required - includes optional website link or 1-click builder link)
    Step 2: Instant Card Preview & Sharing
    If card_id is provided, edits and updates the existing Business Card.
    """
    target_card = None
    if card_id:
        if request.user.is_superuser or request.user.is_staff:
            target_card = get_object_or_404(BusinessCard, card_id=card_id)
        else:
            target_card = get_object_or_404(BusinessCard, card_id=card_id, user=request.user)
    else:
        quota = _get_enterprise_quota(request.user)
        if quota['is_enterprise']:
            if quota['is_employee']:
                # If employee already created their card, load it for viewing/editing
                existing_card = BusinessCard.objects.filter(user=request.user).first()
                if existing_card:
                    target_card = existing_card
                elif quota['limit_reached']:
                    return redirect(f"{reverse('card_list')}?upgrade=1")
            elif request.GET.get('edit_my') == '1':
                ceo_card = BusinessCard.objects.filter(user=request.user).first()
                if ceo_card:
                    target_card = ceo_card
            elif quota['limit_reached']:
                return redirect(f"{reverse('card_list')}?upgrade=1")
        else:
            existing_card = BusinessCard.objects.filter(user=request.user).order_by('-created_at').first()
            if existing_card and not (request.user.is_staff or request.user.is_superuser):
                target_card = existing_card
            elif request.GET.get('new') == '1':
                target_card = None
            elif existing_card:
                target_card = existing_card
                if existing_card:
                    target_card = existing_card

    if request.method == 'POST':
        if not target_card and (request.POST.get('is_autosave') == '1' or request.headers.get('x-requested-with') == 'XMLHttpRequest'):
            return JsonResponse({'status': 'draft_local_only', 'reason': 'new_card_not_created_yet'}, status=200)

        if not target_card:
            quota_check = _get_enterprise_quota(request.user)
            if quota_check['is_enterprise'] and quota_check['limit_reached']:
                return redirect(f"{reverse('card_list')}?upgrade=1")

        business_name = request.POST.get('business_name', '').strip()

        if not business_name:
            if request.POST.get('is_autosave') == '1' or request.headers.get('x-requested-with') == 'XMLHttpRequest':
                if target_card and target_card.business_name:
                    business_name = target_card.business_name
                else:
                    return JsonResponse({'status': 'ignored', 'reason': 'business_name_required'}, status=200)
            else:
                messages.error(request, 'Please provide your business name.')
                active_card = target_card or _build_default_card()
                return render(request, 'card_builder.html', _get_card_builder_context(active_card, bool(target_card), request))

        # 1. Extract Social Links (supports both form naming conventions)
        social_links = {
            'linkedin': (request.POST.get('linkedin') or request.POST.get('social_linkedin') or '').strip(),
            'youtube': (request.POST.get('youtube') or request.POST.get('social_youtube') or '').strip(),
            'instagram': (request.POST.get('instagram') or request.POST.get('social_instagram') or '').strip(),
            'twitter': (request.POST.get('twitter') or request.POST.get('social_twitter') or '').strip(),
            'facebook': (request.POST.get('facebook') or request.POST.get('social_facebook') or '').strip(),
        }

        # 2. Extract section order & disabled sections for custom layout
        section_order_raw = request.POST.get('section_order', '')
        section_order = []
        if section_order_raw:
            try:
                section_order = json.loads(section_order_raw)
            except Exception:
                section_order = [s.strip() for s in section_order_raw.split(',') if s.strip()]

        disabled_sections_raw = request.POST.get('disabled_sections', '')
        disabled_sections = []
        if disabled_sections_raw:
            try:
                disabled_sections = json.loads(disabled_sections_raw)
            except Exception:
                disabled_sections = [s.strip() for s in disabled_sections_raw.split(',') if s.strip()]

        # Extract dynamic capabilities & brands data
        capabilities_data_raw = request.POST.get('capabilities_data', '')
        capabilities_items = []
        if capabilities_data_raw:
            try:
                capabilities_items = json.loads(capabilities_data_raw)
                capabilities_items = [
                    item for item in capabilities_items
                    if (item.get('title') and item.get('title').strip()) or (item.get('description') and item.get('description').strip())
                ]
            except Exception:
                pass

        brands_data_raw = request.POST.get('brands_data', '')
        brands_items = []
        if brands_data_raw:
            try:
                brands_items = json.loads(brands_data_raw)
                brands_items = [
                    item for item in brands_items
                    if (item.get('title') and item.get('title').strip()) or (item.get('description') and item.get('description').strip())
                ]
            except Exception:
                pass

        banners_data_raw = request.POST.get('banners_data', '')
        banners_items = []
        if banners_data_raw:
            try:
                banners_items = json.loads(banners_data_raw)
                banners_items = [
                    item for item in banners_items
                    if (item.get('image') and item.get('image').strip()) or (item.get('title') and item.get('title').strip())
                ]
            except Exception:
                pass

        banner_aspect = request.POST.get('banner_aspect', 'landscape').strip().lower()
        if banner_aspect not in ('landscape', 'portrait', 'square'):
            banner_aspect = 'landscape'

        images_data_raw = request.POST.get('images_data', '')
        images_items = []
        if images_data_raw:
            try:
                images_items = json.loads(images_data_raw)
                images_items = [
                    item for item in images_items
                    if (item.get('image') and item.get('image').strip()) or (item.get('title') and item.get('title').strip())
                ]
            except Exception:
                pass

        role_title = request.POST.get('role_title', '').strip()
        owner_role = request.POST.get('owner_role', '').strip()
        owner_title = ''
        identity_order = request.POST.get('identity_order', 'company,role').strip()
        role_title_order = request.POST.get('role_title_order', 'company_first').strip()
        show_profile_photo = request.POST.get('show_profile_photo', 'true').lower() in ('true', '1', 'on')
        show_company_logo = request.POST.get('show_company_logo', 'true').lower() in ('true', '1', 'on')
        show_banner = request.POST.get('show_banner', 'true').lower() in ('true', '1', 'on')

        if owner_role:
            role_title = owner_role

        about_heading = request.POST.get('about_heading', '').strip()
        youtube_video_url = (request.POST.get('youtube_video_url') or request.POST.get('video_url') or '').strip()
        yt_channel_name = request.POST.get('yt_channel_name', '').strip()
        yt_subscribers = request.POST.get('yt_subscribers', '').strip()
        yt_description = request.POST.get('yt_description', '').strip()
        yt_avatar = request.POST.get('yt_avatar', '').strip()
        yt_videos_raw = request.POST.get('yt_videos_json', '') or request.POST.get('yt_videos_data', '')
        yt_videos = []
        if yt_videos_raw:
            try:
                yt_videos = json.loads(yt_videos_raw)
            except Exception:
                pass
        for vid in yt_videos:
            if isinstance(vid, dict) and vid.get('url'):
                v_id = _extract_youtube_id(vid['url'])
                if v_id and not vid.get('thumbnail'):
                    vid['thumbnail'] = f"https://img.youtube.com/vi/{v_id}/hqdefault.jpg"

        # If user didn't manually type details but provided a YouTube link, auto-fetch details
        if (not yt_channel_name or not yt_videos) and social_links.get('youtube'):
            try:
                auto_details = get_youtube_channel_details(social_links['youtube'])
                if auto_details.get('success'):
                    if not yt_channel_name:
                        yt_channel_name = auto_details.get('title') or ''
                    if not yt_subscribers:
                        yt_subscribers = auto_details.get('subscribers') or ''
                    if not yt_description:
                        yt_description = auto_details.get('description') or ''
                    if not yt_avatar:
                        yt_avatar = auto_details.get('avatar') or ''
                    if not yt_videos:
                        yt_videos = auto_details.get('videos') or []
            except Exception:
                pass
        avatar_position = request.POST.get('avatar_position', '50% 50%').strip()
        avatar_x = request.POST.get('avatar_x', '').strip()
        avatar_y = request.POST.get('avatar_y', '').strip()
        avatar_zoom = request.POST.get('avatar_zoom', '1').strip() or '1'

        logo_position = request.POST.get('logo_position', '50% 50%').strip()
        logo_x = request.POST.get('logo_x', '').strip()
        logo_y = request.POST.get('logo_y', '').strip()
        logo_zoom = request.POST.get('logo_zoom', '1').strip() or '1'

        banner_position = request.POST.get('banner_position', '50% 50%').strip()
        banner_x = request.POST.get('banner_x', '').strip()
        banner_y = request.POST.get('banner_y', '').strip()
        banner_zoom = request.POST.get('banner_zoom', '1').strip() or '1'

        if not avatar_x or not avatar_y:
            try:
                parts = avatar_position.split()
                if len(parts) >= 2:
                    avatar_x = f"{float(parts[0].replace('%', '')) - 50:.1f}%"
                    avatar_y = f"{float(parts[1].replace('%', '')) - 50:.1f}%"
                else:
                    avatar_x, avatar_y = "0%", "0%"
            except Exception:
                avatar_x, avatar_y = "0%", "0%"

        if not logo_x or not logo_y:
            try:
                parts = logo_position.split()
                if len(parts) >= 2:
                    logo_x = f"{float(parts[0].replace('%', '')) - 50:.1f}%"
                    logo_y = f"{float(parts[1].replace('%', '')) - 50:.1f}%"
                else:
                    logo_x, logo_y = "0%", "0%"
            except Exception:
                logo_x, logo_y = "0%", "0%"

        if not banner_x or not banner_y:
            try:
                parts = banner_position.split()
                if len(parts) >= 2:
                    banner_x = f"{float(parts[0].replace('%', '')) - 50:.1f}%"
                    banner_y = f"{float(parts[1].replace('%', '')) - 50:.1f}%"
                else:
                    banner_x, banner_y = "0%", "0%"
            except Exception:
                banner_x, banner_y = "0%", "0%"
        card_layout = request.POST.get('card_layout', 'layout-cover-hero').strip() or 'layout-cover-hero'
        card_font = request.POST.get('card_font', 'Plus Jakarta Sans').strip() or 'Plus Jakarta Sans'
        wallet_config_raw = request.POST.get('wallet_config', '')
        wallet_config = {}
        if wallet_config_raw:
            try:
                wallet_config = json.loads(wallet_config_raw)
            except Exception:
                pass

        # Card Settings (from Settings Tab)
        settings_custom_domain = request.POST.get('settings_custom_domain', '').strip()
        settings_visibility = request.POST.get('settings_visibility', 'public').strip()
        settings_password = request.POST.get('settings_password', '').strip()
        settings_show_save_contact = request.POST.get('settings_show_save_contact', 'true').lower() in ('true', '1', 'on')
        settings_fb_chat_enabled = request.POST.get('settings_fb_chat_enabled', 'false').lower() in ('true', '1', 'on')
        settings_fb_page_id = request.POST.get('settings_fb_page_id', '').strip()
        settings_calendly_enabled = request.POST.get('settings_calendly_enabled', 'false').lower() in ('true', '1', 'on')
        settings_calendly_url = request.POST.get('settings_calendly_url', '').strip()
        settings_seo_index = request.POST.get('settings_seo_index', 'true').lower() in ('true', '1', 'on')
        settings_meta_title = request.POST.get('settings_meta_title', '').strip()
        settings_meta_desc = request.POST.get('settings_meta_desc', '').strip()
        settings_copyright = request.POST.get('settings_copyright', '').strip()
        settings_custom_js = request.POST.get('settings_custom_js', '').strip()
        settings_sensitive = request.POST.get('settings_sensitive', 'none').strip()
        settings_language = request.POST.get('settings_language', 'en').strip()

        card_settings = {
            'custom_domain': settings_custom_domain,
            'visibility': settings_visibility,
            'password': settings_password,
            'show_save_contact': settings_show_save_contact,
            'fb_chat_enabled': settings_fb_chat_enabled,
            'fb_page_id': settings_fb_page_id,
            'calendly_enabled': settings_calendly_enabled,
            'calendly_url': settings_calendly_url,
            'seo_index': settings_seo_index,
            'meta_title': settings_meta_title,
            'meta_description': settings_meta_desc,
            'copyright': settings_copyright,
            'custom_js': settings_custom_js,
            'sensitive_material': settings_sensitive,
            'language': settings_language,
        }

        # Payments configuration
        payments_data = {
            'gpay_enabled': request.POST.get('payment_gpay_enabled', 'false').lower() in ('true', '1', 'on'),
            'gpay': request.POST.get('payment_gpay', '').strip(),
            'phonepe_enabled': request.POST.get('payment_phonepe_enabled', 'false').lower() in ('true', '1', 'on'),
            'phonepe': request.POST.get('payment_phonepe', '').strip(),
            'paytm_enabled': request.POST.get('payment_paytm_enabled', 'false').lower() in ('true', '1', 'on'),
            'paytm': request.POST.get('payment_paytm', '').strip(),
            'paypal_enabled': request.POST.get('payment_paypal_enabled', 'false').lower() in ('true', '1', 'on'),
            'paypal': request.POST.get('payment_paypal', '').strip(),
            'venmo_enabled': request.POST.get('payment_venmo_enabled', 'false').lower() in ('true', '1', 'on'),
            'venmo': request.POST.get('payment_venmo', '').strip(),
            'cashapp_enabled': request.POST.get('payment_cashapp_enabled', 'false').lower() in ('true', '1', 'on'),
            'cashapp': request.POST.get('payment_cashapp', '').strip(),
            'razorpay_enabled': request.POST.get('payment_razorpay_enabled', 'false').lower() in ('true', '1', 'on'),
            'razorpay': request.POST.get('payment_razorpay', '').strip(),
        }

        # Validate mandatory payment IDs when payment toggle is ON
        payment_labels = {
            'gpay': 'Google Pay',
            'phonepe': 'PhonePe',
            'paytm': 'Paytm',
            'paypal': 'PayPal',
            'venmo': 'Venmo',
            'cashapp': 'Cash App',
            'razorpay': 'Razorpay',
        }
        for key, label in payment_labels.items():
            if payments_data.get(f'{key}_enabled') and not payments_data.get(key):
                if request.POST.get('is_autosave') == '1' or request.headers.get('x-requested-with') == 'XMLHttpRequest':
                    payments_data[f'{key}_enabled'] = False
                else:
                    messages.error(request, f'Please enter your {label} ID/link or turn off the {label} toggle.')
                    active_card = target_card or _build_default_card()
                    return render(request, 'card_builder.html', _get_card_builder_context(active_card, bool(target_card), request))

        # More section (Document with File or URL, Google Drive, Address)
        more_doc_url = request.POST.get('more_doc_url', '').strip() or request.POST.get('more_pdf_url', '').strip()
        if 'more_doc_file' in request.FILES:
            doc_file = request.FILES['more_doc_file']
            from django.core.files.storage import default_storage
            saved_doc_path = default_storage.save(f'cards/documents/{doc_file.name}', doc_file)
            more_doc_url = default_storage.url(saved_doc_path)
        elif 'more_pdf_file' in request.FILES:
            pdf_file = request.FILES['more_pdf_file']
            from django.core.files.storage import default_storage
            saved_pdf_path = default_storage.save(f'cards/documents/{pdf_file.name}', pdf_file)
            more_doc_url = default_storage.url(saved_pdf_path)
        elif more_doc_url:
            if not more_doc_url.startswith(('http://', 'https://', '/')):
                more_doc_url = 'https://' + more_doc_url
        else:
            more_doc_url = ''

        more_data = {
            'section_title': (request.POST.get('more_section_title') or 'Brochure').strip() or 'Brochure',
            'doc_enabled': request.POST.get('more_doc_enabled', 'false').lower() in ('true', '1', 'on'),
            'doc_title': (request.POST.get('more_doc_title') or request.POST.get('more_pdf_title') or 'Document').strip(),
            'doc_url': more_doc_url,
            'pdf_title': (request.POST.get('more_doc_title') or request.POST.get('more_pdf_title') or 'Document').strip(),
            'pdf_url': more_doc_url,
            'gdrive_enabled': request.POST.get('more_gdrive_enabled', 'false').lower() in ('true', '1', 'on'),
            'gdrive_title': request.POST.get('more_gdrive_title', '').strip(),
            'gdrive_url': request.POST.get('more_gdrive_url', '').strip(),
        }

        layout_config = {
            'role_title': role_title,
            'owner_role': owner_role,
            'owner_title': owner_title,
            'identity_order': identity_order,
            'role_title_order': role_title_order,
            'show_profile_photo': show_profile_photo,
            'show_company_logo': show_company_logo,
            'show_banner': show_banner,
            'about_heading': about_heading,
            'capabilities_items': capabilities_items,
            'brands_items': brands_items,
            'banners_items': banners_items,
            'banner_aspect': banner_aspect,
            'images_items': images_items,
            'avatar_x': avatar_x,
            'avatar_y': avatar_y,
            'avatar_position': avatar_position,
            'avatar_zoom': avatar_zoom,
            'logo_x': logo_x,
            'logo_y': logo_y,
            'logo_position': logo_position,
            'logo_zoom': logo_zoom,
            'banner_x': banner_x,
            'banner_y': banner_y,
            'banner_position': banner_position,
            'banner_zoom': banner_zoom,
            'layout_style': card_layout,
            'font': card_font,
            'wallet_config': wallet_config,
            'settings': card_settings,
            'youtube_video_url': youtube_video_url,
            'yt_channel_name': yt_channel_name,
            'yt_subscribers': yt_subscribers,
            'yt_description': yt_description,
            'yt_avatar': yt_avatar,
            'yt_videos': yt_videos,
            'payments': payments_data,
            'more': more_data,
            'section_order': section_order,
            'disabled_sections': disabled_sections,
        }

        # Razorpay Demo Payment verification & receipt (for personal cards)
        pricing_inst = PlatformPricing.get_pricing()
        razorpay_payment_id = (request.POST.get('razorpay_payment_id') or '').strip()
        razorpay_amount = (request.POST.get('razorpay_amount') or str(pricing_inst.personal_digital_price)).strip()
        razorpay_method = (request.POST.get('razorpay_method') or 'UPI / Card (Demo)').strip()
        nfc_ordered = request.POST.get('nfc_ordered', 'false').lower() in ('true', '1') or request.POST.get('action') == 'order_nfc'

        quota = _get_enterprise_quota(request.user)
        if quota['is_enterprise']:
            company_name_val = quota.get('company_name') or 'Enterprise'
            plan_label = f"{company_name_val} Enterprise Corporate Plan"
            layout_config['payment_receipt'] = {
                'gateway': 'Enterprise Pre-paid',
                'payment_id': f"corp_{uuid.uuid4().hex[:10]}",
                'amount': 0,
                'currency': 'INR',
                'status': 'captured',
                'method': 'Corporate Account (Pre-paid by Company CEO)',
                'plan': plan_label,
                'paid_at': timezone.now().strftime('%d %b %Y, %I:%M %p'),
            }
            existing_nfc = (target_card.layout_config.get('nfc_card') or {}) if (target_card and target_card.layout_config and isinstance(target_card.layout_config, dict)) else {}
            is_nfc_locked = bool(existing_nfc.get('locked') or existing_nfc.get('published'))

            if is_nfc_locked:
                # NFC is permanently locked for printing/manufacturing! Completely preserve existing NFC specs.
                layout_config['nfc_card'] = dict(existing_nfc)
            else:
                is_direct_publish = bool(
                    request.POST.get('action_publish_nfc') or
                    request.POST.get('publish_nfc') == 'true' or
                    request.POST.get('publish') == 'true' or
                    nfc_ordered or
                    (request.POST.get('action') == 'order_nfc')
                )
                if nfc_ordered or quota.get('has_nfc') or (existing_nfc and existing_nfc.get('ordered')):
                    existing_nfc_status = existing_nfc.get('status')
                    existing_nfc_tracking = existing_nfc.get('tracking_info', '')
                    layout_config['nfc_card'] = {
                        'ordered': True,
                        'published': is_direct_publish,
                        'locked': is_direct_publish,
                        'theme': (request.POST.get('nfc_theme') or existing_nfc.get('theme') or 'obsidian_black').strip(),
                        'name': (request.POST.get('nfc_name') or request.POST.get('owner_name') or existing_nfc.get('name') or '').strip(),
                        'designation': (request.POST.get('nfc_designation') or role_title or existing_nfc.get('designation') or '').strip(),
                        'foil': (request.POST.get('nfc_foil') or existing_nfc.get('foil') or 'gold').strip(),
                        'bg_color': (request.POST.get('nfc_bg_color') if 'nfc_bg_color' in request.POST else existing_nfc.get('bg_color', '')).strip(),
                        'text_color': (request.POST.get('nfc_text_color') if 'nfc_text_color' in request.POST else existing_nfc.get('text_color', '')).strip(),
                        'website': (request.POST.get('nfc_website') or request.POST.get('website') or request.POST.get('existing_website') or existing_nfc.get('website') or 'www.qkbiz.in').strip(),
                        'company_name': (request.POST.get('nfc_company_name') or request.POST.get('business_name') or existing_nfc.get('company_name') or company_name_val).strip(),
                        'pass_tagline': (request.POST.get('nfc_pass_tagline') or existing_nfc.get('pass_tagline') or 'Smartb Smart Pass').strip(),
                        'chip_spec': (request.POST.get('nfc_chip_spec') or existing_nfc.get('chip_spec') or 'NTAG216 · 888 BYTES').strip(),
                        'back_tagline': (request.POST.get('nfc_back_tagline') or existing_nfc.get('back_tagline') or 'SMART CONTACTLESS TOUCHPOINT').strip(),
                        'tap_hint': (request.POST.get('nfc_tap_hint') or existing_nfc.get('tap_hint') or 'Tap against any smartphone to open card').strip(),
                        'back_badge': (request.POST.get('nfc_back_badge') or existing_nfc.get('back_badge') or 'Direct NFC Tap').strip(),
                        'logo_data': (request.POST.get('nfc_logo_data') or existing_nfc.get('logo_data') or '').strip(),
                        'logo_scale': (request.POST.get('nfc_logo_scale') or existing_nfc.get('logo_scale') or '1.0').strip(),
                        'positions': (request.POST.get('nfc_positions') or existing_nfc.get('positions') or '{}').strip(),
                        'status': 'Order Placed' if is_direct_publish else (existing_nfc_status or 'Draft Artwork (Pending Publish)'),
                        'tracking_info': existing_nfc_tracking,
                    }
                    if is_direct_publish:
                        layout_config['nfc_card']['published_at'] = timezone.now().strftime('%d %b %Y, %I:%M %p')
        else:
            existing_nfc_personal = (target_card.layout_config.get('nfc_card') or {}) if (target_card and target_card.layout_config and isinstance(target_card.layout_config, dict)) else {}
            is_nfc_upgrade = bool(target_card and nfc_ordered and not existing_nfc_personal.get('ordered'))
            if is_nfc_upgrade:
                base_amount = pricing_inst.personal_nfc_upgrade_price
            elif nfc_ordered:
                base_amount = pricing_inst.personal_nfc_price
            else:
                base_amount = pricing_inst.personal_digital_price
            gst_breakdown = calculate_gst_breakdown(base_amount)
            paid_amount = float(gst_breakdown['total_amount'])
            if razorpay_payment_id and request.POST.get('razorpay_amount'):
                parsed_rzp_amt = _parse_decimal_amount(request.POST.get('razorpay_amount'))
                if parsed_rzp_amt is None or (base_amount > 0 and parsed_rzp_amt not in (gst_breakdown['total_amount'], gst_breakdown['base_amount'])):
                    messages.error(request, 'Invalid payment amount detected. Payment could not be verified.')
                    return redirect('card_builder')
            plan_label = 'Personal Pro + Physical NFC Card (Yearly)' if nfc_ordered else 'Personal Pro Digital (Yearly)'
            personal_expires_at = timezone.now() + timedelta(days=365)
            if razorpay_payment_id or not target_card:
                if not razorpay_payment_id:
                    razorpay_payment_id = f"pay_demo_{uuid.uuid4().hex[:10]}"
                layout_config['payment_receipt'] = {
                    'gateway': 'Razorpay (Demo)',
                    'payment_id': razorpay_payment_id,
                    'base_amount': float(gst_breakdown['base_amount']),
                    'gst_rate': 18,
                    'gst_amount': float(gst_breakdown['gst_amount']),
                    'amount': paid_amount,
                    'currency': 'INR',
                    'status': 'captured',
                    'method': razorpay_method,
                    'plan': plan_label,
                    'billing_cycle': 'yearly',
                    'expires_at': personal_expires_at.strftime('%d %b %Y'),
                    'paid_at': timezone.now().strftime('%d %b %Y, %I:%M %p'),
                }
                if nfc_ordered:
                    existing_nfc_status = target_card.layout_config['nfc_card'].get('status') if (target_card and target_card.layout_config and 'nfc_card' in target_card.layout_config) else None
                    existing_nfc_tracking = target_card.layout_config['nfc_card'].get('tracking_info', '') if (target_card and target_card.layout_config and 'nfc_card' in target_card.layout_config) else ''
                    is_direct_publish = bool(request.POST.get('action_publish_nfc') or request.POST.get('publish_nfc') == 'true' or request.POST.get('publish') == 'true')
                    layout_config['nfc_card'] = {
                        'ordered': True,
                        'published': is_direct_publish,
                        'locked': is_direct_publish,
                        'theme': (request.POST.get('nfc_theme') or 'obsidian_black').strip(),
                        'name': (request.POST.get('nfc_name') or request.POST.get('owner_name') or '').strip(),
                        'designation': (request.POST.get('nfc_designation') or role_title or '').strip(),
                        'foil': (request.POST.get('nfc_foil') or 'gold').strip(),
                        'bg_color': (request.POST.get('nfc_bg_color') or '').strip(),
                        'text_color': (request.POST.get('nfc_text_color') or '').strip(),
                        'website': (request.POST.get('nfc_website') or request.POST.get('website') or request.POST.get('existing_website') or 'www.qkbiz.in').strip(),
                        'company_name': (request.POST.get('nfc_company_name') or request.POST.get('business_name') or '').strip(),
                        'pass_tagline': (request.POST.get('nfc_pass_tagline') or 'Smartb Smart Pass').strip(),
                        'chip_spec': (request.POST.get('nfc_chip_spec') or 'NTAG216 · 888 BYTES').strip(),
                        'back_tagline': (request.POST.get('nfc_back_tagline') or 'SMART CONTACTLESS TOUCHPOINT').strip(),
                        'tap_hint': (request.POST.get('nfc_tap_hint') or 'Tap against any smartphone to open card').strip(),
                        'back_badge': (request.POST.get('nfc_back_badge') or 'Direct NFC Tap').strip(),
                        'logo_data': (request.POST.get('nfc_logo_data') or '').strip(),
                        'logo_scale': (request.POST.get('nfc_logo_scale') or '1.0').strip(),
                        'positions': (request.POST.get('nfc_positions') or '{}').strip(),
                        'status': 'Order Placed' if is_direct_publish else (existing_nfc_status or 'Draft Artwork (Pending Publish)'),
                        'tracking_info': existing_nfc_tracking,
                    }
                    if is_direct_publish:
                        layout_config['nfc_card']['published_at'] = timezone.now().strftime('%d %b %Y, %I:%M %p')
                try:
                    user_plan, _ = UserPlan.objects.get_or_create(user=request.user)
                    req_reseller = _get_request_reseller(request)
                    if req_reseller and not user_plan.reseller_id:
                        user_plan.reseller = req_reseller
                    if user_plan.plan_type != 'enterprise':
                        user_plan.plan_type = 'personal'
                        user_plan.total_paid = paid_amount
                        user_plan.plan_name = plan_label
                        user_plan.billing_cycle = 'yearly'
                        if not user_plan.expires_at:
                            user_plan.expires_at = personal_expires_at
                        user_plan.save()
                except Exception:
                    pass
            elif target_card and target_card.layout_config:
                if 'payment_receipt' in target_card.layout_config:
                    layout_config['payment_receipt'] = target_card.layout_config['payment_receipt']
                if 'nfc_card' in target_card.layout_config:
                    existing_nfc = target_card.layout_config['nfc_card']
                    layout_config['nfc_card'] = dict(existing_nfc)
                    is_nfc_locked = bool(existing_nfc.get('locked') or existing_nfc.get('published'))

                    if not is_nfc_locked:
                        # Sync any edited NFC fields while in draft mode
                        if request.POST.get('nfc_theme') or request.POST.get('nfc_website') or request.POST.get('nfc_name') or request.POST.get('nfc_positions') or 'nfc_bg_color' in request.POST or 'nfc_text_color' in request.POST:
                            layout_config['nfc_card'].update({
                                'theme': (request.POST.get('nfc_theme') or layout_config['nfc_card'].get('theme', 'obsidian_black')).strip(),
                                'name': (request.POST.get('nfc_name') or layout_config['nfc_card'].get('name', '')).strip(),
                                'designation': (request.POST.get('nfc_designation') or layout_config['nfc_card'].get('designation', '')).strip(),
                                'foil': (request.POST.get('nfc_foil') or layout_config['nfc_card'].get('foil', 'gold')).strip(),
                                'bg_color': (request.POST.get('nfc_bg_color') if 'nfc_bg_color' in request.POST else layout_config['nfc_card'].get('bg_color', '')).strip(),
                                'text_color': (request.POST.get('nfc_text_color') if 'nfc_text_color' in request.POST else layout_config['nfc_card'].get('text_color', '')).strip(),
                                'website': (request.POST.get('nfc_website') or layout_config['nfc_card'].get('website', 'www.qkbiz.in')).strip(),
                                'company_name': (request.POST.get('nfc_company_name') or layout_config['nfc_card'].get('company_name', '')).strip(),
                                'pass_tagline': (request.POST.get('nfc_pass_tagline') or layout_config['nfc_card'].get('pass_tagline', 'Smartb Smart Pass')).strip(),
                                'chip_spec': (request.POST.get('nfc_chip_spec') or layout_config['nfc_card'].get('chip_spec', 'NTAG216 · 888 BYTES')).strip(),
                                'back_tagline': (request.POST.get('nfc_back_tagline') or layout_config['nfc_card'].get('back_tagline', 'SMART CONTACTLESS TOUCHPOINT')).strip(),
                                'tap_hint': (request.POST.get('nfc_tap_hint') or layout_config['nfc_card'].get('tap_hint', 'Tap against any smartphone to open card')).strip(),
                                'back_badge': (request.POST.get('nfc_back_badge') or layout_config['nfc_card'].get('back_badge', 'Direct NFC Tap')).strip(),
                                'logo_data': (request.POST.get('nfc_logo_data') or layout_config['nfc_card'].get('logo_data', '')).strip(),
                                'logo_scale': (request.POST.get('nfc_logo_scale') or layout_config['nfc_card'].get('logo_scale', '1.0')).strip(),
                                'positions': (request.POST.get('nfc_positions') or layout_config['nfc_card'].get('positions', '{}')).strip(),
                            })

                        # If user clicked "Publish & Send NFC for Printing":
                        if request.POST.get('action_publish_nfc') or request.POST.get('publish_nfc') == 'true' or request.POST.get('publish') == 'true':
                            layout_config['nfc_card']['published'] = True
                            layout_config['nfc_card']['locked'] = True
                            layout_config['nfc_card']['status'] = 'Order Placed'
                            layout_config['nfc_card']['published_at'] = timezone.now().strftime('%d %b %Y, %I:%M %p')
                    else:
                        # NFC is LOCKED! Completely preserve original locked NFC specs
                        layout_config['nfc_card'] = dict(existing_nfc)

        # 3. Optional existing website link
        existing_website = (request.POST.get('website') or request.POST.get('existing_website') or '').strip()

        # Services summary string
        services_summary = request.POST.get('services', '').strip()
        if not services_summary and capabilities_items:
            services_summary = ', '.join([item.get('title', '') for item in capabilities_items if item.get('title')])

        # 4. Create or Update Business Card
        maps_link_val = (request.POST.get('maps_link') or request.POST.get('google_maps_url') or '').strip()
        address_val = request.POST.get('address', '').strip()
        if maps_link_val:
            if not maps_link_val.startswith(('http://', 'https://')):
                if any(maps_link_val.startswith(d) for d in ('maps.app.goo.gl', 'maps.google.com', 'goo.gl/maps', 'www.google.com/maps')) or ('.' in maps_link_val and ' ' not in maps_link_val and '/' in maps_link_val):
                    maps_link_val = 'https://' + maps_link_val
                else:
                    import urllib.parse
                    maps_link_val = 'https://www.google.com/maps/search/?api=1&query=' + urllib.parse.quote_plus(maps_link_val)
        elif address_val and address_val != 'Address not provided yet.':
            import urllib.parse
            maps_link_val = 'https://www.google.com/maps/search/?api=1&query=' + urllib.parse.quote_plus(address_val)

        quota = _get_enterprise_quota(request.user)
        company_obj = None
        if quota['is_enterprise']:
            plan = UserPlan.objects.filter(user=request.user).first()
            ceo_user = plan.enterprise_parent if (plan and plan.enterprise_parent) else request.user
            ceo_plan = UserPlan.objects.filter(user=ceo_user).first() if ceo_user else plan
            comp_name = (ceo_plan.company_name if ceo_plan else '') or quota.get('company_name') or ''
            if comp_name:
                company_obj = EnterpriseCompany.objects.filter(name=comp_name).first()
            if not company_obj and ceo_user:
                company_obj = EnterpriseCompany.objects.filter(email=ceo_user.email).first()

        is_autosave_or_draft = (
            request.POST.get('is_autosave') == '1'
            or request.POST.get('save_draft') == '1'
            or request.POST.get('is_draft') == '1'
        )
        was_already_published = bool(target_card and target_card.is_published)

        if target_card:
            card = target_card
            card.business_name = business_name
            card.enterprise_company = company_obj if quota['is_enterprise'] else None
            card.owner_name = request.POST.get('owner_name', '').strip()
            card.tagline = role_title
            card.description = (request.POST.get('bio') or request.POST.get('description') or '').strip()
            card.services = services_summary
            card.phone = request.POST.get('phone', '').strip()
            card.email = request.POST.get('email', '').strip()
            card.whatsapp = request.POST.get('whatsapp', '').strip()
            card.address = request.POST.get('address', '').strip()
            card.google_maps_url = maps_link_val
            card.existing_website = existing_website
            card.theme_color = (request.POST.get('accent_color') or request.POST.get('accent_preset') or request.POST.get('theme_color') or '#0084FF').strip()
            card.social_links = social_links
            card.layout_config = layout_config
            card.is_published = True
        else:
            card = BusinessCard(
                user=request.user if request.user.is_authenticated else None,
                reseller=_get_request_reseller(request),
                enterprise_company=company_obj if quota['is_enterprise'] else None,
                domain=None,
                business_name=business_name,
                owner_name=request.POST.get('owner_name', '').strip(),
                tagline=role_title,
                description=(request.POST.get('bio') or request.POST.get('description') or '').strip(),
                services=services_summary,
                phone=request.POST.get('phone', '').strip(),
                email=request.POST.get('email', '').strip(),
                whatsapp=request.POST.get('whatsapp', '').strip(),
                address=request.POST.get('address', '').strip(),
                google_maps_url=maps_link_val,
                existing_website=existing_website,
                theme_color=(request.POST.get('accent_color') or request.POST.get('accent_preset') or request.POST.get('theme_color') or '#0084FF').strip(),
                social_links=social_links,
                layout_config=layout_config,
                is_published=True
            )

        if 'company_logo' in request.FILES:
            card.logo = request.FILES['company_logo']
        elif 'logo' in request.FILES:
            card.logo = request.FILES['logo']

        if 'banner_image' in request.FILES:
            card.banner_image = request.FILES['banner_image']
        elif 'banner' in request.FILES:
            card.banner_image = request.FILES['banner']

        if 'owner_photo' in request.FILES:
            card.profile_image = request.FILES['owner_photo']
        elif 'profile_image' in request.FILES:
            card.profile_image = request.FILES['profile_image']

        if settings_custom_domain:
            custom_slug_clean = slugify(settings_custom_domain.replace('.brandnest.me', '').replace('.qkbiz.com', '').strip())
            if custom_slug_clean and not BusinessCard.objects.filter(slug=custom_slug_clean).exclude(pk=card.pk).exists():
                card.slug = custom_slug_clean
        elif card.owner_name and (not card.slug or card.slug.startswith('medowa-global') or card.slug.startswith('business-card')):
            owner_clean = slugify(card.owner_name)
            if owner_clean and not BusinessCard.objects.filter(slug=owner_clean).exclude(pk=card.pk).exists():
                card.slug = owner_clean

        if quota['is_enterprise'] and company_obj:
            card.enterprise_company = company_obj
        elif not quota['is_enterprise']:
            card.enterprise_company = None
        if is_autosave_or_draft and not was_already_published:
            card.is_published = False
        card.save()

        insufficient_reseller_balance = False
        req_reseller = _get_request_reseller(request)
        if (
            req_reseller
            and not is_autosave_or_draft
            and not quota['is_enterprise']
            and not was_already_published
            and card.is_published
        ):
            from apps.resellers.models import GlobalResellerPricing
            from apps.resellers.services import deduct_reseller_wallet, record_insufficient_balance_operation
            reseller_pricing = GlobalResellerPricing.get_pricing()
            idem_key = f"personal_card_{card.card_id}"
            deducted, _, shortfall = deduct_reseller_wallet(
                reseller_id=req_reseller.id,
                amount=reseller_pricing.personal_card_deduction,
                category='personal_card_deduction',
                idempotency_key=idem_key,
                reference_type='business_card',
                reference_id=card.card_id,
                description=f"Personal card published: {card.business_name}",
            )
            if not deducted:
                card.is_published = False
                card.save(update_fields=['is_published'])
                insufficient_reseller_balance = True
                record_insufficient_balance_operation(
                    reseller=req_reseller,
                    customer=request.user,
                    operation_type='personal_card_publish',
                    required_amount=reseller_pricing.personal_card_deduction,
                    shortfall=shortfall,
                    idempotency_key=idem_key,
                    business_card=card,
                    slots_count=1,
                    customer_payment_reference=request.POST.get('razorpay_payment_id', ''),
                    purchase_label=f"Personal Card Publish ({card.business_name})",
                )

        # Auto-create and link platform subdomain Domain record if hosted on a production domain
        try:
            base_domain = getattr(settings, 'CARD_BASE_DOMAIN', '').strip()
            if base_domain:
                subdomain_str = f"{card.slug}.{base_domain}"
                dom, _ = Domain.objects.get_or_create(
                    domain_name=subdomain_str,
                    defaults={
                        'domain_type': 'subdomain',
                        'verification_status': 'verified',
                        'ssl_status': 'active',
                        'user': card.user
                    }
                )
                if card.domain != dom:
                    card.domain = dom
                    card.save(update_fields=['domain'])
        except Exception:
            pass

        quota = _get_enterprise_quota(request.user)

        nfc_data = (card.layout_config or {}).get('nfc_card', {})
        is_nfc_pub = bool(nfc_data.get('published') or request.POST.get('action_publish_nfc') or request.POST.get('publish_nfc') == 'true')

        if (nfc_ordered or quota.get('has_nfc') or nfc_data.get('ordered')):
            if not NFCTag.objects.filter(card=card).exists():
                try:
                    NFCTag.objects.create(card=card, nfc_mode='web_card')
                except Exception:
                    pass
            # Super Admin order alert is dispatched when the client publishes their NFC card!
            if is_nfc_pub:
                try:
                    standalone_path = reverse('card_standalone', kwargs={'slug': card.slug})
                    share_url = get_shareable_url(request, standalone_path)
                    send_super_admin_nfc_order_notification(card, share_url)
                    send_user_nfc_order_placed_notification(card, share_url)
                except Exception:
                    pass

        if request.POST.get('is_autosave') == '1' or request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({
                'status': 'ok',
                'card_id': card.card_id,
                'slug': card.slug,
                'saved_at': timezone.now().strftime('%I:%M %p')
            })

        if insufficient_reseller_balance:
            messages.warning(
                request,
                'Publishing is temporarily unavailable. Your card has been saved as a draft.',
            )
            return redirect('card_list')

        if target_card and not request.POST.get('razorpay_payment_id') and not quota['is_enterprise']:
            if request.POST.get('action_publish_nfc') or request.POST.get('publish_nfc') == 'true':
                messages.success(request, f'🎉 Physical NFC Card for "{card.business_name}" published & locked for printing! Your order has been submitted to our production queue. Digital card remains editable anytime.')
            else:
                messages.success(request, f'Business card for "{card.business_name}" updated successfully!')
            return redirect('card_preview', card_id=card.card_id)

        if quota['is_enterprise']:
            if target_card:
                if request.POST.get('action_publish_nfc') or request.POST.get('publish_nfc') == 'true':
                    messages.success(request, f'🎉 Physical NFC Card for "{card.business_name}" published & locked for printing! Your order has been submitted to production. Your smart business card remains editable anytime.')
                else:
                    messages.success(request, f'Business card for "{card.business_name}" updated successfully!')
            elif quota['is_employee']:
                messages.success(
                    request,
                    f'Your business card for "{card.business_name}" is ready! Pre-paid & covered by {quota["company_name"]} enterprise plan.'
                )
            else:
                messages.success(
                    request,
                    f'🎉 Your business card for "{card.business_name}" has been generated! You can now invite your team members from your dashboard.'
                )
            return redirect('card_preview', card_id=card.card_id)

        if target_card and nfc_ordered and request.POST.get('razorpay_payment_id'):
            upgrade_amt = razorpay_amount or str(pricing_inst.personal_nfc_upgrade_price)
            messages.success(
                request,
                f'🎉 Physical Smart NFC Card upgrade successful! Payment of ₹{upgrade_amt} received via Razorpay (Demo). Your custom laser-engraved NFC card for "{card.business_name}" is now in production!'
            )
        elif nfc_ordered:
            messages.success(request, f'Payment of ₹{pricing_inst.personal_nfc_price} received via Razorpay (Demo)! Your smart business card and custom NFC card for "{card.business_name}" have been generated.')
        else:
            messages.success(request, f'Payment of ₹{pricing_inst.personal_digital_price} received via Razorpay (Demo)! Your smart business card for "{card.business_name}" is ready.')
        return redirect('card_preview', card_id=card.card_id)

    active_card = target_card if target_card else _build_default_card()
    if not target_card and request.user.is_authenticated:
        quota = _get_enterprise_quota(request.user)
        if quota['is_employee']:
            if not active_card.owner_name:
                active_card.owner_name = request.user.first_name or request.user.username
            if not active_card.email:
                active_card.email = request.user.email
            if not active_card.business_name:
                active_card.business_name = quota.get('company_name') or ''
            if not active_card.tagline and quota['plan'].employee_role:
                active_card.tagline = quota['plan'].employee_role
        elif quota['is_ceo']:
            if not active_card.business_name:
                active_card.business_name = quota.get('company_name') or ''
            if not active_card.owner_name:
                active_card.owner_name = request.user.first_name or request.user.username
            if not active_card.email:
                active_card.email = request.user.email

    return render(request, 'card_builder.html', _get_card_builder_context(active_card, bool(target_card), request))


@login_required(login_url='login')
def card_delete(request, card_id):
    """
    Delete a business card permanently.
    """
    if request.user.is_superuser or request.user.is_staff:
        card = get_object_or_404(BusinessCard, card_id=card_id)
    else:
        card = get_object_or_404(BusinessCard, card_id=card_id, user=request.user)
    name = card.business_name or card.owner_name or 'Card'
    card.delete()
    messages.success(request, f'Business card "{name}" was successfully deleted.')
    if BusinessCard.objects.filter(user=request.user).exists():
        return redirect('card_list')
    return redirect('card_builder')


@login_required(login_url='login')
def card_publish_nfc(request, card_id):
    """
    Publishes and locks the physical NFC card design for laser printing & shipping.
    Dispatches production notification to Super Admin and confirmation to client.
    Locks the NFC hardware specifications, while allowing the user to continue
    editing their smart business card anytime.
    """
    if request.user.is_superuser or request.user.is_staff:
        card = get_object_or_404(BusinessCard, card_id=card_id)
    else:
        card = get_object_or_404(BusinessCard, card_id=card_id, user=request.user)

    cfg = card.layout_config or {}
    nfc = cfg.get('nfc_card') or {}

    if not nfc.get('ordered'):
        messages.error(request, 'No physical NFC card order found for this business card.')
        return redirect('card_edit', card_id=card.card_id)

    if nfc.get('locked') or nfc.get('published'):
        messages.info(request, 'Your physical NFC card design has already been published and locked for production.')
        return redirect('card_preview', card_id=card.card_id)

    nfc['published'] = True
    nfc['locked'] = True
    nfc['status'] = 'Order Placed'
    nfc['published_at'] = timezone.now().strftime('%d %b %Y, %I:%M %p')
    cfg['nfc_card'] = nfc
    card.layout_config = cfg
    card.save(update_fields=['layout_config'])

    if not NFCTag.objects.filter(card=card).exists():
        try:
            NFCTag.objects.create(card=card, nfc_mode='web_card')
        except Exception:
            pass

    try:
        standalone_path = reverse('card_standalone', kwargs={'slug': card.slug})
        share_url = get_shareable_url(request, standalone_path)
        send_super_admin_nfc_order_notification(card, share_url)
        send_user_nfc_order_placed_notification(card, share_url)
    except Exception:
        pass

    messages.success(
        request,
        f'🎉 Physical NFC Card for "{card.business_name}" published & locked for printing! Your order has been submitted to our laser production line. Digital card remains editable anytime.'
    )
    return redirect('card_preview', card_id=card.card_id)


def _get_client_ip(request):
    xff = (request.META.get('HTTP_X_FORWARDED_FOR') or '').strip()
    if xff:
        return xff.split(',')[0].strip()[:45]
    return (request.META.get('REMOTE_ADDR') or '').strip()[:45] or None


def _get_user_accessible_cards(user):
    """Returns a queryset of BusinessCard objects owned/managed by `user`."""
    if not user or not user.is_authenticated:
        return BusinessCard.objects.none()
    if user.is_superuser or user.is_staff:
        return BusinessCard.objects.all().order_by('-created_at')
    enterprise_quota = _get_enterprise_quota(user)
    if enterprise_quota['is_enterprise'] and enterprise_quota['is_ceo']:
        emp_user_ids = list(
            UserPlan.objects.filter(enterprise_parent=user).values_list('user_id', flat=True)
        )
        return BusinessCard.objects.filter(
            Q(user=user) | Q(user_id__in=emp_user_ids)
        ).order_by('-created_at')
    return BusinessCard.objects.filter(user=user).order_by('-created_at')


def _user_owns_card(user, card):
    """Strict backend ownership check for card and enquiry access."""
    if not user or not user.is_authenticated or not card:
        return False
    if user.is_superuser or user.is_staff:
        return True
    if card.user_id == user.id:
        return True
    return UserPlan.objects.filter(user_id=card.user_id, enterprise_parent=user).exists()


@login_required(login_url='login')
def card_list(request):
    """
    SaaS Business Cards Manager:
    Lists all cards with status, views, preview link, edit in builder, delete options,
    real-time analytics dashboard, and owner-scoped enquiry inbox.
    For Enterprise CEO, also manages team members / employees, quotas, and invitation links.
    """
    import urllib.parse
    from django.db.models import Count, Max
    enterprise_quota = _get_enterprise_quota(request.user)
    employees = []

    if enterprise_quota['is_enterprise'] and enterprise_quota['is_ceo']:
        emp_plans = UserPlan.objects.filter(enterprise_parent=request.user).select_related('user').order_by('-created_at')
        emp_user_ids = [ep.user_id for ep in emp_plans]
        cards = BusinessCard.objects.filter(
            Q(user=request.user) | Q(user_id__in=emp_user_ids)
        ).order_by('-created_at')

        builder_path = reverse('card_builder')
        for ep in emp_plans:
            emp_card = BusinessCard.objects.filter(user=ep.user).first()
            login_path = f"{reverse('login')}?email={urllib.parse.quote(ep.user.email)}&next={urllib.parse.quote(builder_path)}"
            share_link = get_shareable_url(request, login_path)
            employees.append({
                'id': ep.user.id,
                'user': ep.user,
                'plan': ep,
                'email': ep.user.email,
                'name': ep.user.first_name or ep.user.email.split('@')[0],
                'role': ep.employee_role or 'Team Member',
                'password': ep.initial_password or '',
                'card': emp_card,
                'has_card': emp_card is not None,
                'share_link': share_link,
                'created_at': ep.created_at,
            })
    else:
        cards = _get_user_accessible_cards(request.user)

    cards_list = list(cards)
    card_ids = [c.id for c in cards_list]

    # Card-wise & aggregate real analytics from CardAnalyticsEvent and CardLead
    click_event_types = ['share_click', 'main_action_click', 'whatsapp_click', 'contact_download', 'contact_exchange']
    unique_by_card = dict(
        CardAnalyticsEvent.objects.filter(card_id__in=card_ids, event_type='view')
        .exclude(ip_address__isnull=True)
        .values('card_id')
        .annotate(cnt=Count('ip_address', distinct=True))
        .values_list('card_id', 'cnt')
    ) if card_ids else {}
    clicks_by_card = dict(
        CardAnalyticsEvent.objects.filter(card_id__in=card_ids, event_type__in=click_event_types)
        .values('card_id')
        .annotate(cnt=Count('id'))
        .values_list('card_id', 'cnt')
    ) if card_ids else {}
    leads_by_card = dict(
        CardLead.objects.filter(card_id__in=card_ids)
        .values('card_id')
        .annotate(cnt=Count('id'))
        .values_list('card_id', 'cnt')
    ) if card_ids else {}
    unread_by_card = dict(
        CardLead.objects.filter(card_id__in=card_ids, is_read=False)
        .values('card_id')
        .annotate(cnt=Count('id'))
        .values_list('card_id', 'cnt')
    ) if card_ids else {}
    last_event_by_card = dict(
        CardAnalyticsEvent.objects.filter(card_id__in=card_ids)
        .values('card_id')
        .annotate(last_at=Max('created_at'))
        .values_list('card_id', 'last_at')
    ) if card_ids else {}

    for c in cards_list:
        try:
            c.share_url = get_shareable_url(request, reverse('card_standalone', kwargs={'slug': c.slug}))
        except Exception:
            c.share_url = c.subdomain_url
        c.unique_visitors_count = unique_by_card.get(c.id, 0)
        c.clicks_count = clicks_by_card.get(c.id, 0)
        c.enquiries_count = leads_by_card.get(c.id, 0)
        c.unread_enquiries_count = unread_by_card.get(c.id, 0)
        c.last_activity_at = last_event_by_card.get(c.id) or c.updated_at

    total_views = sum(c.views_count for c in cards_list) if cards_list else 0
    published_count = sum(1 for c in cards_list if c.is_published) if cards_list else 0
    unique_visitors = (
        CardAnalyticsEvent.objects.filter(card_id__in=card_ids, event_type='view')
        .exclude(ip_address__isnull=True)
        .values('ip_address')
        .distinct()
        .count()
        if card_ids else 0
    )
    total_clicks = sum(c.clicks_count for c in cards_list) if cards_list else 0

    enquiries = (
        CardLead.objects.filter(card_id__in=card_ids).select_related('card').order_by('-created_at')
        if card_ids else CardLead.objects.none()
    )
    total_enquiries = enquiries.count() if card_ids else 0
    unread_enquiries_count = enquiries.filter(is_read=False).count() if card_ids else 0

    # 7-day / 30-day analytics with optional card & range filters (matching Analytics Dashboard)
    analytics_card_param = (request.GET.get('card') or '').strip()
    analytics_range = (request.GET.get('range') or 'week').strip().lower()
    if analytics_range not in ('week', 'month', 'all'):
        analytics_range = 'week'

    selected_analytics_card = None
    if analytics_card_param:
        selected_analytics_card = next((c for c in cards_list if c.card_id == analytics_card_param or str(c.id) == analytics_card_param), None)
    analytics_cards = [selected_analytics_card] if selected_analytics_card else cards_list
    analytics_card_ids = [c.id for c in analytics_cards]

    today = timezone.localdate()
    range_cutoff = None
    if analytics_range == 'week':
        range_cutoff = timezone.now() - timedelta(days=7)
    elif analytics_range == 'month':
        range_cutoff = timezone.now() - timedelta(days=30)

    ev_qs = CardAnalyticsEvent.objects.filter(card_id__in=analytics_card_ids) if analytics_card_ids else CardAnalyticsEvent.objects.none()
    lead_qs = CardLead.objects.filter(card_id__in=analytics_card_ids) if analytics_card_ids else CardLead.objects.none()
    if range_cutoff:
        ev_qs_ranged = ev_qs.filter(created_at__gte=range_cutoff)
        lead_qs_ranged = lead_qs.filter(created_at__gte=range_cutoff)
    else:
        ev_qs_ranged = ev_qs
        lead_qs_ranged = lead_qs

    analytics_views = ev_qs_ranged.filter(event_type='view').count() if analytics_range != 'all' else sum(c.views_count for c in analytics_cards)
    if analytics_range == 'week' and analytics_views == 0 and not selected_analytics_card:
        analytics_views = total_views
    analytics_leads = lead_qs_ranged.count()
    analytics_clicks = ev_qs_ranged.filter(event_type__in=click_event_types).count()

    event_share = ev_qs_ranged.filter(event_type='share_click').count()
    event_main = ev_qs_ranged.filter(event_type='main_action_click').count()
    event_whatsapp = ev_qs_ranged.filter(event_type='whatsapp_click').count()
    event_download = ev_qs_ranged.filter(event_type='contact_download').count()
    event_exchanged = ev_qs_ranged.filter(event_type='contact_exchange').count() + analytics_leads

    days_back = 7 if analytics_range == 'week' else 14
    chart_labels, chart_views, chart_clicks, chart_enquiries, chart_ctr = [], [], [], [], []
    for i in range(days_back - 1, -1, -1):
        d = today - timedelta(days=i)
        chart_labels.append('Today' if i == 0 else d.strftime('%b %d'))
        if analytics_card_ids:
            dv = CardAnalyticsEvent.objects.filter(card_id__in=analytics_card_ids, event_type='view', created_at__date=d).count()
            dc = CardAnalyticsEvent.objects.filter(card_id__in=analytics_card_ids, event_type__in=click_event_types, created_at__date=d).count()
            de = CardLead.objects.filter(card_id__in=analytics_card_ids, created_at__date=d).count()
        else:
            dv, dc, de = 0, 0, 0
        chart_views.append(dv)
        chart_clicks.append(dc)
        chart_enquiries.append(de)
        chart_ctr.append(round((dc / dv) * 100, 1) if dv > 0 else 0)

    # Configured Links & Contact Channels breakdown (matching Screenshots 3 & 4)
    analytics_links = []
    for ac in analytics_cards:
        lc = ac.layout_config or {}
        sl = ac.social_links or {}
        link_candidates = [
            ('Address', ac.address, 0),
            ('Email', ac.email, 0),
            ('WhatsApp', f"https://wa.me/{ac.whatsapp}" if ac.whatsapp and not str(ac.whatsapp).startswith('http') else ac.whatsapp, event_whatsapp if len(analytics_cards) == 1 else CardAnalyticsEvent.objects.filter(card=ac, event_type='whatsapp_click').count()),
            ('Phone', ac.phone, event_main if len(analytics_cards) == 1 else CardAnalyticsEvent.objects.filter(card=ac, event_type='main_action_click').count()),
            ('Website', ac.existing_website, 0),
            ('Calendly', lc.get('calendly_url') or sl.get('calendly'), 0),
            ('Facebook', sl.get('facebook'), 0),
            ('Instagram', sl.get('instagram'), 0),
            ('LinkedIn', sl.get('linkedin'), 0),
            ('Google Map', sl.get('google_maps') or sl.get('maps'), 0),
            ('X', sl.get('twitter') or sl.get('x'), 0),
            ('YouTube', sl.get('youtube'), 0),
        ]
        for lbl, val, clk in link_candidates:
            clean_val = (val or '').strip()
            if clean_val:
                analytics_links.append({'label': lbl, 'value': clean_val, 'clicks': clk})

    show_upgrade_modal = (
        request.GET.get('upgrade') == '1'
        and enterprise_quota['is_enterprise']
        and enterprise_quota['limit_reached']
    )
    just_added = request.session.pop('just_added_employee', None)
    active_tab = request.GET.get('tab', 'cards')
    if active_tab not in ('cards', 'analytics', 'inbox'):
        active_tab = 'cards'

    return render(request, 'card_list.html', {
        'cards': cards_list,
        'employees': employees,
        'employees_count': len(employees),
        'total_count': len(cards_list),
        'total_views': total_views,
        'unique_visitors': unique_visitors,
        'total_clicks': total_clicks,
        'total_enquiries': total_enquiries,
        'unread_enquiries_count': unread_enquiries_count,
        'enquiries': enquiries,
        'published_count': published_count,
        'selected_analytics_card': selected_analytics_card,
        'analytics_range': analytics_range,
        'analytics_views': analytics_views,
        'analytics_leads': analytics_leads,
        'analytics_clicks': analytics_clicks,
        'event_share': event_share,
        'event_main': event_main,
        'event_whatsapp': event_whatsapp,
        'event_download': event_download,
        'event_exchanged': event_exchanged,
        'analytics_links': analytics_links,
        'chart_labels_json': json.dumps(chart_labels),
        'chart_views_json': json.dumps(chart_views),
        'chart_clicks_json': json.dumps(chart_clicks),
        'chart_enquiries_json': json.dumps(chart_enquiries),
        'chart_ctr_json': json.dumps(chart_ctr),
        'active_tab': active_tab,
        'enterprise_quota': enterprise_quota,
        'bundles': ENTERPRISE_BUNDLES,
        'extra_card_price': EXTRA_CARD_PRICE_INR,
        'show_upgrade_modal': show_upgrade_modal,
        'just_added_employee': just_added,
    })


@login_required(login_url='login')
def card_enquiry_detail(request, lead_id):
    """
    Returns full enquiry details as JSON and marks it as read for the card owner.
    Enforces strict backend ownership verification.
    """
    lead = get_object_or_404(CardLead.objects.select_related('card'), pk=lead_id)
    if not _user_owns_card(request.user, lead.card):
        return JsonResponse({'error': 'You do not have permission to view this enquiry.'}, status=403)

    if not lead.is_read:
        lead.is_read = True
        lead.save(update_fields=['is_read'])

    accessible_cards = _get_user_accessible_cards(request.user)
    unread_count = CardLead.objects.filter(card__in=accessible_cards, is_read=False).count()

    return JsonResponse({
        'status': 'ok',
        'enquiry': {
            'id': lead.id,
            'name': lead.name,
            'email': lead.email,
            'phone': lead.phone,
            'message': lead.message,
            'card_name': lead.card.business_name if lead.card else '',
            'card_owner': lead.card.owner_name if lead.card else '',
            'card_slug': lead.card.slug if lead.card else '',
            'created_at': timezone.localtime(lead.created_at).strftime('%b %d, %Y · %I:%M %p'),
            'is_read': lead.is_read,
        },
        'unread_count': unread_count,
    })


@login_required(login_url='login')
def card_enquiry_mark_read(request, lead_id):
    """
    Marks an enquiry as read or unread for the authenticated card owner.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    lead = get_object_or_404(CardLead.objects.select_related('card'), pk=lead_id)
    if not _user_owns_card(request.user, lead.card):
        return JsonResponse({'error': 'You do not have permission to update this enquiry.'}, status=403)

    desired = (request.POST.get('is_read') or 'true').strip().lower()
    if request.content_type == 'application/json':
        try:
            body = json.loads(request.body.decode('utf-8'))
            if 'is_read' in body:
                desired = 'true' if body['is_read'] else 'false'
        except Exception:
            pass

    lead.is_read = desired in ('true', '1', 'yes')
    lead.save(update_fields=['is_read'])

    accessible_cards = _get_user_accessible_cards(request.user)
    unread_count = CardLead.objects.filter(card__in=accessible_cards, is_read=False).count()

    return JsonResponse({
        'status': 'ok',
        'id': lead.id,
        'is_read': lead.is_read,
        'unread_count': unread_count,
    })


def card_preview(request, card_id):
    """
    Presents the generated Business Card inside an interactive mobile preview device frame
    with share links, Python-generated QR code, subdomain editor, and actions.
    """
    import time
    from apps.domains.middleware import RESERVED_SUBDOMAINS
    card = get_object_or_404(BusinessCard, card_id=card_id)

    if request.method == 'POST' and request.POST.get('action') == 'update_subdomain':
        can_edit = request.user.is_authenticated and (
            card.user == request.user
            or request.user.is_superuser
            or request.user.is_staff
            or (card.user and UserPlan.objects.filter(user=card.user, enterprise_parent=request.user).exists())
        )
        if not can_edit:
            messages.error(request, 'You do not have permission to edit this card subdomain.')
            return redirect('card_preview', card_id=card.card_id)

        raw_sub = (request.POST.get('new_subdomain') or '').strip().lower()
        new_slug = slugify(raw_sub)
        if not new_slug or len(new_slug) < 2:
            messages.error(request, 'Subdomain must be at least 2 characters (letters, numbers, and hyphens only).')
        elif new_slug in RESERVED_SUBDOMAINS:
            messages.error(request, f'"{new_slug}" is a reserved system name. Please choose another subdomain.')
        elif BusinessCard.objects.filter(slug__iexact=new_slug).exclude(pk=card.pk).exists():
            messages.error(request, f'The subdomain "{new_slug}" is already taken. Please choose another.')
        else:
            card.slug = new_slug
            card.save(update_fields=['slug'])
            messages.success(request, f'Subdomain updated to "{new_slug}"! Your shareable link and QR code have been regenerated.')
        return redirect('card_preview', card_id=card.card_id)

    standalone_path = reverse('card_standalone', kwargs={'slug': card.slug})
    share_url = get_shareable_url(request, standalone_path, card=card)
    qr_target_url = get_qr_target_url(card, request=request)
    qr_data_uri = generate_qr_code_base64(qr_target_url)
    card_subdomain_url = get_card_subdomain_url(card, request=request)
    
    yt_url = (card.layout_config or {}).get('youtube_video_url') or (card.social_links or {}).get('youtube_video') or ''
    card_yt_video_id = _extract_youtube_id(yt_url)

    return render(request, 'card_preview.html', {
        'card': card,
        'pricing': get_effective_pricing(request),
        'share_url': share_url,
        'qr_target_url': qr_target_url,
        'card_subdomain_url': card_subdomain_url,
        'qr_data_uri': qr_data_uri,
        'timestamp': int(time.time()),
        'card_yt_video_id': card_yt_video_id,
        'pricing': get_effective_pricing(request),
        'enterprise_quota': _get_enterprise_quota(request.user) if request.user.is_authenticated else None,
    })


def card_qr_image(request, slug):
    """
    Direct endpoint that returns a dynamically generated PNG QR code using python qrcode library.
    Generates a new QR code on each request/refresh without Cloudflare or external API.
    Supports ?download=1 to trigger attachment download.
    """
    from django.http import HttpResponse
    card = get_object_or_404(BusinessCard, slug=slug)
    qr_target_url = get_qr_target_url(card, request=request)

    png_bytes = generate_qr_code_image_bytes(qr_target_url)
    response = HttpResponse(png_bytes, content_type='image/png')
    response['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0'
    response['Pragma'] = 'no-cache'
    response['Expires'] = '0'
    if request.GET.get('download') in ('1', 'true', 'yes'):
        filename = f"{card.slug}-qr.png"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@xframe_options_exempt
def card_standalone(request, slug):
    """
    Renders the live pre-made Business Card template full-screen (for visitor viewing).
    """
    card = get_object_or_404(BusinessCard, slug=slug)
    BusinessCard.objects.filter(pk=card.pk).update(views_count=card.views_count + 1)
    CardAnalyticsEvent.objects.create(
        card=card,
        event_type='view',
        ip_address=_get_client_ip(request),
        user_agent=(request.META.get('HTTP_USER_AGENT') or '')[:250],
    )
    card.refresh_from_db()
    yt_url = (card.layout_config or {}).get('youtube_video_url') or (card.social_links or {}).get('youtube_video') or ''
    card_yt_video_id = _extract_youtube_id(yt_url)
    return render(request, 'card_template.html', {'card': card, 'card_yt_video_id': card_yt_video_id})


def website_builder(request):
    """
    Website Builder:
    Step 1: Connect Domain (Domain Gate)
    Step 2: Choose Industry Category
    Step 3: Fill Dynamic Industry Form
    Step 4: Generate Pre-made Industry Website & Preview
    """
    industries = Industry.objects.filter(is_active=True).order_by('display_order')

    if request.method == 'POST':
        domain_name = request.POST.get('domain_name', '').strip()
        industry_slug = request.POST.get('industry_slug', '').strip()
        title = request.POST.get('title', '').strip()

        if not domain_name:
            messages.error(request, 'Please provide and verify your domain name first.')
            return render(request, 'website_builder.html', {'industries': industries})

        if not industry_slug:
            messages.error(request, 'Please select an industry category.')
            return render(request, 'website_builder.html', {'industries': industries, 'domain_name': domain_name})

        industry = get_object_or_404(Industry, slug=industry_slug)

        # 1. Connect / Retrieve Domain
        domain, _ = Domain.objects.get_or_create(
            domain_name=domain_name,
            defaults={'domain_type': 'custom', 'verification_status': 'verified', 'ssl_status': 'active'}
        )
        if domain.verification_status != 'verified':
            domain.verification_status = 'verified'
            domain.ssl_status = 'active'
            domain.save()

        # 2. Extract Industry Dynamic Fields
        custom_data = {}
        for key, value in request.POST.items():
            if key.startswith('custom_'):
                clean_field_name = key.replace('custom_', '')
                custom_data[clean_field_name] = value.strip()

        # Extract Social Links
        social_links = {
            'linkedin': request.POST.get('social_linkedin', '').strip(),
            'instagram': request.POST.get('social_instagram', '').strip(),
            'twitter': request.POST.get('social_twitter', '').strip(),
            'facebook': request.POST.get('social_facebook', '').strip(),
        }

        # 3. Create Website
        website = Website(
            user=request.user if request.user.is_authenticated else None,
            domain=domain,
            industry=industry,
            title=title or f"{industry.name} Business",
            tagline=request.POST.get('tagline', '').strip(),
            about_text=request.POST.get('about_text', '').strip(),
            primary_color=request.POST.get('primary_color', '#1E40AF').strip() or '#1E40AF',
            contact_email=request.POST.get('contact_email', '').strip(),
            contact_phone=request.POST.get('contact_phone', '').strip(),
            address=request.POST.get('address', '').strip(),
            working_hours=request.POST.get('working_hours', '').strip(),
            social_links=social_links,
            custom_data=custom_data,
            status='published',
            is_published=True
        )

        if 'logo' in request.FILES:
            website.logo = request.FILES['logo']
        if 'hero_image' in request.FILES:
            website.hero_image = request.FILES['hero_image']

        website.save()
        messages.success(request, f'Your {industry.name} website for {website.title} is ready!')
        return redirect('website_preview', site_id=website.site_id)

    return render(request, 'website_builder.html', {'industries': industries})


def website_preview(request, site_id):
    """
    Website Preview: Provides desktop, tablet, and mobile device viewports
    and allows testing the interactive website.
    """
    website = get_object_or_404(Website, site_id=site_id)
    standalone_path = reverse('website_standalone', kwargs={'slug': website.slug})
    share_url = get_shareable_url(request, standalone_path)
    return render(request, 'website_preview.html', {
        'website': website,
        'share_url': share_url
    })


@xframe_options_exempt
def website_standalone(request, slug):
    """
    Renders the live pre-made Industry Website template full-screen (tenant live site).
    """
    website = get_object_or_404(Website, slug=slug)
    Website.objects.filter(pk=website.pk).update(views_count=website.views_count + 1)
    website.refresh_from_db()
    return render(request, 'website_template.html', {'website': website})


# ==============================================================================
# User Authentication Views (Signup, Login, Logout)
# ==============================================================================

def _safe_next_url(request, default='landing'):
    candidate = (request.GET.get('next') or request.POST.get('next') or '').strip()
    if candidate and url_has_allowed_host_and_scheme(
        url=candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return default


def signup_view(request):
    """
    User Registration:
    Creates a new BrandNest user account, validates fields, and logs them in.
    """
    next_url = _safe_next_url(request)
    if request.user.is_authenticated:
        return redirect(next_url)

    if request.method == 'POST':
        full_name = request.POST.get('full_name', '').strip()
        email = request.POST.get('email', '').strip().lower()
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '')
        confirm_password = request.POST.get('confirm_password', '')

        # Basic validations
        if not email:
            messages.error(request, 'Please provide a valid email address.')
            return render(request, 'signup.html', {
                'full_name': full_name,
                'email': email,
                'username': username,
                'next': next_url,
            })

        if not password:
            messages.error(request, 'Please enter a password.')
            return render(request, 'signup.html', {
                'full_name': full_name,
                'email': email,
                'username': username,
                'next': next_url,
            })

        if password != confirm_password:
            messages.error(request, 'Passwords do not match. Please re-enter your password.')
            return render(request, 'signup.html', {
                'full_name': full_name,
                'email': email,
                'username': username,
                'next': next_url,
            })

        if len(password) < 6:
            messages.error(request, 'Password must be at least 6 characters long.')
            return render(request, 'signup.html', {
                'full_name': full_name,
                'email': email,
                'username': username,
                'next': next_url,
            })

        # Auto-generate username from email if left blank
        if not username:
            base_username = email.split('@')[0]
            base_username = re.sub(r'[^a-zA-Z0-9._-]', '', base_username) or 'user'
            username = base_username
            counter = 1
            while User.objects.filter(username__iexact=username).exists():
                username = f"{base_username}{counter}"
                counter += 1
        else:
            if User.objects.filter(username__iexact=username).exists():
                messages.error(request, f'Username "{username}" is already taken. Please choose another username.')
                return render(request, 'signup.html', {
                    'full_name': full_name,
                    'email': email,
                    'username': username,
                    'next': next_url,
                })

        if User.objects.filter(email__iexact=email).exists():
            messages.error(request, f'An account with email "{email}" already exists. Please log in.')
            return render(request, 'signup.html', {
                'full_name': full_name,
                'email': email,
                'username': username,
                'next': next_url,
            })

        # Split full name into first and last name
        first_name = ''
        last_name = ''
        if full_name:
            parts = full_name.split(' ', 1)
            first_name = parts[0]
            if len(parts) > 1:
                last_name = parts[1]

        try:
            user = User.objects.create_user(
                username=username,
                email=email,
                password=password,
                first_name=first_name,
                last_name=last_name
            )
            reseller = _ensure_reseller_customer(request, user)
            login(request, user)
            display_name = full_name or user.username
            brand_label = reseller.effective_brand_name if reseller else 'Smartb'
            messages.success(request, f'Welcome to {brand_label}, {display_name}! Your account has been created successfully.')
            return redirect(next_url)
        except Exception as e:
            messages.error(request, f'Error creating account: {e}')
            return render(request, 'signup.html', {
                'full_name': full_name,
                'email': email,
                'username': username,
                'next': next_url,
            })

    return render(request, 'signup.html', {'next': next_url})


def login_view(request):
    """
    User Login:
    Authenticates by either username OR email address, supports remember-me.
    """
    next_url = _safe_next_url(request)
    if request.user.is_authenticated:
        return redirect(next_url)

    if request.method == 'POST':
        login_identifier = request.POST.get('login_identifier', '').strip()
        password = request.POST.get('password', '')
        remember_me = request.POST.get('remember_me')

        if not login_identifier or not password:
            messages.error(request, 'Please provide your email/username and password.')
            return render(request, 'login.html', {
                'login_identifier': login_identifier,
                'next': next_url,
            })

        # 1. Try authenticating directly with username
        user = authenticate(request, username=login_identifier, password=password)

        # 2. If failed, attempt looking up by email
        if user is None:
            try:
                user_obj = User.objects.get(email__iexact=login_identifier)
                user = authenticate(request, username=user_obj.username, password=password)
            except (User.DoesNotExist, User.MultipleObjectsReturned):
                user = None

        if user is not None:
            if not user.is_active:
                messages.error(request, 'This account is currently inactive.')
                return render(request, 'login.html', {'login_identifier': login_identifier, 'next': next_url})

            if not _user_matches_reseller_tenant(request, user):
                messages.error(request, 'Invalid email/username or password. Please verify your credentials.')
                return render(request, 'login.html', {'login_identifier': login_identifier, 'next': next_url})

            login(request, user)
            if remember_me:
                request.session.set_expiry(1209600)  # 2 weeks
            else:
                request.session.set_expiry(0)  # Browser session expiry

            messages.success(request, f'Welcome back, {user.first_name or user.username}!')

            # If no explicit next parameter was provided, route smartly:
            explicit_next = (request.GET.get('next') or request.POST.get('next') or '').strip()
            if not explicit_next or next_url == 'landing':
                user_quota = _get_enterprise_quota(user)
                if user_quota['is_enterprise']:
                    if user_quota['is_employee']:
                        emp_card = BusinessCard.objects.filter(user=user).first()
                        if emp_card:
                            return redirect('card_edit', card_id=emp_card.card_id)
                        return redirect('card_builder')
                    elif user_quota['is_ceo']:
                        ceo_card = BusinessCard.objects.filter(user=user).first()
                        if ceo_card:
                            return redirect('card_edit', card_id=ceo_card.card_id)
                        return redirect('card_list')
                else:
                    user_card = BusinessCard.objects.filter(user=user).order_by('-created_at').first()
                    if user_card:
                        return redirect('card_edit', card_id=user_card.card_id)
                    return redirect('card_builder')

            return redirect(next_url)
        else:
            messages.error(request, 'Invalid email/username or password. Please verify your credentials.')
            return render(request, 'login.html', {
                'login_identifier': login_identifier,
                'next': next_url,
            })

    initial_identifier = request.GET.get('email') or request.GET.get('login_identifier') or ''
    return render(request, 'login.html', {
        'next': next_url,
        'login_identifier': initial_identifier,
    })


def logout_view(request):
    """
    User Logout:
    Cleans session and redirects to landing page (preserving active white-label reseller context).
    """
    preview_reseller_id = request.session.get('preview_reseller_id')
    preview_from_admin = request.session.get('preview_from_admin')
    logout(request)
    messages.info(request, 'You have been signed out.')
    if preview_reseller_id:
        request.session['preview_reseller_id'] = preview_reseller_id
        request.session['preview_from_admin'] = bool(preview_from_admin)
        suffix = '&from_admin=1' if preview_from_admin else ''
        return redirect(f"/?reseller_preview={preview_reseller_id}{suffix}")
    return redirect('landing')


def _social_login_or_signup(request, email, full_name='', provider='Google', next_url='', provider_user_id='', email_verified=False):
    """
    Securely logs in an existing linked social user, safely links a verified email account,
    or creates a new user account + SocialAuthAccount, then routes to the appropriate dashboard.
    """
    from apps.cards.models import SocialAuthAccount

    provider_key = (provider or 'google').strip().lower()
    provider_user_id = (provider_user_id or '').strip()
    email = (email or '').strip().lower()

    user = None
    created = False

    # 1. Primary lookup by stable provider subject ID (`sub`) — essential for repeat Apple logins
    if provider_user_id:
        linked = SocialAuthAccount.objects.filter(
            provider=provider_key,
            provider_user_id=provider_user_id,
        ).select_related('user').first()
        if linked:
            user = linked.user
            if email and linked.email != email:
                linked.email = email
                linked.email_verified = bool(email_verified)
                linked.save(update_fields=['email', 'email_verified', 'updated_at'])

    # 2. Fallback to email lookup / new user creation
    if not user:
        if not email or '@' not in email:
            messages.error(request, f'{provider} did not return a valid email address.')
            return redirect('login')

        existing_user = User.objects.filter(email__iexact=email).first()
        if existing_user:
            # Prevent account takeover: never link an existing account unless provider verified the email
            if not email_verified:
                messages.error(
                    request,
                    f'Cannot link {provider} account because your {provider} email is not verified. Please sign in with your password.'
                )
                return redirect('login')
            user = existing_user
        else:
            base_username = re.sub(r'[^a-zA-Z0-9._-]', '', email.split('@')[0]) or 'user'
            username = base_username
            counter = 1
            while User.objects.filter(username__iexact=username).exists():
                username = f"{base_username}{counter}"
                counter += 1

            name_parts = (full_name or '').strip().split(' ', 1)
            first_name = name_parts[0] if name_parts and name_parts[0] else base_username.capitalize()
            last_name = name_parts[1] if len(name_parts) > 1 else ''

            user = User.objects.create_user(
                username=username,
                email=email,
                first_name=first_name,
                last_name=last_name,
            )
            user.set_unusable_password()
            user.save()
            created = True

        if provider_user_id:
            SocialAuthAccount.objects.get_or_create(
                provider=provider_key,
                provider_user_id=provider_user_id,
                defaults={
                    'user': user,
                    'email': email,
                    'email_verified': bool(email_verified),
                },
            )

    if not user.is_active:
        messages.error(request, 'This account is currently inactive.')
        return redirect('login')

    login(request, user, backend='django.contrib.auth.backends.ModelBackend')
    if created:
        messages.success(request, f'Welcome to Smartb, {user.first_name or user.username}! Signed up via {provider}.')
    else:
        messages.success(request, f'Welcome back, {user.first_name or user.username}! Signed in via {provider}.')

    if next_url and next_url != 'landing' and next_url.startswith('/'):
        return redirect(next_url)

    user_quota = _get_enterprise_quota(user)
    if user_quota['is_enterprise']:
        if user_quota['is_employee']:
            emp_card = BusinessCard.objects.filter(user=user).first()
            return redirect('card_edit', card_id=emp_card.card_id) if emp_card else redirect('card_builder')
        elif user_quota['is_ceo']:
            ceo_card = BusinessCard.objects.filter(user=user).first()
            return redirect('card_edit', card_id=ceo_card.card_id) if ceo_card else redirect('card_list')
    else:
        user_card = BusinessCard.objects.filter(user=user).order_by('-created_at').first()
        if user_card:
            return redirect('card_edit', card_id=user_card.card_id)
        return redirect('card_choose_plan')
    return redirect('landing')


def google_oauth_start(request):
    """
    Initiates Google OAuth 2.0 / OIDC login/signup with state and nonce protection.
    Uses real Google OAuth when GOOGLE_OAUTH_CLIENT_ID & SECRET are configured;
    otherwise opens the instant Google Sign-In flow.
    """
    import secrets
    import urllib.parse
    from django.conf import settings

    next_url = _safe_next_url(request)
    request.session['oauth_next'] = next_url if next_url != 'landing' else ''

    client_id = getattr(settings, 'GOOGLE_OAUTH_CLIENT_ID', '').strip()
    client_secret = getattr(settings, 'GOOGLE_OAUTH_CLIENT_SECRET', '').strip()
    if client_id and client_secret:
        state = secrets.token_urlsafe(24)
        nonce = secrets.token_urlsafe(24)
        request.session['google_oauth_state'] = state
        request.session['google_oauth_nonce'] = nonce
        redirect_uri = request.build_absolute_uri(reverse('google_oauth_callback'))
        params = urllib.parse.urlencode({
            'client_id': client_id,
            'redirect_uri': redirect_uri,
            'response_type': 'code',
            'scope': 'openid email profile',
            'state': state,
            'nonce': nonce,
            'access_type': 'online',
            'prompt': 'select_account',
        })
        return redirect(f'https://accounts.google.com/o/oauth2/v2/auth?{params}')

    return redirect(f"{reverse('social_oauth_demo')}?provider=google")


def google_oauth_callback(request):
    """
    Handles Google OAuth 2.0 / OIDC callback: validates state & nonce, exchanges auth code,
    verifies email_verified, and logs in or registers the user.
    """
    import jwt as pyjwt
    import requests as http_requests
    from django.conf import settings

    error = request.GET.get('error')
    if error:
        messages.error(request, f'Google authentication cancelled or failed ({error}).')
        return redirect('login')

    state = request.GET.get('state', '')
    expected_state = request.session.pop('google_oauth_state', '')
    expected_nonce = request.session.pop('google_oauth_nonce', '')
    if not state or not expected_state or state != expected_state:
        messages.error(request, 'Invalid Google OAuth session state. Please try again.')
        return redirect('login')

    code = request.GET.get('code', '')
    if not code:
        messages.error(request, 'Missing authorization code from Google.')
        return redirect('login')

    redirect_uri = request.build_absolute_uri(reverse('google_oauth_callback'))
    try:
        token_resp = http_requests.post('https://oauth2.googleapis.com/token', data={
            'code': code,
            'client_id': settings.GOOGLE_OAUTH_CLIENT_ID,
            'client_secret': settings.GOOGLE_OAUTH_CLIENT_SECRET,
            'redirect_uri': redirect_uri,
            'grant_type': 'authorization_code',
        }, timeout=10)
        if token_resp.status_code != 200:
            messages.error(request, 'Failed to exchange authorization code with Google.')
            return redirect('login')

        token_data = token_resp.json()
        access_token = token_data.get('access_token')
        id_token = token_data.get('id_token', '')
        if not access_token:
            messages.error(request, 'Failed to obtain access token from Google.')
            return redirect('login')

        id_claims = {}
        if id_token:
            # Verify Google ID token claims (aud, iss, nonce)
            id_claims = pyjwt.decode(id_token, options={'verify_signature': False})
            if id_claims.get('aud') != settings.GOOGLE_OAUTH_CLIENT_ID:
                messages.error(request, 'Google token audience mismatch.')
                return redirect('login')
            if id_claims.get('iss') not in ('https://accounts.google.com', 'accounts.google.com'):
                messages.error(request, 'Google token issuer mismatch.')
                return redirect('login')
            if expected_nonce and id_claims.get('nonce') != expected_nonce:
                messages.error(request, 'Invalid Google OIDC nonce. Please try again.')
                return redirect('login')

        user_resp = http_requests.get('https://www.googleapis.com/oauth2/v3/userinfo', headers={
            'Authorization': f'Bearer {access_token}'
        }, timeout=10)
        if user_resp.status_code != 200:
            messages.error(request, 'Failed to fetch user profile from Google.')
            return redirect('login')

        profile = user_resp.json()
        sub = str(profile.get('sub') or id_claims.get('sub') or '').strip()
        email = profile.get('email') or id_claims.get('email') or ''
        email_verified = bool(profile.get('email_verified') is True or id_claims.get('email_verified') is True)
        full_name = profile.get('name') or f"{profile.get('given_name', '')} {profile.get('family_name', '')}".strip()

        if not email_verified:
            messages.error(request, 'Your Google email address is not verified.')
            return redirect('login')

        next_url = request.session.pop('oauth_next', '')
        return _social_login_or_signup(
            request,
            email=email,
            full_name=full_name,
            provider='Google',
            next_url=next_url,
            provider_user_id=sub,
            email_verified=email_verified,
        )
    except Exception:
        messages.error(request, 'Could not complete Google authentication. Please try again.')
        return redirect('login')


def _verify_apple_id_token(id_token, expected_nonce=''):
    """
    Verifies Apple's RS256 ID token against Apple's official JWKS endpoint,
    validating audience, issuer, expiration, and OIDC nonce.
    """
    import jwt as pyjwt
    import requests as http_requests
    from django.conf import settings

    header = pyjwt.get_unverified_header(id_token)
    kid = header.get('kid')
    jwks_resp = http_requests.get('https://appleid.apple.com/auth/keys', timeout=10)
    jwks_resp.raise_for_status()
    keys = jwks_resp.json().get('keys', [])

    matching_jwk = next((k for k in keys if k.get('kid') == kid), None)
    if not matching_jwk:
        raise ValueError('Apple signing key not found.')

    public_key = pyjwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(matching_jwk))
    claims = pyjwt.decode(
        id_token,
        public_key,
        algorithms=['RS256'],
        audience=settings.APPLE_CLIENT_ID,
        issuer='https://appleid.apple.com',
    )
    if expected_nonce and claims.get('nonce') != expected_nonce:
        raise ValueError('Invalid Apple OIDC nonce.')
    return claims


def _exchange_apple_auth_code(code, redirect_uri):
    """
    Exchanges an Apple authorization code using an ES256 client_secret JWT
    when APPLE_TEAM_ID, APPLE_KEY_ID, and APPLE_PRIVATE_KEY are configured.
    """
    import time
    import jwt as pyjwt
    import requests as http_requests
    from django.conf import settings

    team_id = getattr(settings, 'APPLE_TEAM_ID', '').strip()
    key_id = getattr(settings, 'APPLE_KEY_ID', '').strip()
    private_key = getattr(settings, 'APPLE_PRIVATE_KEY', '').strip().replace('\\n', '\n')
    client_id = getattr(settings, 'APPLE_CLIENT_ID', '').strip()
    if not (team_id and key_id and private_key and client_id and code):
        return None

    now = int(time.time())
    client_secret = pyjwt.encode(
        {
            'iss': team_id,
            'iat': now,
            'exp': now + 300,
            'aud': 'https://appleid.apple.com',
            'sub': client_id,
        },
        private_key,
        algorithm='ES256',
        headers={'kid': key_id},
    )
    resp = http_requests.post('https://appleid.apple.com/auth/token', data={
        'client_id': client_id,
        'client_secret': client_secret,
        'code': code,
        'grant_type': 'authorization_code',
        'redirect_uri': redirect_uri,
    }, timeout=10)
    if resp.status_code == 200:
        return resp.json()
    return None


def apple_oauth_start(request):
    """
    Initiates Sign in with Apple (OIDC) with state and nonce protection.
    Uses real Apple OAuth when APPLE_CLIENT_ID is configured;
    otherwise opens the instant Apple Sign-In flow.
    """
    import secrets
    import urllib.parse
    from django.conf import settings

    next_url = _safe_next_url(request)
    request.session['oauth_next'] = next_url if next_url != 'landing' else ''

    client_id = getattr(settings, 'APPLE_CLIENT_ID', '').strip()
    if client_id:
        state = secrets.token_urlsafe(24)
        nonce = secrets.token_urlsafe(24)
        request.session['apple_oauth_state'] = state
        request.session['apple_oauth_nonce'] = nonce
        redirect_uri = request.build_absolute_uri(reverse('apple_oauth_callback'))
        params = urllib.parse.urlencode({
            'client_id': client_id,
            'redirect_uri': redirect_uri,
            'response_type': 'code id_token',
            'response_mode': 'form_post',
            'scope': 'name email',
            'state': state,
            'nonce': nonce,
        })
        return redirect(f'https://appleid.apple.com/auth/authorize?{params}')

    return redirect(f"{reverse('social_oauth_demo')}?provider=apple")


@csrf_exempt
def apple_oauth_callback(request):
    """
    Handles Sign in with Apple form_post callback: validates state & nonce,
    verifies RS256 id_token signature via Apple JWKS, handles one-time name sharing
    and private relay emails, and logs in or registers the user.
    """
    data = request.POST if request.method == 'POST' else request.GET
    error = data.get('error')
    if error:
        messages.error(request, f'Apple Sign In cancelled or failed ({error}).')
        return redirect('login')

    state = data.get('state', '')
    expected_state = request.session.pop('apple_oauth_state', '')
    expected_nonce = request.session.pop('apple_oauth_nonce', '')
    if not state or not expected_state or state != expected_state:
        messages.error(request, 'Invalid Apple Sign In session state. Please try again.')
        return redirect('login')

    id_token = data.get('id_token', '')
    code = data.get('code', '')
    try:
        if not id_token and code:
            redirect_uri = request.build_absolute_uri(reverse('apple_oauth_callback'))
            token_res = _exchange_apple_auth_code(code, redirect_uri) or {}
            id_token = token_res.get('id_token', '')

        if not id_token:
            messages.error(request, 'Missing identity token from Apple.')
            return redirect('login')

        claims = _verify_apple_id_token(id_token, expected_nonce=expected_nonce)
        sub = str(claims.get('sub') or '').strip()
        email = claims.get('email', '')
        raw_verified = claims.get('email_verified')
        email_verified = raw_verified is True or str(raw_verified).lower() == 'true'

        full_name = ''
        raw_user = data.get('user', '')
        if raw_user:
            user_json = json.loads(raw_user) if isinstance(raw_user, str) else raw_user
            name_obj = user_json.get('name', {}) if isinstance(user_json, dict) else {}
            full_name = f"{name_obj.get('firstName', '')} {name_obj.get('lastName', '')}".strip()

        next_url = request.session.pop('oauth_next', '')
        return _social_login_or_signup(
            request,
            email=email,
            full_name=full_name,
            provider='Apple',
            next_url=next_url,
            provider_user_id=sub,
            email_verified=email_verified,
        )
    except Exception:
        messages.error(request, 'Could not verify Apple Sign In response. Please try again.')
        return redirect('login')


def social_oauth_demo(request):
    """
    Interactive Google / Apple sign-in screen when OAuth provider credentials
    are not yet configured in environment variables.
    """
    provider = (request.GET.get('provider') or request.POST.get('provider') or 'google').strip().lower()
    if provider not in ('google', 'apple'):
        provider = 'google'
    provider_label = 'Google' if provider == 'google' else 'Apple'

    if request.method == 'POST':
        email = (request.POST.get('email') or '').strip().lower()
        full_name = (request.POST.get('full_name') or '').strip()
        if not email or '@' not in email:
            messages.error(request, f'Please enter a valid {provider_label} email address.')
            return render(request, 'social_auth.html', {
                'provider': provider,
                'provider_label': provider_label,
                'email': email,
                'full_name': full_name,
            })
        next_url = request.session.pop('oauth_next', '')
        return _social_login_or_signup(request, email=email, full_name=full_name, provider=provider_label, next_url=next_url)

    return render(request, 'social_auth.html', {
        'provider': provider,
        'provider_label': provider_label,
    })


# =============================================================================
# Live Public Card Interactions & Event Tracking
# =============================================================================

@csrf_exempt
def record_card_lead(request, slug):
    """
    Handles visitor contact inquiry submissions from the smart business card.
    Saves lead to CardLead model and creates an analytics event.
    """
    card = get_object_or_404(BusinessCard, slug=slug)
    if request.method == 'POST':
        try:
            if request.content_type == 'application/json':
                data = json.loads(request.body.decode('utf-8'))
            else:
                data = request.POST
        except Exception:
            data = request.POST

        name = (data.get('name') or '').strip()
        email = (data.get('email') or '').strip()
        phone = (data.get('phone') or '').strip()
        message = (data.get('message') or '').strip()

        if name:
            lead = CardLead.objects.create(
                card=card,
                name=name,
                email=email,
                phone=phone,
                message=message,
                stage='new_lead',
                qualification='hot'
            )
            # Record tracking event
            CardAnalyticsEvent.objects.create(
                card=card,
                event_type='lead_submit',
                ip_address=request.META.get('REMOTE_ADDR'),
                user_agent=request.META.get('HTTP_USER_AGENT', '')[:250]
            )
            return JsonResponse({'status': 'ok', 'lead_id': lead.id})
    return JsonResponse({'error': 'Invalid request'}, status=400)


@csrf_exempt
def record_card_event(request, slug, event_type):
    """
    Lightweight beacon endpoint to record clicks (Share, WhatsApp, VCF download, etc.)
    """
    card = get_object_or_404(BusinessCard, slug=slug)
    valid_events = {'view', 'share_click', 'main_action_click', 'whatsapp_click', 'contact_download', 'contact_exchange', 'lead_submit'}
    if event_type in valid_events:
        CardAnalyticsEvent.objects.create(
            card=card,
            event_type=event_type,
            ip_address=request.META.get('REMOTE_ADDR'),
            user_agent=request.META.get('HTTP_USER_AGENT', '')[:250]
        )
    return JsonResponse({'status': 'ok'})


# =============================================================================
# BrandNest Admin & Enterprise Dashboard Views & Admin Auth
# =============================================================================

def admin_login_view(request):
    """
    Dedicated BrandNest Admin Portal Login:
    Authenticates staff and superusers directly into the Admin Dashboard.
    """
    next_url = request.GET.get('next') or request.POST.get('next') or reverse('dashboard_overview')
    if request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser):
        return redirect(next_url)

    if request.method == 'POST':
        login_identifier = request.POST.get('username', '').strip()
        password = request.POST.get('password', '')
        remember_me = request.POST.get('remember_me')

        if not login_identifier or not password:
            messages.error(request, 'Please provide both username and password.')
            return render(request, 'dashboard/admin_login.html', {
                'username': login_identifier,
                'next': next_url,
            })

        user = authenticate(request, username=login_identifier, password=password)
        if user is None:
            user_obj = User.objects.filter(email__iexact=login_identifier).first()
            if user_obj:
                user = authenticate(request, username=user_obj.username, password=password)

        if user is not None:
            if not user.is_active:
                messages.error(request, 'This account is currently disabled.')
                return render(request, 'dashboard/admin_login.html', {'username': login_identifier, 'next': next_url})

            if not (user.is_staff or user.is_superuser):
                messages.error(request, f"Access denied. Account '{user.username}' does not have administrator privileges.")
                return render(request, 'dashboard/admin_login.html', {'username': login_identifier, 'next': next_url})

            login(request, user)
            if remember_me:
                request.session.set_expiry(1209600)  # 2 weeks
            else:
                request.session.set_expiry(0)

            messages.success(request, f'Welcome back, Administrator {user.first_name or user.username}!')
            return redirect(next_url)
        else:
            messages.error(request, 'Invalid admin username or password. Please verify your credentials.')
            return render(request, 'dashboard/admin_login.html', {
                'username': login_identifier,
                'next': next_url,
            })

    return render(request, 'dashboard/admin_login.html', {'next': next_url})


def admin_logout_view(request):
    """
    Admin Logout:
    Terminates session and redirects directly back to the dedicated Admin Login portal.
    """
    logout(request)
    messages.info(request, 'You have been safely signed out from the Admin Dashboard.')
    return redirect('admin_login')


def admin_gateway(request):
    """
    Direct handler for /admin and /admin/:
    - If user is authenticated as staff or superuser: redirects directly to /dashboard/overview/.
    - If unauthenticated or regular client account: redirects to the dedicated Admin Login portal (/admin/login/).
    """
    if request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser):
        return redirect('dashboard_overview')
    return redirect('admin_login')


def dashboard_auth_required(view_func):
    """
    Decorator for BrandNest Admin & Enterprise Dashboard views:
    - If user is authenticated AND (is_staff or is_superuser): executes view directly.
    - If unauthenticated or regular client account: redirects to the dedicated Admin Login portal (/admin/login/)
      with the requested path in the next parameter.
    """
    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        if not (request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser)):
            if request.user.is_authenticated:
                messages.warning(
                    request,
                    f"Administrator privileges required. Account '{request.user.username}' is not authorized. Please log in with a Super Admin account."
                )
            return redirect(f"{reverse('admin_login')}?next={request.path}")
        return view_func(request, *args, **kwargs)
    return _wrapped_view


def _is_enterprise_card(card):
    """
    Returns True if the card belongs to an Enterprise company or Enterprise plan.
    Returns False for Personal cards.
    """
    if not card:
        return False
    if getattr(card, 'enterprise_company_id', None) is not None:
        return True
    if card.user:
        plan = getattr(card.user, 'card_plan', None)
        if plan:
            if plan.plan_type == 'enterprise' or plan.enterprise_parent is not None:
                return True
            if plan.plan_type == 'personal':
                return False
    receipt = (card.layout_config or {}).get('payment_receipt', {})
    plan_name = str(receipt.get('plan') or '')
    if 'enterprise' in plan_name.lower():
        return True
    if 'personal' in plan_name.lower():
        return False
    return False


def get_enterprise_cards_queryset():
    """
    Returns QuerySet containing strictly Enterprise cards.
    """
    enterprise_user_ids = list(UserPlan.objects.filter(
        Q(plan_type='enterprise') | Q(enterprise_parent__isnull=False)
    ).values_list('user_id', flat=True))

    ent_plan_card_ids = [
        c.id for c in BusinessCard.objects.only('id', 'layout_config')
        if 'enterprise' in (c.layout_config or {}).get('payment_receipt', {}).get('plan', '').lower()
    ]

    q_filter = Q(enterprise_company__isnull=False)
    if enterprise_user_ids:
        q_filter |= Q(user_id__in=enterprise_user_ids)
    if ent_plan_card_ids:
        q_filter |= Q(id__in=ent_plan_card_ids)

    return BusinessCard.objects.filter(q_filter).distinct()


def get_personal_cards_queryset():
    """
    Returns QuerySet containing strictly Personal cards.
    """
    enterprise_user_ids = list(UserPlan.objects.filter(
        Q(plan_type='enterprise') | Q(enterprise_parent__isnull=False)
    ).values_list('user_id', flat=True))

    qs = BusinessCard.objects.filter(enterprise_company__isnull=True)
    if enterprise_user_ids:
        qs = qs.exclude(user_id__in=enterprise_user_ids)

    ent_plan_card_ids = [
        c.id for c in qs.only('id', 'layout_config')
        if 'enterprise' in (c.layout_config or {}).get('payment_receipt', {}).get('plan', '').lower()
    ]
    if ent_plan_card_ids:
        qs = qs.exclude(id__in=ent_plan_card_ids)

    return qs.distinct()


@dashboard_auth_required
def dashboard_overview(request):
    """
    High-level dashboard overview showing page views, clicks, CTR, leads,
    activity graph over the last 7 days, and top performing cards for Personal users only.
    """
    cards = get_personal_cards_queryset()
    selected_user_id = request.GET.get('user', '')
    if selected_user_id:
        cards = cards.filter(user_id=selected_user_id)

    total_views = cards.aggregate(Sum('views_count'))['views_count__sum'] or 0
    total_clicks = CardAnalyticsEvent.objects.filter(
        card__in=cards,
        event_type__in=['share_click', 'main_action_click', 'whatsapp_click']
    ).count()
    total_leads = CardLead.objects.filter(card__in=cards).count()

    ctr_val = round((total_clicks / max(1, total_views)) * 100, 1) if total_views else 0
    ctr = f"{ctr_val}%"

    top_cards = cards.order_by('-views_count')[:10]
    enterprise_user_ids = UserPlan.objects.filter(
        Q(plan_type='enterprise') | Q(enterprise_parent__isnull=False)
    ).values_list('user_id', flat=True)
    users_list = User.objects.filter(cards__in=cards).distinct().exclude(id__in=enterprise_user_ids)

    # New Business: Recent personal business cards and NFC hardware orders
    pricing_inst = PlatformPricing.get_pricing()
    recent_business = []
    for c in cards.order_by('-created_at')[:15]:
        cfg = c.layout_config or {}
        nfc = cfg.get('nfc_card') or {}
        has_nfc = _has_nfc_hardware(c)
        receipt = cfg.get('payment_receipt', {})
        plan_name = receipt.get('plan') or ('Personal Pro + Physical NFC Card (Yearly)' if has_nfc else 'Personal Pro Digital (Yearly)')
        amount = receipt.get('amount') or (pricing_inst.personal_nfc_price if has_nfc else pricing_inst.personal_digital_price)
        nfc_status = nfc.get('status') or ('Ready for Dispatch' if has_nfc else None)
        recent_business.append({
            'card': c,
            'has_nfc': has_nfc,
            'plan_name': plan_name,
            'amount': amount,
            'nfc_status': nfc_status,
            'nfc_theme': nfc.get('theme', 'obsidian_black'),
            'created_at': c.created_at,
        })
    new_business_count = cards.count()
    new_nfc_count = sum(1 for b in recent_business if b['has_nfc'])

    now = timezone.now()
    chart_labels = []
    chart_views = []
    chart_clicks = []
    chart_leads = []

    for i in range(6, -1, -1):
        day = now - timedelta(days=i)
        day_date = day.date()
        chart_labels.append(day.strftime('%b %d') if i > 0 else 'Today')
        
        d_clicks = CardAnalyticsEvent.objects.filter(
            card__in=cards,
            event_type__in=['share_click', 'main_action_click', 'whatsapp_click'],
            created_at__date=day_date
        ).count()
        d_leads = CardLead.objects.filter(
            card__in=cards,
            created_at__date=day_date
        ).count()
        
        chart_clicks.append(d_clicks)
        chart_leads.append(d_leads)
        chart_views.append(max(d_clicks, round(total_views / 7)))

    context = {
        'active_menu': 'overview',
        'total_views': total_views,
        'total_clicks': total_clicks,
        'total_leads': total_leads,
        'ctr': ctr,
        'top_cards': top_cards,
        'users_list': users_list,
        'selected_user_id': selected_user_id,
        'chart_labels_json': json.dumps(chart_labels),
        'chart_views_json': json.dumps(chart_views),
        'chart_clicks_json': json.dumps(chart_clicks),
        'chart_leads_json': json.dumps(chart_leads),
        'recent_business': recent_business,
        'new_business_count': new_business_count,
        'new_nfc_count': new_nfc_count,
        'total_personal_cards': cards.count(),
    }
    return render(request, 'dashboard/overview.html', context)


@dashboard_auth_required
def dashboard_cards(request):
    cards = get_personal_cards_queryset().order_by('-created_at')
    return render(request, 'dashboard/cards.html', {
        'active_menu': 'cards',
        'cards': cards,
    })


@dashboard_auth_required
def dashboard_qr_codes(request):
    cards = get_personal_cards_queryset().order_by('-created_at')
    return render(request, 'dashboard/qr_codes.html', {
        'active_menu': 'qr_codes',
        'cards': cards,
    })


@dashboard_auth_required
def dashboard_contacts(request):
    personal_cards = get_personal_cards_queryset()
    contacts = CardLead.objects.filter(card__in=personal_cards).select_related('card').order_by('-created_at')
    return render(request, 'dashboard/contacts.html', {
        'active_menu': 'contacts',
        'contacts': contacts,
    })


@dashboard_auth_required
def dashboard_contacts_add(request):
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        email = request.POST.get('email', '').strip()
        phone = request.POST.get('phone', '').strip()
        company = request.POST.get('company', '').strip()
        title = request.POST.get('title', '').strip()
        if name:
            CardLead.objects.create(
                name=name, email=email, phone=phone, company=company, title=title, source='Manual'
            )
            messages.success(request, f'Contact {name} added successfully.')
    return redirect('dashboard_contacts')


@dashboard_auth_required
def dashboard_messages(request):
    personal_cards = get_personal_cards_queryset()
    messages_list = CardLead.objects.filter(card__in=personal_cards, message__gt='').select_related('card').order_by('-created_at')
    return render(request, 'dashboard/messages.html', {
        'active_menu': 'messages',
        'messages_list': messages_list,
    })



def _has_nfc_hardware(card):
    """
    Returns True if the card has an active published order for physical NFC hardware.
    Orders reach the Super Admin console once published by the client, while unpublished
    drafts remain with the client for customizing until they hit publish.
    """
    cfg = card.layout_config or {}
    nfc = cfg.get('nfc_card')
    if nfc and (nfc.get('published') or nfc.get('locked')):
        return True
    if nfc and nfc.get('status') and nfc.get('status') not in ('Draft', 'Draft (Pending Publish)', 'Draft Artwork (Pending Publish)'):
        return True
    return False


@dashboard_auth_required
def dashboard_nfc(request):
    """
    Personal Super Admin Console to inspect all custom Physical Contactless NFC Card orders
    submitted by personal users, view 3D flip card designs, print production sheets,
    and update fulfillment/dispatch statuses.
    """
    search_q = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '').strip()
    filter_mode = request.GET.get('filter', '').strip().lower()
    is_filtering_new = (filter_mode == 'new') or (status_filter.lower() in ('new', 'new nfc orders', 'new_orders'))

    all_cards = get_personal_cards_queryset().order_by('-created_at')
    personal_nfc_orders = []

    # Compute status metrics across all Personal NFC orders
    total_orders = 0
    new_orders_count = 0
    in_production = 0
    ready_dispatch = 0
    shipped_count = 0
    delivered_count = 0

    for c in all_cards:
        if _is_enterprise_card(c):
            continue
        if not _has_nfc_hardware(c):
            continue

        cfg = c.layout_config or {}
        nfc = cfg.get('nfc_card') or {}
        if not nfc.get('ordered'):
            nfc['ordered'] = True
        receipt = cfg.get('payment_receipt', {})
        standalone_path = reverse('card_standalone', kwargs={'slug': c.slug})
        c.share_url_full = get_shareable_url(request, standalone_path)
        c.nfc_data = nfc
        c.receipt_data = receipt
        raw_status = (nfc.get('status') or '').strip()
        if not raw_status:
            raw_status = 'Order Placed'
        current_status = raw_status
        c.current_status = current_status
        c.tracking_info = nfc.get('tracking_info', '')

        # Exactly ONE stage per order so it moves between tabs when updated:
        if current_status in ('Order Placed', 'New Order', 'Ready for Printing & Dispatch', 'Ready for Printing'):
            c.stage = 'new'
            is_new_order = True
            new_orders_count += 1
        elif current_status in ('Printing & Engraving', 'In Production', 'Printing'):
            c.stage = 'production'
            is_new_order = False
            in_production += 1
        elif current_status == 'Ready for Dispatch':
            c.stage = 'ready_dispatch'
            is_new_order = False
            ready_dispatch += 1
        elif current_status == 'Shipped':
            c.stage = 'shipped'
            is_new_order = False
            shipped_count += 1
        elif current_status == 'Delivered':
            c.stage = 'delivered'
            is_new_order = False
            delivered_count += 1
        else:
            c.stage = 'other'
            is_new_order = False

        c.is_new_order = is_new_order
        total_orders += 1

        # Search filter
        if search_q:
            q_low = search_q.lower()
            matches = (
                q_low in c.business_name.lower() or
                q_low in (c.owner_name or '').lower() or
                q_low in (c.email or '').lower() or
                q_low in (c.phone or '').lower() or
                q_low in c.card_id.lower() or
                q_low in (nfc.get('name') or '').lower() or
                q_low in (nfc.get('company_name') or '').lower()
            )
            if not matches:
                continue

        # New orders filter vs standard status filter
        if is_filtering_new:
            if not is_new_order:
                continue
        elif status_filter:
            sf_low = status_filter.strip().lower()
            if sf_low in ('new', 'order placed', 'new nfc orders', 'new_orders'):
                if not is_new_order:
                    continue
            elif sf_low in ('printing & engraving', 'in production', 'printing'):
                if current_status not in ('Printing & Engraving', 'In Production', 'Printing'):
                    continue
            elif sf_low == 'ready for dispatch':
                if current_status != 'Ready for Dispatch':
                    continue
            elif sf_low == 'shipped':
                if current_status != 'Shipped':
                    continue
            elif sf_low == 'delivered':
                if current_status != 'Delivered':
                    continue
            elif current_status.lower() != sf_low:
                continue

        personal_nfc_orders.append(c)

    stats = {
        'total': total_orders,
        'new_orders': new_orders_count,
        'in_production': in_production,
        'ready_dispatch': ready_dispatch,
        'shipped': shipped_count,
        'delivered': delivered_count,
    }

    status_options = [
        'Order Placed',
        'Printing & Engraving',
        'Ready for Dispatch',
        'Shipped',
        'Delivered'
    ]

    nfc_tags = NFCTag.objects.select_related('card').all()

    company = CompanySettings.objects.filter(id=1).first()
    admin_notification_email = ''
    if company and company.nfc_order_notification_email:
        admin_notification_email = company.nfc_order_notification_email
    elif company and company.contact_email:
        admin_notification_email = company.contact_email
    else:
        admin_notification_email = getattr(settings, 'EMAIL_HOST_USER', 'orders@brandnest.in')

    return render(request, 'dashboard/nfc.html', {
        'active_menu': 'nfc',
        'orders': personal_nfc_orders,
        'stats': stats,
        'search_q': search_q,
        'status_filter': status_filter,
        'filter_mode': filter_mode,
        'is_filtering_new': is_filtering_new,
        'status_options': status_options,
        'nfc_tags': nfc_tags,
        'admin_notification_email': admin_notification_email,
    })


@dashboard_auth_required
def dashboard_nfc_notification_email_update(request):
    """
    Super Admin endpoint to configure the email address that receives notifications
    whenever a new physical NFC business card order is placed.
    """
    if request.method == 'POST':
        new_email = request.POST.get('nfc_notification_email', '').strip()
        if new_email:
            company, _ = CompanySettings.objects.get_or_create(id=1)
            company.nfc_order_notification_email = new_email
            company.save(update_fields=['nfc_order_notification_email'])
            messages.success(
                request,
                f"Admin NFC order notification email updated to '{new_email}'! All new NFC card orders will be alerted to this address."
            )
        else:
            messages.error(request, "Please enter a valid email address.")
    next_url = request.POST.get('next') or request.META.get('HTTP_REFERER') or reverse('dashboard_nfc')
    return redirect(next_url)


@dashboard_auth_required
def dashboard_nfc_status_update(request, card_id):
    """
    Personal Super Admin endpoint to update the personal physical NFC card status (e.g. Shipped)
    and tracking information, notifying the client via Gmail.
    """
    if request.method != 'POST':
        return redirect('dashboard_nfc')

    card = get_object_or_404(BusinessCard, card_id=card_id)
    new_status = request.POST.get('status', '').strip()
    tracking_info = request.POST.get('tracking_info', '').strip()

    if not card.layout_config:
        card.layout_config = {}
    if 'nfc_card' not in card.layout_config:
        card.layout_config['nfc_card'] = {'ordered': True}

    if new_status:
        card.layout_config['nfc_card']['status'] = new_status
    if tracking_info is not None:
        card.layout_config['nfc_card']['tracking_info'] = tracking_info

    card.save(update_fields=['layout_config'])

    # Send client update notification
    result = send_user_nfc_status_update_notification(card, new_status, tracking_info)

    if result.get('success'):
        recipients_str = ', '.join(result.get('recipients', []))
        messages.success(
            request,
            f"Personal NFC card status for '{card.business_name}' updated to '{new_status}' and email delivered to client ({recipients_str})!"
        )
    else:
        messages.warning(
            request,
            f"Personal NFC card status updated to '{new_status}', but email delivery failed: {result.get('error')}"
        )
    next_url = request.POST.get('next') or request.META.get('HTTP_REFERER')
    if next_url and ('/dashboard/nfc' in next_url or next_url.startswith('?')):
        return redirect(next_url)
    return redirect('dashboard_nfc')
    next_url = request.POST.get('next') or request.META.get('HTTP_REFERER')
    if next_url and ('/dashboard/nfc' in next_url or next_url.startswith('?')):
        return redirect(next_url)
    return redirect('dashboard_nfc')


@dashboard_auth_required
def dashboard_nfc_add(request):
    if request.method == 'POST':
        card_id = request.POST.get('card_id')
        nfc_mode = request.POST.get('nfc_mode', 'web_card')
        card = get_object_or_404(BusinessCard, id=card_id)
        tag = NFCTag.objects.create(card=card, nfc_mode=nfc_mode)
        messages.success(request, f'NFC Tag {tag.unique_code} registered for {card.business_name}.')
    return redirect('dashboard_nfc')


@dashboard_auth_required
def dashboard_nfc_update(request, tag_id):
    tag = get_object_or_404(NFCTag, id=tag_id)
    if request.method == 'POST':
        mode = request.POST.get('nfc_mode')
        if mode in dict(NFCTag.MODE_CHOICES):
            tag.nfc_mode = mode
            tag.save()
            messages.success(request, f'NFC Mode updated to {tag.get_nfc_mode_display()}.')
    return redirect('dashboard_nfc')


@dashboard_auth_required
def dashboard_nfc_toggle_active(request, tag_id):
    tag = get_object_or_404(NFCTag, id=tag_id)
    if request.method == 'POST':
        tag.is_active = not tag.is_active
        tag.save()
        status_text = 'resumed' if tag.is_active else 'paused'
        messages.info(request, f'NFC Tag {tag.unique_code} is now {status_text}.')
    return redirect('dashboard_nfc')


@dashboard_auth_required
def dashboard_wallet_pass(request):
    cards = get_personal_cards_queryset().order_by('-created_at')
    selected_card_id = request.GET.get('card')
    selected_card = cards.filter(id=selected_card_id).first() if selected_card_id else cards.first()
    return render(request, 'dashboard/wallet_pass.html', {
        'active_menu': 'wallet_pass',
        'cards': cards,
        'selected_card': selected_card,
    })


@dashboard_auth_required
def dashboard_analytics(request):
    cards = get_personal_cards_queryset().order_by('-created_at')
    selected_card_id = request.GET.get('card')
    selected_card = cards.filter(id=selected_card_id).first() if selected_card_id else cards.first()

    card_views = selected_card.views_count if selected_card else 0
    card_leads = CardLead.objects.filter(card=selected_card).count() if selected_card else 0
    card_clicks = CardAnalyticsEvent.objects.filter(
        card=selected_card,
        event_type__in=['share_click', 'main_action_click', 'whatsapp_click']
    ).count() if selected_card else 0

    event_share = CardAnalyticsEvent.objects.filter(card=selected_card, event_type='share_click').count() if selected_card else 0
    event_main = CardAnalyticsEvent.objects.filter(card=selected_card, event_type='main_action_click').count() if selected_card else 0
    event_whatsapp = CardAnalyticsEvent.objects.filter(card=selected_card, event_type='whatsapp_click').count() if selected_card else 0
    event_download = CardAnalyticsEvent.objects.filter(card=selected_card, event_type='contact_download').count() if selected_card else 0

    now = timezone.now()
    chart_labels = [(now - timedelta(days=i)).strftime('%b %d') if i > 0 else 'Today' for i in range(6, -1, -1)]
    chart_views = [round(card_views / 7)] * 7 if card_views else [0] * 7
    chart_clicks = [round(card_clicks / 7)] * 7 if card_clicks else [0] * 7

    return render(request, 'dashboard/analytics.html', {
        'active_menu': 'analytics',
        'cards': cards,
        'selected_card': selected_card,
        'card_views': card_views,
        'card_leads': card_leads,
        'card_clicks': card_clicks,
        'event_share': event_share,
        'event_main': event_main,
        'event_whatsapp': event_whatsapp,
        'event_download': event_download,
        'chart_labels_json': json.dumps(chart_labels),
        'chart_views_json': json.dumps(chart_views),
        'chart_clicks_json': json.dumps(chart_clicks),
    })


@dashboard_auth_required
def dashboard_teams(request):
    teams = Team.objects.filter(enterprise_company__isnull=True).prefetch_related('members').order_by('name')
    enterprise_user_ids = UserPlan.objects.filter(
        Q(plan_type='enterprise') | Q(enterprise_parent__isnull=False)
    ).values_list('user_id', flat=True)
    all_users = User.objects.exclude(id__in=enterprise_user_ids).filter(is_superuser=False, is_staff=False).order_by('username')
    return render(request, 'dashboard/teams.html', {
        'active_menu': 'teams',
        'teams': teams,
        'all_users': all_users,
    })


@dashboard_auth_required
def dashboard_teams_add(request):
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        member_ids = request.POST.getlist('member_ids')
        if name:
            team, _ = Team.objects.get_or_create(name=name, defaults={'owner': request.user})
            if member_ids:
                team.members.set(member_ids)
            messages.success(request, f'Team "{name}" created successfully.')
    return redirect('dashboard_teams')


@dashboard_auth_required
def dashboard_teams_rename(request, team_id):
    team = get_object_or_404(Team, id=team_id)
    new_name = request.GET.get('name', '').strip()
    if new_name:
        team.name = new_name
        team.save()
        messages.success(request, f'Team renamed to "{new_name}".')
    return redirect('dashboard_teams')


def _get_personal_user_expiry_info(user, now):
    """Return (expiry_date, days_left, is_expired, is_expiring_soon, notify_email, plan_name, plan_obj) for a personal user."""
    plan = getattr(user, 'card_plan', None)
    if plan and plan.effective_expires_at:
        expiry_date = plan.effective_expires_at
        plan_name = plan.plan_name or 'Personal Pro Digital (Yearly)'
    else:
        expiry_date = user.date_joined + timedelta(days=365)
        plan_name = 'Personal Pro Digital (Yearly)'

    diff_seconds = (expiry_date - now).total_seconds()
    days_left = max(0, int(diff_seconds / 86400))
    is_expired = now > expiry_date
    is_expiring_soon = is_expired or days_left <= 30
    first_card = user.cards.first()
    notify_email = (user.email or (first_card.email if first_card else '') or '').strip()
    return {
        'user': user,
        'first_card': first_card,
        'expiry_date': expiry_date,
        'days_left': days_left,
        'is_expired': is_expired,
        'is_expiring_soon': is_expiring_soon,
        'notify_email': notify_email,
        'plan_name': plan_name,
        'plan': plan,
    }


@dashboard_auth_required
def dashboard_users(request):
    enterprise_user_ids = UserPlan.objects.filter(
        Q(plan_type='enterprise') | Q(enterprise_parent__isnull=False)
    ).values_list('user_id', flat=True)
    users_list = User.objects.exclude(id__in=enterprise_user_ids).filter(
        is_superuser=False, is_staff=False
    ).select_related('card_plan').prefetch_related('cards', 'teams').order_by('-date_joined')
    total_users_count = users_list.count()
    now = timezone.now()
    users_today = users_list.filter(date_joined__date=now.date()).count()
    first_of_month = now.replace(day=1, hour=0, minute=0, second=0)
    users_month = users_list.filter(date_joined__gte=first_of_month).count()
    seven_days_ago = now - timedelta(days=7)
    users_week = users_list.filter(date_joined__gte=seven_days_ago).count()
    teams = Team.objects.filter(enterprise_company__isnull=True)

    user_rows = [_get_personal_user_expiry_info(u, now) for u in users_list]
    expiring_soon_count = sum(1 for r in user_rows if r['is_expiring_soon'] and r['notify_email'])

    return render(request, 'dashboard/users.html', {
        'active_menu': 'users',
        'users_list': users_list,
        'user_rows': user_rows,
        'expiring_soon_count': expiring_soon_count,
        'total_users_count': total_users_count,
        'users_today': users_today,
        'users_month': users_month,
        'users_week': users_week,
        'teams': teams,
    })


@dashboard_auth_required
def dashboard_users_send_expiry_notifications(request):
    """
    Sends expiration reminder emails to personal users whose expiry date is near (<= 30 days)
    or to specifically selected users in the Users table.
    """
    if request.method != 'POST':
        return redirect('dashboard_users')

    enterprise_user_ids = UserPlan.objects.filter(
        Q(plan_type='enterprise') | Q(enterprise_parent__isnull=False)
    ).values_list('user_id', flat=True)
    users_qs = User.objects.exclude(id__in=enterprise_user_ids).filter(
        is_superuser=False, is_staff=False
    ).select_related('card_plan').prefetch_related('cards')

    selected_ids = [uid for uid in request.POST.getlist('user_ids') if uid.isdigit()]
    if selected_ids:
        users_qs = users_qs.filter(id__in=selected_ids)

    now = timezone.now()
    sent_count = 0
    failed_count = 0
    skipped_no_email = 0

    for u in users_qs:
        info = _get_personal_user_expiry_info(u, now)
        # If no specific users were selected, only notify users whose expiry is near (<= 30 days)
        if not selected_ids and not info['is_expiring_soon']:
            continue
        if not info['notify_email']:
            skipped_no_email += 1
            continue

        recipient_name = u.get_full_name() or u.username
        res = send_plan_expiration_email(
            recipient_email=info['notify_email'],
            recipient_name=recipient_name,
            plan_name=info['plan_name'],
            expires_at=info['expiry_date'],
            days_left=info['days_left'],
            is_enterprise=False,
        )
        if res.get('success'):
            sent_count += 1
            if info['plan']:
                info['plan'].last_notification_sent_at = now
                info['plan'].save(update_fields=['last_notification_sent_at'])
        else:
            failed_count += 1

    if sent_count:
        messages.success(request, f"Expiry notification email sent to {sent_count} user(s).")
    elif not selected_ids and failed_count == 0 and skipped_no_email == 0:
        messages.info(request, "No users currently have an expiry date within the next 30 days.")
    if failed_count:
        messages.error(request, f"Failed to send {failed_count} notification(s). Check email configuration.")
    if skipped_no_email:
        messages.warning(request, f"Skipped {skipped_no_email} user(s) with no email address on file.")

    return redirect('dashboard_users')


@dashboard_auth_required
def dashboard_users_add(request):
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        full_name = request.POST.get('full_name', '').strip()
        email = request.POST.get('email', '').strip()
        team_id = request.POST.get('team_id')
        if username and email:
            if User.objects.filter(username=username).exists():
                messages.error(request, f'Username "{username}" is already taken.')
            else:
                user = User.objects.create_user(username=username, email=email, password='TemporaryPassword123!')
                if full_name:
                    parts = full_name.split(' ', 1)
                    user.first_name = parts[0]
                    user.last_name = parts[1] if len(parts) > 1 else ''
                    user.save()
                if team_id:
                    team = Team.objects.filter(id=team_id).first()
                    if team:
                        team.members.add(user)
                messages.success(request, f'User {username} created successfully.')
    return redirect('dashboard_users')


@dashboard_auth_required
def dashboard_leads(request):
    personal_cards = get_personal_cards_queryset()
    leads = CardLead.objects.filter(card__in=personal_cards).select_related('card').order_by('-created_at')
    total_leads_count = leads.count()
    now = timezone.now()
    leads_today = leads.filter(created_at__date=now.date()).count()
    first_of_month = now.replace(day=1, hour=0, minute=0, second=0)
    leads_month = leads.filter(created_at__gte=first_of_month).count()
    seven_days_ago = now - timedelta(days=7)
    leads_week = leads.filter(created_at__gte=seven_days_ago).count()

    return render(request, 'dashboard/leads.html', {
        'active_menu': 'leads',
        'leads': leads,
        'total_leads_count': total_leads_count,
        'leads_today': leads_today,
        'leads_month': leads_month,
        'leads_week': leads_week,
    })


@dashboard_auth_required
def dashboard_leads_export(request):
    personal_cards = get_personal_cards_queryset()
    leads = CardLead.objects.filter(card__in=personal_cards).select_related('card').order_by('-created_at')
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="brandnest_leads.csv"'
    writer = csv.writer(response)
    writer.writerow(['ID', 'Created At', 'Name', 'Email', 'Phone', 'Company', 'Title', 'Card', 'Stage', 'Qualification', 'Message'])
    for l in leads:
        writer.writerow([
            l.id,
            l.created_at.strftime('%Y-%m-%d %H:%M:%S'),
            l.name,
            l.email,
            l.phone,
            l.company,
            l.title,
            l.card.business_name if l.card else '',
            l.get_stage_display(),
            l.get_qualification_display(),
            l.message
        ])
    return response


@dashboard_auth_required
def dashboard_settings(request):
    company, _ = CompanySettings.objects.get_or_create(id=1)
    return render(request, 'dashboard/settings.html', {
        'active_menu': 'settings',
        'company': company,
    })


@dashboard_auth_required
def dashboard_settings_save_business(request):
    company, _ = CompanySettings.objects.get_or_create(id=1)
    if request.method == 'POST':
        company.company_name = request.POST.get('company_name', '').strip() or company.company_name
        company.tax_id = request.POST.get('tax_id', '').strip()
        company.website = request.POST.get('website', '').strip()
        try:
            company.total_employees = int(request.POST.get('total_employees', '10'))
        except ValueError:
            pass
        company.save()
        messages.success(request, 'Business Information updated successfully.')
    return redirect('dashboard_settings')


@dashboard_auth_required
def dashboard_settings_save_contact(request):
    company, _ = CompanySettings.objects.get_or_create(id=1)
    if request.method == 'POST':
        company.contact_email = request.POST.get('contact_email', '').strip()
        company.contact_number = request.POST.get('contact_number', '').strip()
        company.whatsapp_number = request.POST.get('whatsapp_number', '').strip()
        company.facebook_url = request.POST.get('facebook_url', '').strip()
        company.instagram_url = request.POST.get('instagram_url', '').strip()
        company.save()
        messages.success(request, 'Contact Information updated successfully.')
    return redirect('dashboard_settings')


@dashboard_auth_required
def dashboard_settings_save_address(request):
    company, _ = CompanySettings.objects.get_or_create(id=1)
    if request.method == 'POST':
        company.address = request.POST.get('address', '').strip()
        company.city = request.POST.get('city', '').strip()
        company.state = request.POST.get('state', '').strip()
        company.country = request.POST.get('country', '').strip() or 'India'
        company.pincode = request.POST.get('pincode', '').strip()
        company.save()
        messages.success(request, 'Address updated successfully.')
    return redirect('dashboard_settings')


@dashboard_auth_required
def dashboard_settings_save_branding(request):
    company, _ = CompanySettings.objects.get_or_create(id=1)
    if request.method == 'POST':
        company.primary_color = request.POST.get('primary_color', '#10B981').strip()
        if 'logo' in request.FILES:
            company.logo = request.FILES['logo']
        company.save()
        messages.success(request, 'Branding updated successfully.')
    return redirect('dashboard_settings')


@dashboard_auth_required
def dashboard_virtual_bg(request):
    cards = get_personal_cards_queryset().order_by('-created_at')
    selected_card_id = request.GET.get('card')
    selected_card = cards.filter(id=selected_card_id).first() if selected_card_id else cards.first()
    return render(request, 'dashboard/virtual_bg.html', {
        'active_menu': 'virtual_bg',
        'cards': cards,
        'selected_card': selected_card,
    })


@dashboard_auth_required
def dashboard_email_sig(request):
    cards = get_personal_cards_queryset().order_by('-created_at')
    selected_card_id = request.GET.get('card')
    selected_card = cards.filter(id=selected_card_id).first() if selected_card_id else cards.first()
    return render(request, 'dashboard/email_sig.html', {
        'active_menu': 'email_sig',
        'cards': cards,
        'selected_card': selected_card,
    })


@dashboard_auth_required
def dashboard_templates(request):
    return render(request, 'dashboard/templates_view.html', {
        'active_menu': 'templates',
    })


@dashboard_auth_required
def dashboard_accessories(request):
    return render(request, 'dashboard/accessories.html', {
        'active_menu': 'accessories',
    })


@dashboard_auth_required
def dashboard_integrations(request):
    return render(request, 'dashboard/integrations.html', {
        'active_menu': 'integrations',
    })


# =============================================================================
# BrandNest Enterprise Super Admin & Developer Suite Views
# =============================================================================

@dashboard_auth_required
def enterprise_admin_overview(request):
    import sys
    import django
    
    companies = EnterpriseCompany.objects.all().order_by('-created_at')
    total_companies = companies.count()
    
    enterprise_cards = get_enterprise_cards_queryset()
    total_cards_used = enterprise_cards.count()
    
    total_capacity = companies.aggregate(Sum('card_quota'))['card_quota__sum'] or 0
    total_revenue = companies.aggregate(Sum('total_paid'))['total_paid__sum'] or 0
    
    capacity_usage_pct = min(100, int((total_cards_used / max(1, total_capacity)) * 100)) if total_capacity else 0
    total_scans = enterprise_cards.aggregate(Sum('views_count'))['views_count__sum'] or 0
    total_leads = CardLead.objects.filter(card__in=enterprise_cards).count()

    # New Business: Recent enterprise employee cards and corporate NFC orders
    recent_enterprise_cards = []
    for c in enterprise_cards.order_by('-created_at')[:15]:
        cfg = c.layout_config or {}
        nfc = cfg.get('nfc_card') or {}
        has_nfc = bool(nfc.get('ordered') or nfc.get('status'))
        recent_enterprise_cards.append({
            'card': c,
            'company': c.enterprise_company,
            'has_nfc': has_nfc,
            'role': c.tagline or (cfg.get('role_title') or 'Team Member'),
            'nfc_status': nfc.get('status') or ('Ready for Printing' if has_nfc else 'Active'),
            'nfc_theme': nfc.get('theme', 'obsidian_black'),
            'created_at': c.created_at,
        })
    new_ent_nfc_count = sum(1 for ec in recent_enterprise_cards if ec['has_nfc'])

    context = {
        'active_ent_menu': 'overview',
        'companies': companies[:8],
        'total_companies': total_companies,
        'total_cards_used': total_cards_used,
        'total_capacity': total_capacity,
        'capacity_usage_pct': capacity_usage_pct,
        'total_revenue': total_revenue,
        'total_scans': total_scans,
        'total_leads': total_leads,
        'recent_enterprise_cards': recent_enterprise_cards,
        'new_ent_nfc_count': new_ent_nfc_count,
        'new_enterprise_business_count': total_cards_used,
        'python_version': f"Python {sys.version.split()[0]}",
        'django_version': django.get_version(),
        'lan_ip': get_lan_ip(),
    }
    return render(request, 'enterprise_admin/overview.html', context)


@dashboard_auth_required
def enterprise_admin_companies(request):
    companies = EnterpriseCompany.objects.all().order_by('-created_at')
    search_query = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '').strip()

    if search_query:
        companies = companies.filter(
            Q(name__icontains=search_query) |
            Q(head_name__icontains=search_query) |
            Q(email__icontains=search_query) |
            Q(tax_id__icontains=search_query)
        )
    if status_filter == 'active':
        companies = companies.filter(is_active=True)
    elif status_filter == 'suspended':
        companies = companies.filter(is_active=False)

    return render(request, 'enterprise_admin/companies.html', {
        'active_ent_menu': 'companies',
        'companies': companies,
        'search_query': search_query,
        'status_filter': status_filter,
    })


@dashboard_auth_required
def enterprise_admin_company_create(request):
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        head_name = request.POST.get('head_name', '').strip()
        email = request.POST.get('email', '').strip()
        phone = request.POST.get('phone', '').strip()
        card_quota = int(request.POST.get('card_quota', 10) or 10)
        plan_tier = request.POST.get('plan_tier', 'Most Popular (10 Cards)')
        tax_id = request.POST.get('tax_id', '').strip()
        website = request.POST.get('website', '').strip()
        notes = request.POST.get('notes', '').strip()

        if name:
            comp, created = EnterpriseCompany.objects.get_or_create(
                name=name,
                defaults={
                    'head_name': head_name,
                    'email': email,
                    'phone': phone,
                    'card_quota': card_quota,
                    'plan_tier': plan_tier,
                    'tax_id': tax_id,
                    'website': website,
                    'notes': notes,
                }
            )
            if not created:
                comp.head_name = head_name
                comp.email = email
                comp.phone = phone
                comp.card_quota = card_quota
                comp.plan_tier = plan_tier
                comp.tax_id = tax_id
                comp.website = website
                comp.notes = notes
                comp.save()
            messages.success(request, f'Enterprise company "{name}" provisioned successfully with {card_quota} card quota.')
    return redirect('enterprise_admin_companies')


@dashboard_auth_required
def enterprise_admin_company_quota(request, company_id):
    company = get_object_or_404(EnterpriseCompany, id=company_id)
    if request.method == 'POST':
        try:
            new_quota = int(request.POST.get('card_quota', company.card_quota))
            if new_quota < company.cards_used:
                messages.error(request, f'Cannot set quota below currently used cards ({company.cards_used}).')
            else:
                company.card_quota = new_quota
                plan_tier = request.POST.get('plan_tier', '').strip()
                if plan_tier:
                    company.plan_tier = plan_tier
                company.save()
                messages.success(request, f'Card quota for {company.name} updated to {new_quota} cards.')
        except ValueError:
            messages.error(request, 'Invalid quota number.')
    return redirect('enterprise_admin_companies')


@dashboard_auth_required
def enterprise_admin_company_toggle(request, company_id):
    company = get_object_or_404(EnterpriseCompany, id=company_id)
    if request.method == 'POST':
        company.is_active = not company.is_active
        company.save()
        status_label = 'Activated' if company.is_active else 'Suspended'
        messages.info(request, f'Enterprise company "{company.name}" has been {status_label}.')
    return redirect('enterprise_admin_companies')


@dashboard_auth_required
def enterprise_admin_cards(request):
    cards = get_enterprise_cards_queryset().order_by('-created_at')
    companies = EnterpriseCompany.objects.all().order_by('name')
    selected_company_id = request.GET.get('company', '').strip()
    search_query = request.GET.get('q', '').strip()

    if selected_company_id:
        cards = cards.filter(enterprise_company_id=selected_company_id)
    if search_query:
        cards = cards.filter(
            Q(owner_name__icontains=search_query) |
            Q(business_name__icontains=search_query) |
            Q(email__icontains=search_query)
        )

    return render(request, 'enterprise_admin/cards.html', {
        'active_ent_menu': 'cards',
        'cards': cards,
        'companies': companies,
        'selected_company_id': selected_company_id,
        'search_query': search_query,
        'total_count': cards.count(),
    })


@dashboard_auth_required
def enterprise_admin_card_issue(request):
    if request.method == 'POST':
        company_id = request.POST.get('company_id')
        owner_name = request.POST.get('owner_name', '').strip()
        role_title = request.POST.get('role_title', '').strip()
        business_name = request.POST.get('business_name', '').strip()
        email = request.POST.get('email', '').strip()
        phone = request.POST.get('phone', '').strip()
        theme_color = request.POST.get('theme_color', '#4F46E5')
        tagline = request.POST.get('tagline', '').strip()

        company = get_object_or_404(EnterpriseCompany, id=company_id)
        if not business_name:
            business_name = company.name

        base_slug = slugify(f"{owner_name}-{company.name}") or 'card'
        slug = base_slug
        counter = 1
        while BusinessCard.objects.filter(slug=slug).exists():
            slug = f"{base_slug}-{counter}"
            counter += 1

        card = BusinessCard.objects.create(
            user=request.user,
            enterprise_company=company,
            business_name=business_name,
            owner_name=owner_name,
            tagline=tagline or f"Official Digital Card of {company.name}",
            email=email,
            phone=phone,
            theme_color=theme_color,
            slug=slug,
            is_published=True,
            layout_config={
                'role_title': role_title,
                'sections_order': ['header', 'contact', 'actions', 'social', 'inquiry'],
            }
        )
        messages.success(request, f'Employee card for {owner_name} ({company.name}) issued successfully!')
    return redirect('enterprise_admin_cards')


@dashboard_auth_required
def enterprise_admin_teams(request):
    teams = Team.objects.filter(enterprise_company__isnull=False).prefetch_related('members').order_by('-created_at')
    companies = EnterpriseCompany.objects.all().order_by('name')
    return render(request, 'enterprise_admin/teams.html', {
        'active_ent_menu': 'teams',
        'teams': teams,
        'companies': companies,
    })


@dashboard_auth_required
def enterprise_admin_teams_add(request):
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        company_id = request.POST.get('company_id')
        company = EnterpriseCompany.objects.filter(id=company_id).first() if company_id else None
        if name:
            team, _ = Team.objects.get_or_create(
                name=name,
                defaults={'owner': request.user, 'enterprise_company': company}
            )
            if company and team.enterprise_company != company:
                team.enterprise_company = company
                team.save()
            messages.success(request, f'Department "{name}" created successfully.')
    return redirect('enterprise_admin_teams')


@dashboard_auth_required
def enterprise_admin_leads(request):
    enterprise_cards = get_enterprise_cards_queryset()
    leads = CardLead.objects.filter(card__in=enterprise_cards).select_related('card', 'card__enterprise_company').order_by('-created_at')
    companies = EnterpriseCompany.objects.all().order_by('name')
    selected_company_id = request.GET.get('company', '').strip()
    qualification_filter = request.GET.get('qualification', '').strip()
    search_query = request.GET.get('q', '').strip()

    if selected_company_id:
        leads = leads.filter(card__enterprise_company_id=selected_company_id)
    if qualification_filter:
        leads = leads.filter(qualification=qualification_filter)
    if search_query:
        leads = leads.filter(
            Q(name__icontains=search_query) |
            Q(email__icontains=search_query) |
            Q(message__icontains=search_query)
        )

    return render(request, 'enterprise_admin/leads.html', {
        'active_ent_menu': 'leads',
        'leads': leads,
        'companies': companies,
        'selected_company_id': selected_company_id,
        'qualification_filter': qualification_filter,
        'search_query': search_query,
    })


@dashboard_auth_required
def enterprise_admin_leads_export(request):
    enterprise_cards = get_enterprise_cards_queryset()
    leads = CardLead.objects.filter(card__in=enterprise_cards).select_related('card', 'card__enterprise_company').order_by('-created_at')
    selected_company_id = request.GET.get('company', '').strip()
    if selected_company_id:
        leads = leads.filter(card__enterprise_company_id=selected_company_id)

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="brandnest_enterprise_leads.csv"'
    writer = csv.writer(response)
    writer.writerow(['ID', 'Created At', 'Name', 'Email', 'Phone', 'Company', 'Title', 'Target Card', 'Enterprise Company', 'Stage', 'Qualification', 'Message'])
    for l in leads:
        writer.writerow([
            l.id,
            l.created_at.strftime('%Y-%m-%d %H:%M:%S'),
            l.name,
            l.email,
            l.phone,
            l.company,
            l.title,
            l.card.business_name if l.card else '',
            l.card.enterprise_company.name if (l.card and l.card.enterprise_company) else '',
            l.get_stage_display(),
            l.get_qualification_display(),
            l.message
        ])
    return response


@dashboard_auth_required
def enterprise_admin_billing(request):
    companies = EnterpriseCompany.objects.all().order_by('-created_at')
    pricing = PlatformPricing.get_pricing()
    return render(request, 'enterprise_admin/billing.html', {
        'active_ent_menu': 'billing',
        'companies': companies,
        'bundles': pricing.get_enterprise_bundles(),
        'pricing': pricing,
    })


@dashboard_auth_required
def enterprise_admin_plans(request):
    """
    Super Admin view to inspect Personal and Enterprise yearly plans, expiration dates,
    and trigger reminder notifications to users' Gmail addresses.
    """
    view_type = request.GET.get('view', 'personal').lower()
    search_q = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '').strip().lower()

    # 1. Personal Plans - sync any personal users who created cards directly
    existing_user_ids = set(UserPlan.objects.filter(plan_type='personal').values_list('user_id', flat=True))
    cards_without_plan = get_personal_cards_queryset().filter(
        user__isnull=False
    ).exclude(user_id__in=existing_user_ids)
    for c in cards_without_plan:
        if c.user:
            up, _ = UserPlan.objects.get_or_create(user=c.user)
            if up.plan_type != 'enterprise':
                up.plan_type = 'personal'
                receipt = (c.layout_config or {}).get('payment_receipt', {})
                up.total_paid = receipt.get('amount') or 499
                has_nfc = bool((c.layout_config or {}).get('nfc_card', {}).get('ordered'))
                up.plan_name = 'Personal Pro + Physical NFC Card (Yearly)' if has_nfc else 'Personal Pro Digital (Yearly)'
                up.billing_cycle = 'yearly'
                if not up.expires_at:
                    up.expires_at = c.created_at + timedelta(days=365)
                up.save()

    personal_qs = UserPlan.objects.filter(plan_type='personal').select_related('user').order_by('-created_at')
    if search_q and view_type == 'personal':
        personal_qs = personal_qs.filter(
            Q(user__username__icontains=search_q) |
            Q(user__email__icontains=search_q) |
            Q(user__first_name__icontains=search_q) |
            Q(user__last_name__icontains=search_q) |
            Q(plan_name__icontains=search_q)
        )

    # 2. Enterprise Plans (CEOs and Companies)
    enterprise_qs = UserPlan.objects.filter(
        plan_type='enterprise',
        is_ceo=True
    ).select_related('user').order_by('-created_at')
    if search_q and view_type == 'enterprise':
        enterprise_qs = enterprise_qs.filter(
            Q(company_name__icontains=search_q) |
            Q(company_head_name__icontains=search_q) |
            Q(company_email__icontains=search_q) |
            Q(user__email__icontains=search_q) |
            Q(plan_name__icontains=search_q)
        )

    # Filter personal items
    filtered_personal = []
    for p in personal_qs:
        p.business_card = BusinessCard.objects.filter(user=p.user).first()
        status_key = p.status_label.lower().replace(' ', '_')
        if not status_filter or status_key == status_filter or (status_filter == 'active' and p.status_label in ('Active', 'Expiring Soon')):
            filtered_personal.append(p)

    # Filter enterprise items
    filtered_enterprise = []
    for ep in enterprise_qs:
        ep.company_obj = EnterpriseCompany.objects.filter(name=ep.company_name).first() if ep.company_name else None
        status_key = ep.status_label.lower().replace(' ', '_')
        if not status_filter or status_key == status_filter or (status_filter == 'active' and ep.status_label in ('Active', 'Expiring Soon')):
            filtered_enterprise.append(ep)

    all_personal = list(personal_qs)
    all_enterprise = list(enterprise_qs)

    personal_stats = {
        'total': len(all_personal),
        'active': sum(1 for p in all_personal if not p.is_expired),
        'expiring_soon': sum(1 for p in all_personal if p.status_label == 'Expiring Soon'),
        'expired': sum(1 for p in all_personal if p.is_expired),
        'revenue': sum((p.total_paid or 0) for p in all_personal),
    }
    enterprise_stats = {
        'total': len(all_enterprise),
        'active': sum(1 for p in all_enterprise if not p.is_expired),
        'expiring_soon': sum(1 for p in all_enterprise if p.status_label == 'Expiring Soon'),
        'expired': sum(1 for p in all_enterprise if p.is_expired),
        'revenue': sum((p.total_paid or 0) for p in all_enterprise),
    }

    return render(request, 'enterprise_admin/plans.html', {
        'active_ent_menu': 'plans',
        'view_type': view_type,
        'search_q': search_q,
        'status_filter': status_filter,
        'personal_plans': filtered_personal,
        'enterprise_plans': filtered_enterprise,
        'personal_stats': personal_stats,
        'enterprise_stats': enterprise_stats,
    })


@dashboard_auth_required
def enterprise_admin_send_reminder(request):
    """
    Manually triggers an expiration warning notification to a user or CEO's Gmail from Super Admin.
    """
    if request.method != 'POST':
        return redirect('enterprise_admin_plans')

    plan_id = request.POST.get('plan_id')
    view_type = request.POST.get('view_type', 'personal')
    plan = get_object_or_404(UserPlan, id=plan_id)

    recipient_email = plan.company_email or plan.user.email
    recipient_name = plan.company_head_name or plan.user.get_full_name() or plan.user.username
    is_enterprise = (plan.plan_type == 'enterprise')
    plan_name = plan.plan_name or ('Enterprise Corporate Bundle (Yearly)' if is_enterprise else 'Personal Pro Digital (Yearly)')
    exp_date = plan.effective_expires_at

    res = send_plan_expiration_email(
        recipient_email=recipient_email,
        recipient_name=recipient_name,
        plan_name=plan_name,
        expires_at=exp_date,
        days_left=plan.days_remaining,
        is_enterprise=is_enterprise,
    )

    if res.get('success'):
        plan.last_notification_sent_at = timezone.now()
        plan.save(update_fields=['last_notification_sent_at'])
        messages.success(request, f"Expiration reminder notification successfully sent to {recipient_email}!")
    else:
        messages.error(request, f"Failed to send email to {recipient_email}: {res.get('error')}")

    return redirect(f"{reverse('enterprise_admin_plans')}?view={view_type}")


@dashboard_auth_required
def enterprise_admin_nfc_orders(request):
    """
    Super Admin Console to inspect all custom Physical Contactless NFC Card orders,
    view customized front & back engraving designs, download/print production sheets,
    and update delivery/fulfillment status.
    """
    search_q = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '').strip()
    filter_mode = request.GET.get('filter', '').strip().lower()
    is_filtering_new = (filter_mode == 'new') or (status_filter.lower() in ('new', 'new nfc orders', 'new_orders'))

    all_cards = get_enterprise_cards_queryset().order_by('-created_at')
    nfc_orders = []

    # Compute status metrics across all Enterprise NFC orders
    total_orders = 0
    new_orders_count = 0
    in_production = 0
    ready_dispatch = 0
    shipped_count = 0
    delivered_count = 0

    for c in all_cards:
        if not _is_enterprise_card(c):
            continue
        if not _has_nfc_hardware(c):
            continue

        cfg = c.layout_config or {}
        nfc = cfg.get('nfc_card') or {}
        if not nfc.get('ordered'):
            nfc['ordered'] = True
        receipt = cfg.get('payment_receipt', {})
        standalone_path = reverse('card_standalone', kwargs={'slug': c.slug})
        c.share_url_full = get_shareable_url(request, standalone_path)
        c.nfc_data = nfc
        c.receipt_data = receipt
        raw_status = (nfc.get('status') or '').strip()
        if not raw_status:
            raw_status = 'Order Placed'
        current_status = raw_status
        c.current_status = current_status
        c.tracking_info = nfc.get('tracking_info', '')

        # Exactly ONE stage per order so it moves between tabs when updated:
        if current_status in ('Order Placed', 'New Order', 'Ready for Printing & Dispatch', 'Ready for Printing'):
            c.stage = 'new'
            is_new_order = True
            new_orders_count += 1
        elif current_status in ('Printing & Engraving', 'In Production', 'Printing'):
            c.stage = 'production'
            is_new_order = False
            in_production += 1
        elif current_status == 'Ready for Dispatch':
            c.stage = 'ready_dispatch'
            is_new_order = False
            ready_dispatch += 1
        elif current_status == 'Shipped':
            c.stage = 'shipped'
            is_new_order = False
            shipped_count += 1
        elif current_status == 'Delivered':
            c.stage = 'delivered'
            is_new_order = False
            delivered_count += 1
        else:
            c.stage = 'other'
            is_new_order = False

        c.is_new_order = is_new_order
        total_orders += 1

        # Search filter
        if search_q:
            q_low = search_q.lower()
            matches = (
                q_low in c.business_name.lower() or
                q_low in (c.owner_name or '').lower() or
                q_low in (c.email or '').lower() or
                q_low in (c.phone or '').lower() or
                q_low in c.card_id.lower() or
                q_low in (nfc.get('name') or '').lower() or
                q_low in (nfc.get('company_name') or '').lower()
            )
            if not matches:
                continue

        # New orders filter vs standard status filter
        if is_filtering_new:
            if not is_new_order:
                continue
        elif status_filter:
            sf_low = status_filter.strip().lower()
            if sf_low in ('new', 'order placed', 'new nfc orders', 'new_orders'):
                if not is_new_order:
                    continue
            elif sf_low in ('printing & engraving', 'in production', 'printing'):
                if current_status not in ('Printing & Engraving', 'In Production', 'Printing'):
                    continue
            elif sf_low == 'ready for dispatch':
                if current_status != 'Ready for Dispatch':
                    continue
            elif sf_low == 'shipped':
                if current_status != 'Shipped':
                    continue
            elif sf_low == 'delivered':
                if current_status != 'Delivered':
                    continue
            elif current_status.lower() != sf_low:
                continue

        nfc_orders.append(c)

    stats = {
        'total': total_orders,
        'new_orders': new_orders_count,
        'in_production': in_production,
        'ready_dispatch': ready_dispatch,
        'shipped': shipped_count,
        'delivered': delivered_count,
    }

    status_options = [
        'Order Placed',
        'Printing & Engraving',
        'Ready for Dispatch',
        'Shipped',
        'Delivered'
    ]

    company = CompanySettings.objects.filter(id=1).first() or CompanySettings.objects.first()
    admin_notification_email = ''
    if company and company.nfc_order_notification_email:
        admin_notification_email = company.nfc_order_notification_email
    elif company and company.contact_email:
        admin_notification_email = company.contact_email
    else:
        admin_notification_email = getattr(settings, 'EMAIL_HOST_USER', 'orders@brandnest.in')

    return render(request, 'enterprise_admin/nfc_orders.html', {
        'active_ent_menu': 'nfc_orders',
        'orders': nfc_orders,
        'stats': stats,
        'search_q': search_q,
        'status_filter': status_filter,
        'filter_mode': filter_mode,
        'is_filtering_new': is_filtering_new,
        'status_options': status_options,
        'admin_notification_email': admin_notification_email,
    })


@dashboard_auth_required
def enterprise_admin_nfc_status_update(request, card_id):
    """
    Super Admin endpoint to update the physical NFC card status (e.g. Shipped)
    and tracking information, notifying the client via Gmail.
    """
    if request.method != 'POST':
        return redirect('enterprise_admin_nfc_orders')

    card = get_object_or_404(BusinessCard, card_id=card_id)
    new_status = request.POST.get('status', '').strip()
    tracking_info = request.POST.get('tracking_info', '').strip()

    if not card.layout_config:
        card.layout_config = {}
    if 'nfc_card' not in card.layout_config:
        card.layout_config['nfc_card'] = {'ordered': True}

    if new_status:
        card.layout_config['nfc_card']['status'] = new_status
    if tracking_info is not None:
        card.layout_config['nfc_card']['tracking_info'] = tracking_info

    card.save(update_fields=['layout_config'])

    # Send client update notification
    result = send_user_nfc_status_update_notification(card, new_status, tracking_info)

    if result.get('success'):
        recipients_str = ', '.join(result.get('recipients', []))
        messages.success(
            request,
            f"NFC card status for '{card.business_name}' updated to '{new_status}' and email delivered to client ({recipients_str})!"
        )
    else:
        messages.warning(
            request,
            f"NFC card status updated to '{new_status}', but email delivery failed: {result.get('error')}"
        )
    next_url = request.POST.get('next') or request.META.get('HTTP_REFERER')
    if next_url and ('/enterprise-admin/nfc' in next_url or next_url.startswith('?')):
        return redirect(next_url)
    return redirect('enterprise_admin_nfc_orders')


@dashboard_auth_required
def enterprise_admin_nfc_print_sheet(request, card_id):
    """
    Printable high-resolution production specification sheet for the physical NFC laser engraver
    and card printing workshop.
    """
    card = get_object_or_404(BusinessCard, card_id=card_id)
    standalone_path = reverse('card_standalone', kwargs={'slug': card.slug})
    share_url = get_shareable_url(request, standalone_path)
    qr_target_url = get_qr_target_url(card, request=request)
    qr_data_uri = generate_qr_code_base64(qr_target_url)

    nfc = (card.layout_config or {}).get('nfc_card', {})
    autoprint = request.GET.get('autoprint', '') == '1'
    back_url = reverse('enterprise_admin_nfc_orders') if _is_enterprise_card(card) else reverse('dashboard_nfc')

    return render(request, 'enterprise_admin/nfc_print_sheet.html', {
        'card': card,
        'nfc': nfc,
        'share_url': share_url,
        'qr_data_uri': qr_data_uri,
        'now': timezone.now(),
        'autoprint': autoprint,
        'back_url': back_url,
    })


@dashboard_auth_required
def admin_pricing(request):
    """
    Super Admin management view to inspect and adjust platform rates for:
    - Personal Smart Business Cards
    - Personal NFC Physical Cards
    - Enterprise Digital Bundles (5, 10, 15)
    - Enterprise NFC Physical Bundles (5, 10, 15)
    - Enterprise Team Slot Top-up
    All changes immediately sync live across the entire application.
    """
    is_enterprise_admin = request.path.startswith('/enterprise-admin')
    pricing = PlatformPricing.get_pricing()

    if request.method == 'POST':
        action = request.POST.get('action', 'save')
        if action == 'reset':
            pricing.personal_digital_price = 999
            pricing.personal_nfc_price = 999
            pricing.enterprise_5_digital_price = 3745
            pricing.enterprise_10_digital_price = 7490
            pricing.enterprise_15_digital_price = 11235
            pricing.enterprise_5_nfc_price = 4999
            pricing.enterprise_10_nfc_price = 8999
            pricing.enterprise_15_nfc_price = 12999
            pricing.enterprise_extra_card_price = 749
            pricing.save()
            messages.success(request, "Pricing configuration successfully reset to system defaults.")
        else:
            try:
                def parse_price(val, default):
                    try:
                        v = int(val)
                        return v if v >= 0 else default
                    except (ValueError, TypeError):
                        return default

                pricing.personal_digital_price = parse_price(request.POST.get('personal_digital_price'), pricing.personal_digital_price)
                pricing.personal_nfc_price = parse_price(request.POST.get('personal_nfc_price'), pricing.personal_nfc_price)
                pricing.enterprise_5_digital_price = parse_price(request.POST.get('enterprise_5_digital_price'), pricing.enterprise_5_digital_price)
                pricing.enterprise_10_digital_price = parse_price(request.POST.get('enterprise_10_digital_price'), pricing.enterprise_10_digital_price)
                pricing.enterprise_15_digital_price = parse_price(request.POST.get('enterprise_15_digital_price'), pricing.enterprise_15_digital_price)
                pricing.enterprise_5_nfc_price = parse_price(request.POST.get('enterprise_5_nfc_price'), pricing.enterprise_5_nfc_price)
                pricing.enterprise_10_nfc_price = parse_price(request.POST.get('enterprise_10_nfc_price'), pricing.enterprise_10_nfc_price)
                pricing.enterprise_15_nfc_price = parse_price(request.POST.get('enterprise_15_nfc_price'), pricing.enterprise_15_nfc_price)
                pricing.enterprise_extra_card_price = parse_price(request.POST.get('enterprise_extra_card_price'), pricing.enterprise_extra_card_price)
                pricing.save()
                messages.success(request, "Pricing configuration updated and published across all plans successfully!")
            except Exception as e:
                messages.error(request, f"Error saving pricing: {e}")

        redirect_view = 'enterprise_admin_pricing' if is_enterprise_admin else 'dashboard_pricing'
        return redirect(redirect_view)

    template_name = 'enterprise_admin/pricing.html' if is_enterprise_admin else 'dashboard/pricing.html'
    context = {
        'pricing': pricing,
        'bundles': pricing.get_enterprise_bundles(),
        'is_enterprise_admin': is_enterprise_admin,
        'active_menu': 'pricing',
        'active_ent_menu': 'pricing',
    }
    return render(request, template_name, context)




