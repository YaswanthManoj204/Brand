import re
import socket
import uuid
from functools import wraps
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.http import require_POST
from apps.cards.models import BusinessCard, EnterpriseCompany, UserPlan
from apps.domains.middleware import RESERVED_SUBDOMAINS
from apps.domains.models import Domain
from apps.frontend.views import dashboard_auth_required
from .models import ResellerAccount, ResellerCustomer, ResellerNotification, WebsitePublishingRequest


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
    personal_cards_count = BusinessCard.objects.filter(
        reseller=reseller,
        enterprise_company__isnull=True,
    ).count()
    enterprise_slots_count = sum(
        c.card_quota for c in EnterpriseCompany.objects.filter(reseller=reseller)
    )
    ctx.update({
        'personal_cards_count': personal_cards_count,
        'enterprise_slots_count': enterprise_slots_count,
        'customers_count': ResellerCustomer.objects.filter(reseller=reseller).count(),
        'recent_transactions': [],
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
    from apps.frontend import views as frontend_views
    request.preview_reseller = request.reseller_account
    request.is_superadmin_preview = False
    return frontend_views.landing(request)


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
    ctx = _base_reseller_context(reseller, active_nav='wallet')
    return render(request, 'resellers/wallet.html', ctx)


@reseller_required
def reseller_transactions(request):
    reseller = request.reseller_account
    ctx = _base_reseller_context(reseller, active_nav='transactions')
    return render(request, 'resellers/transactions.html', ctx)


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
    from apps.frontend import views as frontend_views
    reseller = get_object_or_404(ResellerAccount, pk=reseller_id)
    request.preview_reseller = reseller
    request.is_superadmin_preview = True
    return frontend_views.landing(request)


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
