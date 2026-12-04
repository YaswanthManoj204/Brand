import re
import uuid
from functools import wraps
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.models import User
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST
from .models import ResellerAccount, ResellerNotification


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
    ctx.update({
        'personal_cards_count': 0,
        'enterprise_slots_count': 0,
        'recent_transactions': [],
    })
    return render(request, 'resellers/overview.html', ctx)


@reseller_required
def reseller_branding(request):
    reseller = request.reseller_account
    ctx = _base_reseller_context(reseller, active_nav='branding')
    return render(request, 'resellers/branding.html', ctx)


@reseller_required
def reseller_website(request):
    reseller = request.reseller_account
    ctx = _base_reseller_context(reseller, active_nav='website')
    return render(request, 'resellers/website.html', ctx)


@reseller_required
def reseller_domains(request):
    reseller = request.reseller_account
    ctx = _base_reseller_context(reseller, active_nav='domains')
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
    ctx = _base_reseller_context(reseller, active_nav='customers')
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
