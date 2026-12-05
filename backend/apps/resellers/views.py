import json
import re
import socket
import uuid
from decimal import Decimal, InvalidOperation
from functools import wraps
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.http import require_POST
from apps.cards.models import (
    BusinessCard,
    CardAnalyticsEvent,
    CardLead,
    EnterpriseCompany,
    NFCTag,
    UserPlan,
)
from apps.domains.middleware import RESERVED_SUBDOMAINS
from apps.domains.models import Domain
from apps.frontend.views import dashboard_auth_required
from .models import (
    GlobalPricingHistory,
    GlobalResellerPricing,
    PendingPublishOperation,
    ResellerAccount,
    ResellerCustomer,
    ResellerCustomerPricing,
    ResellerNotification,
    ResellerPaymentGatewayConfig,
    ResellerWalletTransaction,
    WebsitePublishingRequest,
)
from .services import (
    compute_razorpay_signature,
    credit_reseller_wallet,
    get_platform_razorpay_credentials,
    process_pending_operations_for_reseller,
    verify_razorpay_signature,
)


HEX_COLOR_RE = re.compile(r'^#[0-9A-Fa-f]{6}$')
DOMAIN_HOST_RE = re.compile(r'^(?=.{3,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$')


def _get_reseller_for_user(user):
    if not user or not user.is_authenticated:
        return None
    return ResellerAccount.objects.select_related('user').filter(user=user).first()


def reseller_required(view_func):
    """
    Ensures the requester is an authenticated, non-suspended ResellerAccount owner.
    Customer accounts and suspended resellers are blocked cleanly.
    """
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        reseller = _get_reseller_for_user(request.user)
        if not reseller:
            messages.info(request, 'Please sign in with your Reseller account to access the Reseller Dashboard.')
            return redirect('reseller_login')
        if reseller.is_operably_suspended:
            logout(request)
            messages.error(
                request,
                'Your reseller account has been suspended by SmartB Super Admin. Please contact support.',
            )
            return redirect('reseller_login')
        request.reseller_account = reseller
        return view_func(request, *args, **kwargs)

    return _wrapped


def _build_live_url_for_request(request, reseller):
    if not reseller or not reseller.is_website_live:
        return ''
    if reseller.custom_domain and reseller.domain_status == 'active':
        return f"https://{reseller.custom_domain}/"
    if not reseller.subdomain:
        return ''
    host = request.get_host().lower()
    host_only = host.split(':')[0]
    port_part = f":{host.split(':')[1]}" if ':' in host else ''
    if re.match(r'^\d{1,3}(?:\.\d{1,3}){3}$', host_only):
        dashed_ip = host_only.replace('.', '-')
        return f"{request.scheme}://{reseller.subdomain}.{dashed_ip}.nip.io{port_part}/"
    if host_only in ('localhost', '127.0.0.1'):
        return f"{request.scheme}://{reseller.subdomain}.localhost{port_part}/"
    return reseller.primary_website_url


def _base_reseller_context(reseller, active_nav='overview'):
    unread_notifications = reseller.notifications.filter(is_read=False).count()
    recent_notifications = list(reseller.notifications.all()[:5])
    return {
        'reseller': reseller,
        'active_nav': active_nav,
        'unread_notifications_count': unread_notifications,
        'recent_notifications': recent_notifications,
    }


def _verify_custom_domain_dns(reseller):
    """
    Performs DNS resolution check for the reseller's custom domain.
    Returns (is_ok: bool, message: str).
    """
    domain = (reseller.custom_domain or '').strip().lower()
    if not domain:
        return False, 'No custom domain configured.'
    try:
        results = socket.getaddrinfo(domain, None)
        if results:
            return True, 'DNS resolution succeeded.'
        return False, 'No DNS A/CNAME records found for this domain yet.'
    except socket.gaierror:
        return False, f'Could not resolve {domain}. Ensure your CNAME/A record has propagated.'
    except Exception as exc:
        return False, f'DNS verification error: {exc}'


def become_reseller(request):
    """
    Public information page on the main SmartB site explaining the White-Label Reseller Program.
    """
    existing_reseller = _get_reseller_for_user(request.user)
    return render(request, 'resellers/become_reseller.html', {
        'existing_reseller': existing_reseller,
    })


def reseller_signup(request):
    """
    Dedicated reseller registration with separate reseller identity.
    """
    existing_reseller = _get_reseller_for_user(request.user)
    if existing_reseller and not existing_reseller.is_operably_suspended:
        return redirect('reseller_overview')

    form_data = {}
    if request.method == 'POST':
        full_name = (request.POST.get('full_name') or '').strip()
        business_name = (request.POST.get('business_name') or '').strip()
        email = (request.POST.get('email') or '').strip().lower()
        phone = (request.POST.get('phone') or '').strip()
        password = request.POST.get('password') or ''
        confirm_password = request.POST.get('confirm_password') or ''

        form_data = {
            'full_name': full_name,
            'business_name': business_name,
            'email': email,
            'phone': phone,
        }

        errors = []
        if not full_name:
            errors.append('Full name is required.')
        if not business_name:
            errors.append('Business / Organization name is required.')
        if not email:
            errors.append('Email address is required.')
        else:
            try:
                validate_email(email)
            except ValidationError:
                errors.append('Please enter a valid email address.')
        if not phone or len(re.sub(r'\D', '', phone)) < 7:
            errors.append('Please enter a valid phone number.')
        if len(password) < 8:
            errors.append('Password must be at least 8 characters long.')
        if password != confirm_password:
            errors.append('Passwords do not match.')
        if email and ResellerAccount.objects.filter(email__iexact=email).exists():
            errors.append('A reseller account with this email already exists.')

        if errors:
            for err in errors:
                messages.error(request, err)
        else:
            with transaction.atomic():
                username = f"reseller_{uuid.uuid4().hex[:12]}"
                while User.objects.filter(username=username).exists():
                    username = f"reseller_{uuid.uuid4().hex[:12]}"

                user = User.objects.create_user(
                    username=username,
                    email=email,
                    password=password,
                    first_name=full_name[:150],
                )
                reseller = ResellerAccount.objects.create(
                    user=user,
                    full_name=full_name,
                    business_name=business_name,
                    email=email,
                    phone=phone,
                    brand_name=business_name,
                    support_email=email,
                    support_phone=phone,
                    footer_text=f"Powered by {business_name}",
                )
                ResellerNotification.objects.create(
                    reseller=reseller,
                    title='Welcome to SmartB White-Label Reseller Portal',
                    message=(
                        'Your reseller account is ready. Next, customize your website branding '
                        'and submit your subdomain for Super Admin approval.'
                    ),
                    notification_type='success',
                    action_url='/reseller/branding/',
                )

            login(request, user)
            messages.success(request, f'Welcome to SmartB Reseller Portal, {full_name}!')
            return redirect('reseller_overview')

    return render(request, 'resellers/reseller_signup.html', {
        'form_data': form_data,
    })


def reseller_login(request):
    """
    Dedicated reseller login isolated from customer and Super Admin sessions.
    """
    existing_reseller = _get_reseller_for_user(request.user)
    if existing_reseller and not existing_reseller.is_operably_suspended:
        return redirect('reseller_overview')

    email_prefill = ''
    if request.method == 'POST':
        email = (request.POST.get('email') or '').strip().lower()
        password = request.POST.get('password') or ''
        email_prefill = email

        reseller = ResellerAccount.objects.select_related('user').filter(email__iexact=email).first()
        if not reseller:
            messages.error(request, 'Invalid reseller email or password.')
        elif reseller.is_operably_suspended:
            messages.error(
                request,
                'Your reseller account has been suspended. Please contact SmartB Super Admin.',
            )
        else:
            user = authenticate(request, username=reseller.user.username, password=password)
            if user is None:
                messages.error(request, 'Invalid reseller email or password.')
            else:
                login(request, user)
                return redirect('reseller_overview')

    return render(request, 'resellers/reseller_login.html', {
        'email_prefill': email_prefill,
    })


def reseller_logout(request):
    logout(request)
    messages.success(request, 'You have been signed out of the Reseller Portal.')
    return redirect('reseller_login')


@reseller_required
def reseller_overview(request):
    reseller = request.reseller_account
    ctx = _base_reseller_context(reseller, active_nav='overview')
    reseller_cards = BusinessCard.objects.filter(reseller=reseller)
    personal_cards_count = reseller_cards.filter(enterprise_company__isnull=True).count()
    enterprise_slots_count = sum(
        c.card_quota for c in EnterpriseCompany.objects.filter(reseller=reseller)
    )
    nfc_orders_count = sum(
        1 for c in reseller_cards if ((c.layout_config or {}).get('nfc_card') or {}).get('ordered')
    )
    total_views = CardAnalyticsEvent.objects.filter(card__reseller=reseller, event_type='view').count()
    total_leads = CardLead.objects.filter(card__reseller=reseller).count()
    recent_txs = list(
        ResellerWalletTransaction.objects.filter(reseller=reseller, status='success')[:5]
    )
    ctx.update({
        'personal_cards_count': personal_cards_count,
        'enterprise_slots_count': enterprise_slots_count,
        'nfc_orders_count': nfc_orders_count,
        'total_views': total_views,
        'total_leads': total_leads,
        'customers_count': ResellerCustomer.objects.filter(reseller=reseller).count(),
        'recent_transactions': recent_txs,
    })
    return render(request, 'resellers/overview.html', ctx)


@reseller_required
def reseller_branding(request):
    reseller = request.reseller_account
    if request.method == 'POST':
        brand_name = (request.POST.get('brand_name') or '').strip()
        primary_color = (request.POST.get('primary_color') or '#1EAA8A').strip()
        secondary_color = (request.POST.get('secondary_color') or '#15254E').strip()
        support_email = (request.POST.get('support_email') or '').strip().lower()
        support_phone = (request.POST.get('support_phone') or '').strip()
        footer_text = (request.POST.get('footer_text') or '').strip()

        errors = []
        if not brand_name:
            errors.append('Brand / business name is required.')
        if not HEX_COLOR_RE.match(primary_color):
            errors.append('Primary colour must be a valid hex colour (e.g. #1EAA8A).')
        if not HEX_COLOR_RE.match(secondary_color):
            errors.append('Secondary colour must be a valid hex colour (e.g. #15254E).')
        if not support_email:
            errors.append('Support email is required.')
        else:
            try:
                validate_email(support_email)
            except ValidationError:
                errors.append('Please enter a valid support email address.')

        if errors:
            for err in errors:
                messages.error(request, err)
        else:
            reseller.brand_name = brand_name
            reseller.primary_color = primary_color.upper()
            reseller.secondary_color = secondary_color.upper()
            reseller.support_email = support_email
            reseller.support_phone = support_phone
            reseller.footer_text = footer_text or f"Powered by {brand_name}"
            if request.FILES.get('logo'):
                reseller.logo = request.FILES['logo']
            if request.FILES.get('favicon'):
                reseller.favicon = request.FILES['favicon']
            reseller.save()
            if reseller.is_website_live:
                messages.success(request, 'Branding saved and updated live on your website.')
            else:
                messages.success(request, 'Branding settings saved successfully.')
            return redirect('reseller_branding')

    ctx = _base_reseller_context(reseller, active_nav='branding')
    return render(request, 'resellers/branding.html', ctx)


@reseller_required
def reseller_preview(request):
    live_url = _build_live_url_for_request(request, request.reseller_account)
    if live_url:
        return redirect(live_url)
    return redirect(f"/?reseller_preview={request.reseller_account.id}")


@reseller_required
def reseller_website(request):
    reseller = request.reseller_account
    latest_request = reseller.publishing_requests.first()
    has_active_pending = reseller.publishing_requests.filter(
        status__in=['pending_approval', 'under_review'],
    ).exists()

    if request.method == 'POST':
        if has_active_pending:
            messages.warning(
                request,
                'A publishing request is already pending Super Admin review. Duplicate requests are not allowed.',
            )
            return redirect('reseller_website')

        if reseller.is_website_live:
            messages.info(request, 'Your website is already approved and live.')
            return redirect('reseller_website')

        raw_sub = (request.POST.get('subdomain') or reseller.subdomain or reseller.business_name).strip().lower()
        clean_sub = slugify(raw_sub)

        errors = []
        if not clean_sub or len(clean_sub) < 3:
            errors.append('Subdomain must be at least 3 characters (letters, numbers, hyphens).')
        elif clean_sub in RESERVED_SUBDOMAINS:
            errors.append(f'"{clean_sub}" is a reserved subdomain. Please choose another.')
        elif ResellerAccount.objects.filter(subdomain__iexact=clean_sub).exclude(pk=reseller.pk).exists():
            errors.append(f'The subdomain "{clean_sub}" is already taken by another reseller.')
        elif BusinessCard.objects.filter(slug__iexact=clean_sub).exists():
            errors.append(f'The subdomain "{clean_sub}" is already in use. Please choose another.')

        if not (reseller.brand_name or '').strip() or not (reseller.support_email or '').strip():
            errors.append('Please complete your Brand Name and Support Email in Website Branding first.')

        if errors:
            for err in errors:
                messages.error(request, err)
        else:
            with transaction.atomic():
                reseller.subdomain = clean_sub
                reseller.publishing_status = 'pending_approval'
                reseller.rejection_reason = ''
                reseller.save(update_fields=['subdomain', 'publishing_status', 'rejection_reason', 'updated_at'])

                WebsitePublishingRequest.objects.create(
                    reseller=reseller,
                    requested_subdomain=clean_sub,
                    status='pending_approval',
                    branding_snapshot={
                        'brand_name': reseller.effective_brand_name,
                        'primary_color': reseller.primary_color,
                        'secondary_color': reseller.secondary_color,
                        'support_email': reseller.support_email,
                        'support_phone': reseller.support_phone,
                        'footer_text': reseller.footer_text,
                    },
                )
                ResellerNotification.objects.create(
                    reseller=reseller,
                    title='Website Publishing Request Submitted',
                    message=(
                        f'Your request for subdomain "{clean_sub}" has been sent to SmartB Super Admin '
                        'for review. Your site will go live only after approval.'
                    ),
                    notification_type='info',
                    action_url='/reseller/website/',
                )

            messages.success(
                request,
                f'Publishing request submitted for "{clean_sub}". Waiting for Super Admin approval.',
            )
            return redirect('reseller_website')

    ctx = _base_reseller_context(reseller, active_nav='website')
    ctx.update({
        'latest_request': latest_request,
        'has_active_pending': has_active_pending,
        'suggested_subdomain': reseller.subdomain or slugify(reseller.business_name),
        'base_domain': getattr(settings, 'CARD_BASE_DOMAIN', '').strip() or 'smartb.com',
        'live_website_url': _build_live_url_for_request(request, reseller),
    })
    return render(request, 'resellers/website.html', ctx)


@reseller_required
def reseller_domains(request):
    reseller = request.reseller_account
    if not reseller.domain_verification_token:
        reseller.ensure_domain_verification_token()
        reseller.save(update_fields=['domain_verification_token'])

    if request.method == 'POST':
        action = request.POST.get('action', 'save_domain')
        if action == 'save_domain':
            raw_domain = (request.POST.get('custom_domain') or '').strip().lower()
            raw_domain = raw_domain.replace('http://', '').replace('https://', '').split('/')[0].split(':')[0]

            if not raw_domain or not DOMAIN_HOST_RE.match(raw_domain):
                messages.error(request, 'Please enter a valid domain name (e.g. cards.codex.in).')
            elif ResellerAccount.objects.filter(custom_domain__iexact=raw_domain).exclude(pk=reseller.pk).exists():
                messages.error(request, 'This custom domain is already connected to another reseller.')
            elif Domain.objects.filter(domain_name__iexact=raw_domain).exists():
                messages.error(request, 'This domain is already in use on the platform.')
            else:
                reseller.custom_domain = raw_domain
                reseller.domain_status = 'pending_verification'
                reseller.domain_error_message = ''
                reseller.ensure_domain_verification_token()
                reseller.save(update_fields=[
                    'custom_domain',
                    'domain_status',
                    'domain_error_message',
                    'domain_verification_token',
                    'updated_at',
                ])
                messages.success(
                    request,
                    f'Custom domain "{raw_domain}" saved. Configure your DNS records and click Verify Domain.',
                )
            return redirect('reseller_domains')

        if action == 'verify_domain':
            if not reseller.custom_domain:
                messages.error(request, 'Please save a custom domain first.')
                return redirect('reseller_domains')

            ok, detail = _verify_custom_domain_dns(reseller)
            reseller.domain_last_checked_at = timezone.now()
            if ok:
                reseller.domain_error_message = ''
                if reseller.is_website_live:
                    reseller.domain_status = 'active'
                    messages.success(request, f'Domain "{reseller.custom_domain}" verified and activated!')
                else:
                    reseller.domain_status = 'verified'
                    messages.info(
                        request,
                        'DNS verified! Your custom domain will become Active once your website is approved and Live.',
                    )
            else:
                reseller.domain_status = 'connection_issue'
                reseller.domain_error_message = detail[:250]
                messages.error(request, f'Domain verification failed: {detail}')
            reseller.save(update_fields=[
                'domain_status',
                'domain_last_checked_at',
                'domain_error_message',
                'updated_at',
            ])
            return redirect('reseller_domains')

    ctx = _base_reseller_context(reseller, active_nav='domains')
    ctx.update({
        'target_cname': getattr(settings, 'CARD_BASE_DOMAIN', '').strip() or 'smartb.com',
    })
    return render(request, 'resellers/domains.html', ctx)


@reseller_required
def reseller_wallet(request):
    reseller = request.reseller_account
    gateway_config, _ = ResellerPaymentGatewayConfig.objects.get_or_create(reseller=reseller)

    if request.method == 'POST':
        action = request.POST.get('action', '')
        if action == 'save_gateway_config':
            active_gw = (request.POST.get('active_gateway') or 'razorpay').strip()
            if active_gw not in ('razorpay', 'cashfree', 'stripe', 'manual'):
                active_gw = 'razorpay'

            gateway_config.active_gateway = active_gw
            gateway_config.razorpay_enabled = request.POST.get('razorpay_enabled') == 'on'
            gateway_config.razorpay_test_mode = request.POST.get('razorpay_test_mode') == 'on'
            gateway_config.razorpay_key_id = (request.POST.get('razorpay_key_id') or '').strip()
            if request.POST.get('razorpay_key_secret'):
                gateway_config.razorpay_key_secret = request.POST.get('razorpay_key_secret').strip()

            gateway_config.cashfree_enabled = request.POST.get('cashfree_enabled') == 'on'
            gateway_config.cashfree_app_id = (request.POST.get('cashfree_app_id') or '').strip()
            if request.POST.get('cashfree_secret_key'):
                gateway_config.cashfree_secret_key = request.POST.get('cashfree_secret_key').strip()

            gateway_config.stripe_enabled = request.POST.get('stripe_enabled') == 'on'
            gateway_config.stripe_publishable_key = (request.POST.get('stripe_publishable_key') or '').strip()
            if request.POST.get('stripe_secret_key'):
                gateway_config.stripe_secret_key = request.POST.get('stripe_secret_key').strip()

            gateway_config.save()
            messages.success(request, 'Customer payment gateway settings saved successfully.')
            return redirect('reseller_wallet')

    pricing = GlobalResellerPricing.get_pricing()
    txs = ResellerWalletTransaction.objects.filter(reseller=reseller, status='success')
    total_recharge = txs.filter(tx_type='credit').aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    total_deduction = txs.filter(tx_type='debit').aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    rzp_key_id, _, rzp_test_mode = get_platform_razorpay_credentials()

    ctx = _base_reseller_context(reseller, active_nav='wallet')
    ctx.update({
        'pricing': pricing,
        'gateway_config': gateway_config,
        'total_recharge': total_recharge,
        'total_deduction': total_deduction,
        'is_low_balance': reseller.wallet_balance <= pricing.low_balance_threshold,
        'pending_operations': list(
            PendingPublishOperation.objects.select_related('customer', 'business_card', 'enterprise_company')
            .filter(reseller=reseller, status='pending')
        ),
        'recent_transactions': list(ResellerWalletTransaction.objects.filter(reseller=reseller)[:10]),
        'razorpay_key_id': rzp_key_id,
        'razorpay_test_mode': rzp_test_mode,
    })
    return render(request, 'resellers/wallet.html', ctx)


@reseller_required
@require_POST
def reseller_wallet_create_order(request):
    reseller = request.reseller_account
    try:
        payload = json.loads(request.body.decode('utf-8')) if request.content_type == 'application/json' else request.POST
    except Exception:
        payload = request.POST

    raw_amount = str(payload.get('amount') or '').strip()
    try:
        amount = Decimal(raw_amount).quantize(Decimal('0.01'))
    except (InvalidOperation, TypeError):
        return JsonResponse({'error': 'Please enter a valid recharge amount.'}, status=400)

    if amount < Decimal('100.00') or amount > Decimal('500000.00'):
        return JsonResponse({'error': 'Recharge amount must be between ₹100 and ₹5,00,000.'}, status=400)

    key_id, _, is_test_mode = get_platform_razorpay_credentials()
    order_id = f"order_test_{uuid.uuid4().hex[:14]}" if is_test_mode else f"order_{uuid.uuid4().hex[:14]}"
    idempotency_key = f"rzp_recharge_{order_id}"

    ResellerWalletTransaction.objects.create(
        reseller=reseller,
        tx_type='credit',
        category='recharge',
        amount=amount,
        balance_before=reseller.wallet_balance,
        balance_after=reseller.wallet_balance,
        status='pending',
        idempotency_key=idempotency_key,
        gateway='razorpay_test' if is_test_mode else 'razorpay',
        razorpay_order_id=order_id,
        description=f'Wallet Recharge (Order {order_id})',
    )

    response_data = {
        'order_id': order_id,
        'amount_inr': float(amount),
        'amount_paise': int(amount * 100),
        'key_id': key_id,
        'is_test_mode': is_test_mode,
        'reseller_name': reseller.full_name,
        'reseller_email': reseller.email,
        'reseller_phone': reseller.phone,
    }
    if is_test_mode:
        # Provide deterministic test payment id + HMAC signature for Test Razorpay Modal simulation
        test_payment_id = f"pay_test_{uuid.uuid4().hex[:14]}"
        response_data['test_payment_id'] = test_payment_id
        response_data['test_signature'] = compute_razorpay_signature(order_id, test_payment_id)

    return JsonResponse(response_data)


@reseller_required
@require_POST
def reseller_wallet_verify(request):
    reseller = request.reseller_account
    try:
        payload = json.loads(request.body.decode('utf-8')) if request.content_type == 'application/json' else request.POST
    except Exception:
        payload = request.POST

    order_id = (payload.get('razorpay_order_id') or '').strip()
    payment_id = (payload.get('razorpay_payment_id') or '').strip()
    signature = (payload.get('razorpay_signature') or '').strip()
    outcome = (payload.get('outcome') or 'success').strip().lower()

    pending_tx = ResellerWalletTransaction.objects.filter(
        reseller=reseller,
        razorpay_order_id=order_id,
    ).first()
    if not pending_tx:
        return JsonResponse({'error': 'Recharge order not found.'}, status=404)

    if pending_tx.status == 'success':
        return JsonResponse({
            'status': 'already_processed',
            'wallet_balance': str(reseller.wallet_balance),
            'message': 'This recharge has already been credited.',
        })

    if outcome == 'failed':
        pending_tx.status = 'failed'
        pending_tx.description = f'Failed Wallet Recharge (Order {order_id})'
        pending_tx.save(update_fields=['status', 'description'])
        return JsonResponse({'error': 'Payment failed. Wallet was not credited.'}, status=400)

    if not verify_razorpay_signature(order_id, payment_id, signature):
        pending_tx.status = 'failed'
        pending_tx.description = f'Invalid Signature (Order {order_id})'
        pending_tx.save(update_fields=['status', 'description'])
        return JsonResponse({'error': 'Payment signature verification failed.'}, status=400)

    credited, tx = credit_reseller_wallet(
        reseller_id=reseller.id,
        amount=pending_tx.amount,
        idempotency_key=pending_tx.idempotency_key,
        category='recharge',
        gateway=pending_tx.gateway,
        razorpay_order_id=order_id,
        razorpay_payment_id=payment_id,
        razorpay_signature=signature,
        description=f'Razorpay Wallet Recharge ({payment_id})',
    )
    resumed_count = process_pending_operations_for_reseller(reseller.id)
    reseller.refresh_from_db()
    if credited:
        ResellerNotification.objects.create(
            reseller=reseller,
            title='Wallet Recharged',
            message=(
                f'₹{tx.amount} has been credited to your wallet. New balance: ₹{reseller.wallet_balance}.'
                + (f' Resumed {resumed_count} pending publishing operation(s).' if resumed_count else '')
            ),
            notification_type='success',
            action_url='/reseller/wallet/',
        )

    return JsonResponse({
        'status': 'credited' if credited else 'already_processed',
        'wallet_balance': str(reseller.wallet_balance),
        'credited_amount': str(tx.amount),
        'resumed_operations': resumed_count,
    })


@reseller_required
def reseller_transactions(request):
    reseller = request.reseller_account
    tx_filter = (request.GET.get('type') or 'all').strip()
    qs = ResellerWalletTransaction.objects.filter(reseller=reseller)
    if tx_filter == 'recharge':
        qs = qs.filter(tx_type='credit')
    elif tx_filter == 'deduction':
        qs = qs.filter(tx_type='debit')

    ctx = _base_reseller_context(reseller, active_nav='transactions')
    ctx.update({
        'transactions': qs,
        'tx_filter': tx_filter,
    })
    return render(request, 'resellers/transactions.html', ctx)


@reseller_required
def reseller_pricing(request):
    reseller = request.reseller_account
    cust_pricing = ResellerCustomerPricing.get_for_reseller(reseller)
    global_pricing = GlobalResellerPricing.get_pricing()

    if request.method == 'POST':
        fields = [
            'personal_digital_price',
            'personal_nfc_price',
            'enterprise_5_digital_price',
            'enterprise_10_digital_price',
            'enterprise_15_digital_price',
            'enterprise_5_nfc_price',
            'enterprise_10_nfc_price',
            'enterprise_15_nfc_price',
            'enterprise_extra_card_price',
        ]
        try:
            for f in fields:
                val = int(request.POST.get(f, getattr(cust_pricing, f)))
                if val < 0:
                    raise ValueError('Price cannot be negative')
                setattr(cust_pricing, f, val)
            cust_pricing.save()
            messages.success(request, 'Your customer-facing page pricing has been updated.')
        except (TypeError, ValueError):
            messages.error(request, 'Please enter valid whole-number prices (INR).')
        return redirect('reseller_pricing')

    ctx = _base_reseller_context(reseller, active_nav='pricing')
    ctx.update({
        'cust_pricing': cust_pricing,
        'global_pricing': global_pricing,
    })
    return render(request, 'resellers/pricing.html', ctx)


@reseller_required
def reseller_customers(request):
    reseller = request.reseller_account
    customers = ResellerCustomer.objects.select_related('user').filter(reseller=reseller)
    cards = BusinessCard.objects.select_related('user', 'enterprise_company').filter(reseller=reseller).order_by('-created_at')
    companies = EnterpriseCompany.objects.filter(reseller=reseller).order_by('-created_at')
    ctx = _base_reseller_context(reseller, active_nav='customers')
    ctx.update({
        'customers': customers,
        'cards': cards,
        'companies': companies,
    })
    return render(request, 'resellers/customers.html', ctx)


@reseller_required
def reseller_cards(request):
    reseller = request.reseller_account
    cards = list(
        BusinessCard.objects.select_related('user', 'user__card_plan', 'enterprise_company')
        .filter(reseller=reseller)
        .order_by('-created_at')
    )
    for c in cards:
        c.plan_obj = getattr(c.user, 'card_plan', None) if c.user_id else None
        c.views_count = c.analytics_events.filter(event_type='view').count()
        c.leads_count = c.leads.count()

    ctx = _base_reseller_context(reseller, active_nav='cards')
    ctx.update({
        'cards': cards,
        'published_count': sum(1 for c in cards if c.is_published),
        'draft_count': sum(1 for c in cards if not c.is_published),
    })
    return render(request, 'resellers/cards.html', ctx)


@reseller_required
def reseller_enterprise(request):
    reseller = request.reseller_account
    companies = list(EnterpriseCompany.objects.filter(reseller=reseller).order_by('-created_at'))
    enterprise_cards = list(
        BusinessCard.objects.select_related('user', 'enterprise_company')
        .filter(reseller=reseller, enterprise_company__isnull=False)
        .order_by('-created_at')
    )
    ctx = _base_reseller_context(reseller, active_nav='enterprise')
    ctx.update({
        'companies': companies,
        'enterprise_cards': enterprise_cards,
        'total_quota': sum(c.card_quota for c in companies),
        'total_used': sum(c.cards_used for c in companies),
    })
    return render(request, 'resellers/enterprise.html', ctx)


@reseller_required
def reseller_nfc(request):
    from django.urls import reverse
    from apps.frontend.views import get_shareable_url

    reseller = request.reseller_account
    if request.method == 'POST':
        card_id = (request.POST.get('card_id') or '').strip()
        new_status = (request.POST.get('nfc_status') or '').strip()
        tracking_info = (request.POST.get('tracking_info') or '').strip()
        card = get_object_or_404(BusinessCard, card_id=card_id, reseller=reseller)
        lc = dict(card.layout_config or {})
        nfc = dict(lc.get('nfc_card') or {})
        nfc['status'] = new_status
        nfc['tracking_info'] = tracking_info
        lc['nfc_card'] = nfc
        card.layout_config = lc
        card.save(update_fields=['layout_config'])
        messages.success(request, f'Updated NFC order status for "{card.business_name}" to {new_status}.')
        return redirect('reseller_nfc')

    search_q = (request.GET.get('q') or '').strip()
    status_filter = (request.GET.get('status') or '').strip()
    is_filtering_new = request.GET.get('new_orders') == '1'

    all_cards = BusinessCard.objects.select_related('user', 'enterprise_company').filter(reseller=reseller).order_by('-created_at')
    nfc_orders = []
    total_orders = 0
    new_orders_count = 0
    in_production = 0
    ready_dispatch = 0
    shipped_count = 0
    delivered_count = 0

    for c in all_cards:
        cfg = c.layout_config or {}
        nfc = dict(cfg.get('nfc_card') or {})
        if not (nfc.get('ordered') or nfc.get('published')):
            continue

        standalone_path = reverse('card_standalone', kwargs={'slug': c.slug})
        c.share_url_full = get_shareable_url(request, standalone_path)
        c.nfc_data = nfc
        current_status = (nfc.get('status') or '').strip() or 'Order Placed'
        c.current_status = current_status
        c.tracking_info = nfc.get('tracking_info', '')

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

        if search_q:
            q_low = search_q.lower()
            matches = (
                q_low in c.business_name.lower()
                or q_low in (c.owner_name or '').lower()
                or q_low in (c.email or '').lower()
                or q_low in (c.phone or '').lower()
                or q_low in c.card_id.lower()
                or q_low in (nfc.get('name') or '').lower()
            )
            if not matches:
                continue

        if is_filtering_new and not is_new_order:
            continue
        elif status_filter:
            sf_low = status_filter.lower()
            if sf_low in ('new', 'order placed', 'new nfc orders', 'new_orders') and not is_new_order:
                continue
            elif sf_low in ('printing & engraving', 'in production', 'printing') and current_status not in ('Printing & Engraving', 'In Production', 'Printing'):
                continue
            elif sf_low == 'ready for dispatch' and current_status != 'Ready for Dispatch':
                continue
            elif sf_low == 'shipped' and current_status != 'Shipped':
                continue
            elif sf_low == 'delivered' and current_status != 'Delivered':
                continue

        nfc_orders.append(c)

    ctx = _base_reseller_context(reseller, active_nav='nfc')
    ctx.update({
        'nfc_cards': nfc_orders,
        'stats': {
            'total': total_orders,
            'new_orders': new_orders_count,
            'in_production': in_production,
            'ready_dispatch': ready_dispatch,
            'shipped': shipped_count,
            'delivered': delivered_count,
        },
        'search_q': search_q,
        'status_filter': status_filter,
        'is_filtering_new': is_filtering_new,
        'status_choices': [
            'Order Placed',
            'Printing & Engraving',
            'Ready for Dispatch',
            'Shipped',
            'Delivered',
        ],
    })
    return render(request, 'resellers/nfc.html', ctx)


@reseller_required
def reseller_nfc_print_sheet(request, card_id):
    from django.urls import reverse
    from apps.frontend.views import generate_qr_code_base64, get_qr_target_url, get_shareable_url

    reseller = request.reseller_account
    card = get_object_or_404(BusinessCard, card_id=card_id, reseller=reseller)
    standalone_path = reverse('card_standalone', kwargs={'slug': card.slug})
    share_url = get_shareable_url(request, standalone_path)
    qr_target_url = get_qr_target_url(card, request=request)
    qr_data_uri = generate_qr_code_base64(qr_target_url)

    return render(request, 'enterprise_admin/nfc_print_sheet.html', {
        'card': card,
        'nfc': (card.layout_config or {}).get('nfc_card', {}),
        'share_url': share_url,
        'qr_data_uri': qr_data_uri,
        'now': timezone.now(),
        'autoprint': request.GET.get('autoprint', '') == '1',
        'back_url': reverse('reseller_nfc'),
        'print_brand_title': reseller.effective_brand_name,
    })


@reseller_required
def reseller_plans(request):
    reseller = request.reseller_account
    personal_plans = list(
        UserPlan.objects.select_related('user')
        .filter(reseller=reseller, plan_type='personal')
        .order_by('-created_at')
    )
    enterprise_companies = list(
        EnterpriseCompany.objects.filter(reseller=reseller).order_by('-created_at')
    )
    expiring_soon_count = (
        sum(1 for p in personal_plans if p.status_label == 'Expiring Soon')
        + sum(1 for c in enterprise_companies if c.status_label == 'Expiring Soon')
    )
    expired_count = (
        sum(1 for p in personal_plans if p.status_label == 'Expired')
        + sum(1 for c in enterprise_companies if c.status_label == 'Expired')
    )
    ctx = _base_reseller_context(reseller, active_nav='plans')
    ctx.update({
        'personal_plans': personal_plans,
        'enterprise_companies': enterprise_companies,
        'expiring_soon_count': expiring_soon_count,
        'expired_count': expired_count,
    })
    return render(request, 'resellers/plans.html', ctx)


@reseller_required
def reseller_settings(request):
    reseller = request.reseller_account
    if request.method == 'POST':
        action = request.POST.get('action', 'update_profile')
        if action == 'update_profile':
            full_name = (request.POST.get('full_name') or '').strip()
            business_name = (request.POST.get('business_name') or '').strip()
            phone = (request.POST.get('phone') or '').strip()

            if not full_name or not business_name or len(re.sub(r'\D', '', phone)) < 7:
                messages.error(request, 'Please provide a valid full name, business name, and phone number.')
            else:
                reseller.full_name = full_name
                reseller.business_name = business_name
                reseller.phone = phone
                reseller.save(update_fields=['full_name', 'business_name', 'phone', 'updated_at'])
                reseller.user.first_name = full_name[:150]
                reseller.user.save(update_fields=['first_name'])
                messages.success(request, 'Account profile updated successfully.')
            return redirect('reseller_settings')

        if action == 'change_password':
            current_password = request.POST.get('current_password') or ''
            new_password = request.POST.get('new_password') or ''
            confirm_password = request.POST.get('confirm_password') or ''

            if not reseller.user.check_password(current_password):
                messages.error(request, 'Current password is incorrect.')
            elif len(new_password) < 8:
                messages.error(request, 'New password must be at least 8 characters long.')
            elif new_password != confirm_password:
                messages.error(request, 'New passwords do not match.')
            else:
                reseller.user.set_password(new_password)
                reseller.user.save(update_fields=['password'])
                update_session_auth_hash(request, reseller.user)
                messages.success(request, 'Password updated successfully.')
            return redirect('reseller_settings')

    ctx = _base_reseller_context(reseller, active_nav='settings')
    return render(request, 'resellers/settings.html', ctx)


@reseller_required
@require_POST
def reseller_notifications_mark_read(request):
    request.reseller_account.notifications.filter(is_read=False).update(is_read=True)
    messages.success(request, 'All notifications marked as read.')
    return redirect('reseller_overview')


@dashboard_auth_required
def superadmin_publishing_requests(request):
    status_filter = (request.GET.get('status') or 'all').strip()
    qs = WebsitePublishingRequest.objects.select_related('reseller', 'reviewed_by').all()
    if status_filter != 'all':
        qs = qs.filter(status=status_filter)

    return render(request, 'resellers/superadmin_publishing_requests.html', {
        'active_ent_menu': 'reseller_publishing',
        'requests_list': qs,
        'status_filter': status_filter,
        'pending_count': WebsitePublishingRequest.objects.filter(status__in=['pending_approval', 'under_review']).count(),
        'live_count': ResellerAccount.objects.filter(publishing_status='live', is_suspended=False).count(),
        'rejected_count': WebsitePublishingRequest.objects.filter(status='rejected').count(),
    })


@dashboard_auth_required
def superadmin_reseller_preview(request, reseller_id):
    reseller = get_object_or_404(ResellerAccount, pk=reseller_id)
    live_url = _build_live_url_for_request(request, reseller)
    if live_url:
        return redirect(live_url)
    return redirect(f"/?reseller_preview={reseller.id}&from_admin=1")


@dashboard_auth_required
@require_POST
def superadmin_publishing_request_action(request, req_id):
    pub_req = get_object_or_404(WebsitePublishingRequest.objects.select_related('reseller'), pk=req_id)
    reseller = pub_req.reseller
    action = (request.POST.get('action') or '').strip()

    if action == 'under_review':
        pub_req.status = 'under_review'
        pub_req.save(update_fields=['status', 'updated_at'])
        reseller.publishing_status = 'under_review'
        reseller.save(update_fields=['publishing_status', 'updated_at'])
        messages.info(request, f'Marked {reseller.business_name} request as Under Review.')

    elif action == 'approve':
        with transaction.atomic():
            pub_req.status = 'live'
            pub_req.rejection_reason = ''
            pub_req.reviewed_by = request.user
            pub_req.reviewed_at = timezone.now()
            pub_req.save()

            reseller.subdomain = pub_req.requested_subdomain
            reseller.publishing_status = 'live'
            reseller.is_suspended = False
            reseller.rejection_reason = ''
            reseller.published_at = timezone.now()
            if reseller.domain_status == 'verified' and reseller.custom_domain:
                reseller.domain_status = 'active'
            reseller.save()

            ResellerNotification.objects.create(
                reseller=reseller,
                title='Website Approved & Live!',
                message=f'Your white-label website ({pub_req.requested_subdomain}) has been approved by SmartB Super Admin and is now Live.',
                notification_type='success',
                action_url='/reseller/website/',
            )
        messages.success(request, f'Approved & activated {reseller.business_name} ({pub_req.requested_subdomain}).')

    elif action == 'reject':
        reason = (request.POST.get('rejection_reason') or '').strip()
        if not reason:
            messages.error(request, 'Please provide a rejection reason before rejecting.')
            return redirect('superadmin_publishing_requests')

        with transaction.atomic():
            pub_req.status = 'rejected'
            pub_req.rejection_reason = reason
            pub_req.reviewed_by = request.user
            pub_req.reviewed_at = timezone.now()
            pub_req.save()

            reseller.publishing_status = 'rejected'
            reseller.rejection_reason = reason
            reseller.save(update_fields=['publishing_status', 'rejection_reason', 'updated_at'])

            ResellerNotification.objects.create(
                reseller=reseller,
                title='Website Publishing Request Rejected',
                message=f'Reason: {reason}. You can update your settings and resubmit.',
                notification_type='danger',
                action_url='/reseller/website/',
            )
        messages.warning(request, f'Rejected {reseller.business_name} publishing request.')

    elif action == 'suspend':
        reseller.is_suspended = True
        reseller.publishing_status = 'suspended'
        reseller.save(update_fields=['is_suspended', 'publishing_status', 'updated_at'])
        ResellerNotification.objects.create(
            reseller=reseller,
            title='Reseller Website Suspended',
            message='Your published website has been suspended by SmartB Super Admin.',
            notification_type='danger',
            action_url='/reseller/website/',
        )
        messages.warning(request, f'Suspended {reseller.business_name} website.')

    elif action == 'reactivate':
        reseller.is_suspended = False
        reseller.publishing_status = 'live' if reseller.published_at else 'draft'
        reseller.save(update_fields=['is_suspended', 'publishing_status', 'updated_at'])
        ResellerNotification.objects.create(
            reseller=reseller,
            title='Reseller Website Reactivated',
            message='Your website has been reactivated by SmartB Super Admin.',
            notification_type='success',
            action_url='/reseller/website/',
        )
        messages.success(request, f'Reactivated {reseller.business_name}.')

    return redirect('superadmin_publishing_requests')


@dashboard_auth_required
def superadmin_reseller_pricing(request):
    pricing = GlobalResellerPricing.get_pricing()
    if request.method == 'POST':
        try:
            personal_fee = Decimal((request.POST.get('personal_card_deduction') or '').strip()).quantize(Decimal('0.01'))
            enterprise_fee = Decimal((request.POST.get('enterprise_slot_deduction') or '').strip()).quantize(Decimal('0.01'))
            low_threshold = Decimal((request.POST.get('low_balance_threshold') or '500').strip()).quantize(Decimal('0.01'))
        except (InvalidOperation, TypeError):
            messages.error(request, 'Please enter valid numeric amounts.')
            return redirect('superadmin_reseller_pricing')

        if personal_fee < Decimal('0.00') or enterprise_fee < Decimal('0.00') or low_threshold < Decimal('0.00'):
            messages.error(request, 'Amounts cannot be negative.')
            return redirect('superadmin_reseller_pricing')

        note = (request.POST.get('note') or '').strip()
        pricing.personal_card_deduction = personal_fee
        pricing.enterprise_slot_deduction = enterprise_fee
        pricing.low_balance_threshold = low_threshold
        pricing.updated_by = request.user
        pricing.save()

        GlobalPricingHistory.objects.create(
            personal_card_deduction=personal_fee,
            enterprise_slot_deduction=enterprise_fee,
            changed_by=request.user,
            note=note[:255] or 'Updated global platform deduction rates',
        )
        messages.success(request, 'Global reseller deduction pricing updated for all active resellers.')
        return redirect('superadmin_reseller_pricing')

    history = GlobalPricingHistory.objects.select_related('changed_by').all()[:20]
    return render(request, 'resellers/superadmin_pricing.html', {
        'active_ent_menu': 'reseller_pricing',
        'pricing': pricing,
        'history': history,
    })


@dashboard_auth_required
def superadmin_resellers_list(request):
    resellers = ResellerAccount.objects.select_related('user').all()
    if request.method == 'POST':
        reseller_id = request.POST.get('reseller_id')
        action = request.POST.get('action')
        target = get_object_or_404(ResellerAccount, pk=reseller_id)
        if action == 'approve':
            with transaction.atomic():
                pending_req = target.publishing_requests.filter(
                    status__in=['pending_approval', 'under_review']
                ).first()
                if pending_req:
                    pending_req.status = 'live'
                    pending_req.rejection_reason = ''
                    pending_req.reviewed_by = request.user
                    pending_req.reviewed_at = timezone.now()
                    pending_req.save()
                    target.subdomain = pending_req.requested_subdomain

                target.publishing_status = 'live'
                target.is_suspended = False
                target.rejection_reason = ''
                target.published_at = timezone.now()
                if target.domain_status == 'verified' and target.custom_domain:
                    target.domain_status = 'active'
                target.save()

                ResellerNotification.objects.create(
                    reseller=target,
                    title='Website Approved & Live!',
                    message=f'Your white-label website ({target.subdomain}) has been approved by SmartB Super Admin and is now Live.',
                    notification_type='success',
                    action_url='/reseller/website/',
                )
            messages.success(request, f'Approved & activated reseller website for {target.business_name}.')
        elif action == 'suspend':
            target.is_suspended = True
            target.publishing_status = 'suspended'
            target.save(update_fields=['is_suspended', 'publishing_status', 'updated_at'])
            ResellerNotification.objects.create(
                reseller=target,
                title='Account Suspended',
                message='Your reseller account has been suspended by SmartB Super Admin.',
                notification_type='danger',
            )
            messages.warning(request, f'Suspended reseller {target.business_name}.')
        elif action == 'reactivate':
            target.is_suspended = False
            target.publishing_status = 'live' if target.published_at else 'draft'
            target.save(update_fields=['is_suspended', 'publishing_status', 'updated_at'])
            ResellerNotification.objects.create(
                reseller=target,
                title='Account Reactivated',
                message='Your reseller account has been reactivated by SmartB Super Admin.',
                notification_type='success',
            )
            messages.success(request, f'Reactivated reseller {target.business_name}.')
        return redirect('superadmin_resellers_list')

    return render(request, 'resellers/superadmin_resellers.html', {
        'active_ent_menu': 'reseller_list',
        'resellers': resellers,
    })


@dashboard_auth_required
def superadmin_reseller_wallets(request):
    resellers = ResellerAccount.objects.all().order_by('-wallet_balance')
    transactions = ResellerWalletTransaction.objects.select_related('reseller').all()[:50]
    return render(request, 'resellers/superadmin_wallets.html', {
        'active_ent_menu': 'reseller_wallets',
        'resellers': resellers,
        'transactions': transactions,
    })


@dashboard_auth_required
def superadmin_reseller_domains(request):
    resellers = ResellerAccount.objects.all().order_by('-updated_at')
    return render(request, 'resellers/superadmin_domains.html', {
        'active_ent_menu': 'reseller_domains',
        'resellers': resellers,
    })


@dashboard_auth_required
def superadmin_reseller_analytics(request):
    total_resellers = ResellerAccount.objects.count()
    suspended_resellers = ResellerAccount.objects.filter(is_suspended=True).count()
    active_resellers = ResellerAccount.objects.filter(is_suspended=False).count()
    published_websites = ResellerAccount.objects.filter(publishing_status='live', is_suspended=False).count()
    pending_requests = WebsitePublishingRequest.objects.filter(status__in=['pending_approval', 'under_review']).count()
    active_custom_domains = ResellerAccount.objects.filter(domain_status='active').count()

    success_txs = ResellerWalletTransaction.objects.filter(status='success')
    total_recharges = success_txs.filter(tx_type='credit', category='recharge').aggregate(t=Sum('amount'))['t'] or Decimal('0.00')
    total_deductions = success_txs.filter(tx_type='debit').aggregate(t=Sum('amount'))['t'] or Decimal('0.00')
    total_remaining_wallet = ResellerAccount.objects.aggregate(t=Sum('wallet_balance'))['t'] or Decimal('0.00')
    personal_purchases = success_txs.filter(category='personal_card_deduction').count()
    enterprise_slot_purchases = success_txs.filter(category='enterprise_slot_deduction').count()

    # Per-reseller detailed analytics breakdown
    reseller_filter_q = (request.GET.get('q') or '').strip().lower()
    reseller_rows = []
    for r in ResellerAccount.objects.select_related('user').all().order_by('-created_at'):
        if reseller_filter_q and (
            reseller_filter_q not in (r.business_name or '').lower()
            and reseller_filter_q not in (r.full_name or '').lower()
            and reseller_filter_q not in (r.email or '').lower()
            and reseller_filter_q not in (r.subdomain or '').lower()
        ):
            continue
        r_cards = list(BusinessCard.objects.filter(reseller=r))
        r_personal_total = sum(1 for c in r_cards if not c.enterprise_company_id)
        r_personal_live = sum(1 for c in r_cards if not c.enterprise_company_id and c.is_published)
        r_companies = list(EnterpriseCompany.objects.filter(reseller=r))
        r_ent_quota = sum(c.card_quota for c in r_companies)
        r_ent_used = sum(c.cards_used for c in r_companies)
        r_nfc_orders = sum(
            1 for c in r_cards
            if ((c.layout_config or {}).get('nfc_card') or {}).get('ordered')
            or ((c.layout_config or {}).get('nfc_card') or {}).get('published')
        )
        r_txs = ResellerWalletTransaction.objects.filter(reseller=r, status='success')
        r_recharged = r_txs.filter(tx_type='credit', category='recharge').aggregate(t=Sum('amount'))['t'] or Decimal('0.00')
        r_deducted = r_txs.filter(tx_type='debit').aggregate(t=Sum('amount'))['t'] or Decimal('0.00')
        r_views = CardAnalyticsEvent.objects.filter(card__reseller=r, event_type='view').count()
        r_leads = CardLead.objects.filter(card__reseller=r).count()
        r_pending_ops = PendingPublishOperation.objects.filter(reseller=r, status='pending').count()
        r_cust_count = ResellerCustomer.objects.filter(reseller=r).count()

        reseller_rows.append({
            'reseller': r,
            'customers_count': r_cust_count,
            'personal_total': r_personal_total,
            'personal_live': r_personal_live,
            'companies_count': len(r_companies),
            'ent_used': r_ent_used,
            'ent_quota': r_ent_quota,
            'nfc_orders': r_nfc_orders,
            'views_count': r_views,
            'leads_count': r_leads,
            'recharged': r_recharged,
            'deducted': r_deducted,
            'pending_ops': r_pending_ops,
        })

    return render(request, 'resellers/superadmin_analytics.html', {
        'active_ent_menu': 'reseller_analytics',
        'total_resellers': total_resellers,
        'active_resellers': active_resellers,
        'suspended_resellers': suspended_resellers,
        'published_websites': published_websites,
        'pending_requests': pending_requests,
        'active_custom_domains': active_custom_domains,
        'total_recharges': total_recharges,
        'total_deductions': total_deductions,
        'total_remaining_wallet': total_remaining_wallet,
        'personal_purchases': personal_purchases,
        'enterprise_slot_purchases': enterprise_slot_purchases,
        'reseller_rows': reseller_rows,
        'reseller_filter_q': request.GET.get('q', ''),
    })


@dashboard_auth_required
def superadmin_reseller_nfc(request):
    from django.urls import reverse
    from apps.frontend.views import get_shareable_url

    if request.method == 'POST':
        card_id = (request.POST.get('card_id') or '').strip()
        new_status = (request.POST.get('nfc_status') or '').strip()
        tracking_info = (request.POST.get('tracking_info') or '').strip()
        card = get_object_or_404(BusinessCard, card_id=card_id, reseller__isnull=False)
        lc = dict(card.layout_config or {})
        nfc = dict(lc.get('nfc_card') or {})
        nfc['status'] = new_status
        nfc['tracking_info'] = tracking_info
        lc['nfc_card'] = nfc
        card.layout_config = lc
        card.save(update_fields=['layout_config'])
        messages.success(request, f'Updated NFC order status for "{card.business_name}" to {new_status}.')
        return redirect('superadmin_reseller_nfc')

    search_q = (request.GET.get('q') or '').strip()
    status_filter = (request.GET.get('status') or '').strip()
    reseller_id_filter = (request.GET.get('reseller_id') or '').strip()
    is_filtering_new = request.GET.get('new_orders') == '1'

    all_cards = BusinessCard.objects.select_related('user', 'reseller', 'enterprise_company').filter(
        reseller__isnull=False
    ).order_by('-created_at')
    if reseller_id_filter.isdigit():
        all_cards = all_cards.filter(reseller_id=int(reseller_id_filter))

    nfc_orders = []
    total_orders = 0
    new_orders_count = 0
    in_production = 0
    ready_dispatch = 0
    shipped_count = 0
    delivered_count = 0

    for c in all_cards:
        cfg = c.layout_config or {}
        nfc = dict(cfg.get('nfc_card') or {})
        if not (nfc.get('ordered') or nfc.get('published')):
            continue

        standalone_path = reverse('card_standalone', kwargs={'slug': c.slug})
        c.share_url_full = get_shareable_url(request, standalone_path)
        c.nfc_data = nfc
        current_status = (nfc.get('status') or '').strip() or 'Order Placed'
        c.current_status = current_status
        c.tracking_info = nfc.get('tracking_info', '')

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

        if search_q:
            q_low = search_q.lower()
            matches = (
                q_low in c.business_name.lower()
                or q_low in (c.owner_name or '').lower()
                or q_low in (c.email or '').lower()
                or q_low in c.card_id.lower()
                or q_low in (c.reseller.business_name or '').lower()
            )
            if not matches:
                continue

        if is_filtering_new and not is_new_order:
            continue
        elif status_filter:
            sf_low = status_filter.lower()
            if sf_low in ('new', 'order placed', 'new nfc orders', 'new_orders') and not is_new_order:
                continue
            elif sf_low in ('printing & engraving', 'in production', 'printing') and current_status not in ('Printing & Engraving', 'In Production', 'Printing'):
                continue
            elif sf_low == 'ready for dispatch' and current_status != 'Ready for Dispatch':
                continue
            elif sf_low == 'shipped' and current_status != 'Shipped':
                continue
            elif sf_low == 'delivered' and current_status != 'Delivered':
                continue

        nfc_orders.append(c)

    return render(request, 'resellers/superadmin_nfc.html', {
        'active_ent_menu': 'reseller_nfc',
        'nfc_cards': nfc_orders,
        'resellers_list': ResellerAccount.objects.all().order_by('business_name'),
        'stats': {
            'total': total_orders,
            'new_orders': new_orders_count,
            'in_production': in_production,
            'ready_dispatch': ready_dispatch,
            'shipped': shipped_count,
            'delivered': delivered_count,
        },
        'search_q': search_q,
        'status_filter': status_filter,
        'reseller_id_filter': reseller_id_filter,
        'is_filtering_new': is_filtering_new,
        'status_choices': [
            'Order Placed',
            'Printing & Engraving',
            'Ready for Dispatch',
            'Shipped',
            'Delivered',
        ],
    })


@dashboard_auth_required
def superadmin_reseller_nfc_print_sheet(request, card_id):
    from django.urls import reverse
    from apps.frontend.views import generate_qr_code_base64, get_qr_target_url, get_shareable_url

    card = get_object_or_404(BusinessCard.objects.select_related('reseller'), card_id=card_id, reseller__isnull=False)
    standalone_path = reverse('card_standalone', kwargs={'slug': card.slug})
    share_url = get_shareable_url(request, standalone_path)
    qr_target_url = get_qr_target_url(card, request=request)
    qr_data_uri = generate_qr_code_base64(qr_target_url)

    return render(request, 'enterprise_admin/nfc_print_sheet.html', {
        'card': card,
        'nfc': (card.layout_config or {}).get('nfc_card', {}),
        'share_url': share_url,
        'qr_data_uri': qr_data_uri,
        'now': timezone.now(),
        'autoprint': request.GET.get('autoprint', '') == '1',
        'back_url': reverse('superadmin_reseller_nfc'),
        'print_brand_title': card.reseller.effective_brand_name if card.reseller else 'Smartb',
    })
