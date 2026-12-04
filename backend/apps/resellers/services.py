import hashlib
import hmac
import os
from decimal import Decimal
from django.db import transaction
from django.utils import timezone
from .models import (
    GlobalResellerPricing,
    PendingPublishOperation,
    ResellerAccount,
    ResellerNotification,
    ResellerWalletTransaction,
)


TEST_RAZORPAY_KEY_ID = 'rzp_test_smartb_demo'
TEST_RAZORPAY_SECRET = 'smartb_test_razorpay_secret_key'


def get_platform_razorpay_credentials():
    """
    Returns (key_id, key_secret, is_test_mode) for SmartB wallet recharges.
    Defaults to Razorpay Test Mode credentials when live keys are not configured.
    """
    key_id = (os.environ.get('RAZORPAY_KEY_ID') or '').strip()
    key_secret = (os.environ.get('RAZORPAY_KEY_SECRET') or '').strip()
    if key_id and key_secret:
        return key_id, key_secret, key_id.startswith('rzp_test_')
    return TEST_RAZORPAY_KEY_ID, TEST_RAZORPAY_SECRET, True


def compute_razorpay_signature(order_id, payment_id, secret=None):
    if not secret:
        _, secret, _ = get_platform_razorpay_credentials()
    payload = f"{order_id}|{payment_id}".encode('utf-8')
    return hmac.new(secret.encode('utf-8'), payload, hashlib.sha256).hexdigest()


def verify_razorpay_signature(order_id, payment_id, signature, secret=None):
    if not order_id or not payment_id or not signature:
        return False
    expected = compute_razorpay_signature(order_id, payment_id, secret=secret)
    return hmac.compare_digest(expected, signature.strip())


def credit_reseller_wallet(
    reseller_id,
    amount,
    idempotency_key,
    category='recharge',
    gateway='razorpay_test',
    razorpay_order_id='',
    razorpay_payment_id='',
    razorpay_signature='',
    description='Wallet Recharge',
):
    """
    Atomically credits a reseller's wallet with idempotency protection.
    Returns (credited: bool, tx: ResellerWalletTransaction).
    """
    amount = Decimal(str(amount)).quantize(Decimal('0.01'))
    if amount <= Decimal('0.00'):
        raise ValueError('Credit amount must be positive.')

    with transaction.atomic():
        existing = ResellerWalletTransaction.objects.select_for_update().filter(
            idempotency_key=idempotency_key,
        ).first()
        if existing and existing.status == 'success':
            return False, existing

        reseller = ResellerAccount.objects.select_for_update().get(pk=reseller_id)
        bal_before = reseller.wallet_balance
        bal_after = (bal_before + amount).quantize(Decimal('0.01'))
        reseller.wallet_balance = bal_after
        reseller.save(update_fields=['wallet_balance', 'updated_at'])

        if existing:
            existing.tx_type = 'credit'
            existing.category = category
            existing.amount = amount
            existing.balance_before = bal_before
            existing.balance_after = bal_after
            existing.status = 'success'
            existing.gateway = gateway
            existing.razorpay_order_id = razorpay_order_id
            existing.razorpay_payment_id = razorpay_payment_id
            existing.razorpay_signature = razorpay_signature
            existing.description = description[:255]
            existing.save()
            tx = existing
        else:
            tx = ResellerWalletTransaction.objects.create(
                reseller=reseller,
                tx_type='credit',
                category=category,
                amount=amount,
                balance_before=bal_before,
                balance_after=bal_after,
                status='success',
                idempotency_key=idempotency_key,
                gateway=gateway,
                razorpay_order_id=razorpay_order_id,
                razorpay_payment_id=razorpay_payment_id,
                razorpay_signature=razorpay_signature,
                description=description[:255],
            )
        return True, tx


def deduct_reseller_wallet(
    reseller_id,
    amount,
    category,
    idempotency_key,
    reference_type='',
    reference_id='',
    description='',
):
    """
    Atomically deducts a qualifying platform fee from a reseller's wallet.
    Guarantees non-negative wallet balance and idempotency.
    Returns (success: bool, tx: ResellerWalletTransaction | None, shortfall: Decimal).
    """
    amount = Decimal(str(amount)).quantize(Decimal('0.01'))
    if amount <= Decimal('0.00'):
        return True, None, Decimal('0.00')

    with transaction.atomic():
        existing = ResellerWalletTransaction.objects.select_for_update().filter(
            idempotency_key=idempotency_key,
            status='success',
        ).first()
        if existing:
            return True, existing, Decimal('0.00')

        reseller = ResellerAccount.objects.select_for_update().get(pk=reseller_id)
        if reseller.wallet_balance < amount:
            shortfall = (amount - reseller.wallet_balance).quantize(Decimal('0.01'))
            return False, None, shortfall

        bal_before = reseller.wallet_balance
        bal_after = (bal_before - amount).quantize(Decimal('0.01'))
        reseller.wallet_balance = bal_after
        reseller.save(update_fields=['wallet_balance', 'updated_at'])

        tx = ResellerWalletTransaction.objects.create(
            reseller=reseller,
            tx_type='debit',
            category=category,
            amount=amount,
            balance_before=bal_before,
            balance_after=bal_after,
            status='success',
            idempotency_key=idempotency_key,
            gateway='platform_wallet',
            reference_type=reference_type[:50],
            reference_id=str(reference_id)[:100],
            description=description[:255],
        )

        pricing = GlobalResellerPricing.get_pricing()
        if bal_after <= pricing.low_balance_threshold:
            ResellerNotification.objects.create(
                reseller=reseller,
                title='Low Wallet Balance Alert',
                message=(
                    f'Your wallet balance is ₹{bal_after}. Recharge soon to avoid '
                    'blocking customer card publishing.'
                ),
                notification_type='warning',
                action_url='/reseller/wallet/',
            )

        return True, tx, Decimal('0.00')


def record_insufficient_balance_operation(
    reseller,
    customer,
    operation_type,
    required_amount,
    shortfall,
    idempotency_key,
    business_card=None,
    enterprise_company=None,
    slots_count=1,
    customer_payment_reference='',
    payload_snapshot=None,
    purchase_label='Card Publishing',
):
    """
    Safely preserves a paid customer publishing/slot operation when the reseller's wallet
    has insufficient balance, and notifies the reseller with exact shortfall details.
    """
    op, created = PendingPublishOperation.objects.get_or_create(
        idempotency_key=idempotency_key,
        defaults={
            'reseller': reseller,
            'customer': customer,
            'operation_type': operation_type,
            'business_card': business_card,
            'enterprise_company': enterprise_company,
            'slots_count': slots_count,
            'required_amount': required_amount,
            'wallet_balance_at_attempt': reseller.wallet_balance,
            'shortfall_amount': shortfall,
            'customer_payment_reference': customer_payment_reference[:150],
            'payload_snapshot': payload_snapshot or {},
            'status': 'pending',
        },
    )
    if created:
        ResellerNotification.objects.create(
            reseller=reseller,
            title='Pending Customer Purchase — Wallet Recharge Required',
            message=(
                f'Pending: {purchase_label}. Required: ₹{required_amount}, '
                f'Current Balance: ₹{reseller.wallet_balance}, Shortfall: ₹{shortfall}. '
                'Recharge your wallet to complete publishing.'
            ),
            notification_type='danger',
            action_url='/reseller/wallet/',
        )
    return op


def process_pending_operations_for_reseller(reseller_id):
    """
    Attempts to resume pending publishing/slot operations for a reseller after wallet recharge.
    Uses idempotency keys so qualifying purchases are never deducted twice and customers
    are never charged again. Returns count of completed operations.
    """
    from apps.cards.models import UserPlan

    completed_count = 0
    pending_ops = list(
        PendingPublishOperation.objects.select_related('business_card', 'enterprise_company', 'customer')
        .filter(reseller_id=reseller_id, status='pending')
        .order_by('created_at')
    )
    for op in pending_ops:
        category = (
            'personal_card_deduction'
            if op.operation_type == 'personal_card_publish'
            else 'enterprise_slot_deduction'
        )
        ok, _, _ = deduct_reseller_wallet(
            reseller_id=reseller_id,
            amount=op.required_amount,
            category=category,
            idempotency_key=op.idempotency_key,
            reference_type=op.operation_type,
            reference_id=str(op.id),
            description=f"Resumed pending operation #{op.id} ({op.get_operation_type_display()})",
        )
        if not ok:
            continue

        with transaction.atomic():
            if op.operation_type == 'personal_card_publish' and op.business_card:
                op.business_card.is_published = True
                op.business_card.save(update_fields=['is_published'])
            elif op.operation_type in ('enterprise_bundle_activation', 'enterprise_topup_activation'):
                plan, _ = UserPlan.objects.get_or_create(user=op.customer)
                snap = op.payload_snapshot or {}
                plan.plan_type = 'enterprise'
                plan.is_ceo = True
                plan.card_limit = (plan.card_limit or 0) + op.slots_count
                if snap.get('nfc_cards'):
                    plan.nfc_card_limit = (plan.nfc_card_limit or 0) + int(snap['nfc_cards'])
                if snap.get('total_paid'):
                    plan.total_paid = (plan.total_paid or 0) + int(snap['total_paid'])
                plan.save()
                if op.enterprise_company:
                    op.enterprise_company.card_quota = plan.card_limit
                    op.enterprise_company.save(update_fields=['card_quota'])

            op.status = 'completed'
            op.completed_at = timezone.now()
            op.save(update_fields=['status', 'completed_at'])
            completed_count += 1

    return completed_count
