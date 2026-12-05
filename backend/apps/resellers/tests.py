from decimal import Decimal
import json
from unittest.mock import patch
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from apps.cards.models import BusinessCard
from .models import (
    GlobalPricingHistory,
    GlobalResellerPricing,
    PendingPublishOperation,
    ResellerAccount,
    ResellerCustomer,
    ResellerPaymentGatewayConfig,
    ResellerWalletTransaction,
    WebsitePublishingRequest,
)
from .services import compute_razorpay_signature, deduct_reseller_wallet


class Phase2ResellerAccountTests(TestCase):
    def setUp(self):
        self.signup_url = reverse('reseller_signup')
        self.login_url = reverse('reseller_login')
        self.overview_url = reverse('reseller_overview')

    def _create_reseller(self, email='partner@codex.in', password='Password123!', suspended=False):
        res = self.client.post(self.signup_url, {
            'full_name': 'Aarav Mehta',
            'business_name': 'Codex Digital',
            'email': email,
            'phone': '+91 9876543210',
            'password': password,
            'confirm_password': password,
        })
        self.assertRedirects(res, self.overview_url)
        reseller = ResellerAccount.objects.get(email=email)
        if suspended:
            reseller.is_suspended = True
            reseller.publishing_status = 'suspended'
            reseller.save()
        return reseller

    def test_become_reseller_and_landing_links(self):
        landing_res = self.client.get(reverse('landing'))
        self.assertEqual(landing_res.status_code, 200)
        self.assertContains(landing_res, reverse('become_reseller'))

        info_res = self.client.get(reverse('become_reseller'))
        self.assertEqual(info_res.status_code, 200)
        self.assertContains(info_res, 'Become a Reseller')
        self.assertContains(info_res, reverse('reseller_signup'))
        self.assertContains(info_res, reverse('reseller_login'))

    def test_reseller_signup_validation_and_duplicate_block(self):
        bad_res = self.client.post(self.signup_url, {
            'full_name': 'Test',
            'business_name': 'Test Biz',
            'email': 'invalid-email',
            'phone': '123',
            'password': 'short',
            'confirm_password': 'mismatch',
        })
        self.assertEqual(bad_res.status_code, 200)
        self.assertEqual(ResellerAccount.objects.count(), 0)

        self._create_reseller()
        self.assertEqual(ResellerAccount.objects.count(), 1)
        self.client.get(reverse('reseller_logout'))

        dup_res = self.client.post(self.signup_url, {
            'full_name': 'Other',
            'business_name': 'Other Biz',
            'email': 'partner@codex.in',
            'phone': '+91 9988776655',
            'password': 'Password123!',
            'confirm_password': 'Password123!',
        })
        self.assertEqual(dup_res.status_code, 200)
        self.assertEqual(ResellerAccount.objects.count(), 1)

    def test_customer_user_cannot_access_reseller_dashboard(self):
        User.objects.create_user(username='customer1', email='cust@example.com', password='Password123!')
        self.client.login(username='customer1', password='Password123!')
        res = self.client.get(self.overview_url)
        self.assertRedirects(res, self.login_url)

    def test_suspended_reseller_blocked_from_login_and_dashboard(self):
        reseller = self._create_reseller()
        reseller.is_suspended = True
        reseller.publishing_status = 'suspended'
        reseller.save()

        dash_res = self.client.get(self.overview_url)
        self.assertRedirects(dash_res, self.login_url)

        login_res = self.client.post(self.login_url, {
            'email': 'partner@codex.in',
            'password': 'Password123!',
        })
        self.assertEqual(login_res.status_code, 200)
        self.assertContains(login_res, 'suspended')

    def test_all_eight_dashboard_nav_routes_and_settings_update(self):
        reseller = self._create_reseller()
        nav_names = [
            'reseller_overview',
            'reseller_branding',
            'reseller_website',
            'reseller_domains',
            'reseller_wallet',
            'reseller_transactions',
            'reseller_pricing',
            'reseller_cards',
            'reseller_enterprise',
            'reseller_nfc',
            'reseller_plans',
            'reseller_customers',
            'reseller_settings',
        ]
        for name in nav_names:
            r = self.client.get(reverse(name))
            self.assertEqual(r.status_code, 200, f"{name} did not return 200")

        # Update profile
        upd = self.client.post(reverse('reseller_settings'), {
            'action': 'update_profile',
            'full_name': 'Aarav M.',
            'business_name': 'Codex Global',
            'phone': '+91 9123456789',
        })
        self.assertRedirects(upd, reverse('reseller_settings'))
        reseller.refresh_from_db()
        self.assertEqual(reseller.business_name, 'Codex Global')

        # Update password
        pwd = self.client.post(reverse('reseller_settings'), {
            'action': 'change_password',
            'current_password': 'Password123!',
            'new_password': 'NewPassword456!',
            'confirm_password': 'NewPassword456!',
        })
        self.assertRedirects(pwd, reverse('reseller_settings'))
        reseller.user.refresh_from_db()
        self.assertTrue(reseller.user.check_password('NewPassword456!'))


class Phase3BrandingPublishingAndDomainTests(TestCase):
    def setUp(self):
        self.admin_user = User.objects.create_superuser(
            username='superadmin',
            email='admin@smartb.com',
            password='AdminPassword123!',
        )
        self.client.post(reverse('reseller_signup'), {
            'full_name': 'Codex Owner',
            'business_name': 'Codex Digital',
            'email': 'owner@codex.in',
            'phone': '+91 9876543210',
            'password': 'Password123!',
            'confirm_password': 'Password123!',
        })
        self.reseller = ResellerAccount.objects.get(email='owner@codex.in')

    def test_branding_customization_and_preview(self):
        res = self.client.post(reverse('reseller_branding'), {
            'brand_name': 'Codex Cards',
            'primary_color': '#2563EB',
            'secondary_color': '#0F172A',
            'support_email': 'support@codex.in',
            'support_phone': '+91 9000000001',
            'footer_text': 'Powered by Codex Cards',
        })
        self.assertRedirects(res, reverse('reseller_branding'))
        self.reseller.refresh_from_db()
        self.assertEqual(self.reseller.brand_name, 'Codex Cards')
        self.assertEqual(self.reseller.primary_color, '#2563EB')

        preview = self.client.get(reverse('reseller_preview'), follow=True)
        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, 'Codex Cards')
        self.assertContains(preview, 'Powered by Codex Cards')

    def test_publishing_approval_rejection_resubmission_and_suspension(self):
        # 1. Reseller submits publishing request -> NOT live yet
        pub_res = self.client.post(reverse('reseller_website'), {'subdomain': 'codex'})
        self.assertRedirects(pub_res, reverse('reseller_website'))
        self.reseller.refresh_from_db()
        self.assertEqual(self.reseller.publishing_status, 'pending_approval')
        self.assertEqual(WebsitePublishingRequest.objects.count(), 1)

        # Duplicate submission while pending is blocked
        self.client.post(reverse('reseller_website'), {'subdomain': 'codex'})
        self.assertEqual(WebsitePublishingRequest.objects.count(), 1)

        # Unapproved subdomain must NOT expose public site
        unapproved_res = self.client.get('/', HTTP_HOST='codex.localhost:8000')
        self.assertEqual(unapproved_res.status_code, 404)

        # 2. Super Admin logs in and rejects with reason
        self.client.force_login(self.admin_user)
        req_obj = WebsitePublishingRequest.objects.first()

        list_res = self.client.get(reverse('superadmin_publishing_requests'))
        self.assertEqual(list_res.status_code, 200)
        self.assertContains(list_res, 'Codex Digital')

        rej_res = self.client.post(
            reverse('superadmin_publishing_request_action', args=[req_obj.id]),
            {'action': 'reject', 'rejection_reason': 'Please upload a clearer footer.'},
        )
        self.assertRedirects(rej_res, reverse('superadmin_publishing_requests'))
        self.reseller.refresh_from_db()
        self.assertEqual(self.reseller.publishing_status, 'rejected')
        self.assertEqual(self.reseller.rejection_reason, 'Please upload a clearer footer.')

        # 3. Reseller resubmits and Super Admin approves
        self.client.post(reverse('reseller_login'), {
            'email': 'owner@codex.in',
            'password': 'Password123!',
        })
        self.client.post(reverse('reseller_website'), {'subdomain': 'codex'})
        self.assertEqual(WebsitePublishingRequest.objects.count(), 2)
        req2 = WebsitePublishingRequest.objects.first()

        self.client.force_login(self.admin_user)
        app_res = self.client.post(
            reverse('superadmin_publishing_request_action', args=[req2.id]),
            {'action': 'approve'},
        )
        self.assertRedirects(app_res, reverse('superadmin_publishing_requests'))
        self.reseller.refresh_from_db()
        self.assertEqual(self.reseller.publishing_status, 'live')
        self.assertTrue(self.reseller.is_website_live)

        # Now codex.localhost is publicly accessible
        live_res = self.client.get('/', HTTP_HOST='codex.localhost:8000')
        self.assertEqual(live_res.status_code, 200)

        # 4. Super Admin suspends website -> returns 404 again
        self.client.post(
            reverse('superadmin_publishing_request_action', args=[req2.id]),
            {'action': 'suspend'},
        )
        susp_res = self.client.get('/', HTTP_HOST='codex.localhost:8000')
        self.assertEqual(susp_res.status_code, 404)

    def test_custom_domain_verification_and_activation(self):
        self.reseller.subdomain = 'codex'
        self.reseller.publishing_status = 'live'
        self.reseller.save()

        self.client.post(reverse('reseller_domains'), {
            'action': 'save_domain',
            'custom_domain': 'cards.codex.in',
        })
        self.reseller.refresh_from_db()
        self.assertEqual(self.reseller.domain_status, 'pending_verification')

        # Failed DNS must NOT mark active
        with patch('apps.resellers.views.socket.getaddrinfo', side_effect=OSError('DNS failed')):
            self.client.post(reverse('reseller_domains'), {'action': 'verify_domain'})
        self.reseller.refresh_from_db()
        self.assertEqual(self.reseller.domain_status, 'connection_issue')

        # Successful DNS when website is live -> active
        with patch('apps.resellers.views.socket.getaddrinfo', return_value=[(2, 1, 6, '', ('13.201.187.136', 0))]):
            self.client.post(reverse('reseller_domains'), {'action': 'verify_domain'})
        self.reseller.refresh_from_db()
        self.assertEqual(self.reseller.domain_status, 'active')
        self.assertEqual(self.reseller.primary_website_url, 'https://cards.codex.in')

        custom_res = self.client.get('/', HTTP_HOST='cards.codex.in')
        self.assertEqual(custom_res.status_code, 200)


class Phase4WhiteLabelWebsiteAndIsolationTests(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(username='res_a', email='a@codex.in', password='Password123!')
        self.reseller_a = ResellerAccount.objects.create(
            user=self.user_a,
            full_name='Alice Codex',
            business_name='Codex Cards',
            email='a@codex.in',
            phone='+91 9000000001',
            subdomain='codex',
            publishing_status='live',
            brand_name='Codex Cards',
            primary_color='#2563EB',
            secondary_color='#0F172A',
            footer_text='Powered by Codex Cards',
        )

        self.user_b = User.objects.create_user(username='res_b', email='b@techworld.in', password='Password123!')
        self.reseller_b = ResellerAccount.objects.create(
            user=self.user_b,
            full_name='Bob Tech',
            business_name='TechWorld',
            email='b@techworld.in',
            phone='+91 9000000002',
            subdomain='techworld',
            publishing_status='live',
            brand_name='TechWorld',
            primary_color='#DC2626',
            secondary_color='#1E293B',
            footer_text='Powered by TechWorld',
        )

    def test_reseller_preview_uses_full_smartb_landing_with_reseller_branding(self):
        self.client.post(reverse('reseller_login'), {
            'email': 'a@codex.in',
            'password': 'Password123!',
        })
        # Live reseller preview redirects to its isolated subdomain URL
        res = self.client.get(reverse('reseller_preview'), HTTP_HOST='localhost:8000')
        self.assertEqual(res.status_code, 302)
        self.assertIn('codex.localhost', res.url)

        # Opening main host / after ?reseller_preview= stays Smartb (never leaks across tabs)
        self.client.get('/?reseller_preview=' + str(self.reseller_a.id))
        main_res = self.client.get('/', HTTP_HOST='localhost:8000')
        self.assertEqual(main_res.status_code, 200)
        self.assertContains(main_res, 'Powered by Medowa Global')
        self.assertNotContains(main_res, 'Powered by Codex Cards')

        # Signing out on reseller subdomain stays on reseller subdomain
        out_res = self.client.get('/logout/', HTTP_HOST='codex.localhost:8000', follow=True)
        self.assertEqual(out_res.status_code, 200)
        self.assertContains(out_res, 'Codex Cards')
        self.assertNotContains(out_res, 'Powered by Medowa Global')

    def test_live_white_label_branding_vs_main_smartb(self):
        main_res = self.client.get('/', HTTP_HOST='localhost:8000')
        self.assertEqual(main_res.status_code, 200)
        self.assertContains(main_res, 'Powered by Medowa Global')
        self.assertContains(main_res, 'Become a Reseller')

        codex_res = self.client.get('/', HTTP_HOST='codex.localhost:8000')
        self.assertEqual(codex_res.status_code, 200)
        self.assertContains(codex_res, 'Codex Cards')
        self.assertContains(codex_res, 'Powered by Codex Cards')
        self.assertNotContains(codex_res, 'Powered by Medowa Global')
        self.assertNotContains(codex_res, 'Become a Reseller')

        plan_res = self.client.get('/card/choose/', HTTP_HOST='codex.localhost:8000')
        self.assertEqual(plan_res.status_code, 200)
        self.assertContains(plan_res, 'Codex Cards')

    def test_customer_registration_and_tenant_isolation(self):
        # Customer 1 signs up on codex.localhost
        s1 = self.client.post('/signup/', {
            'full_name': 'Cust One',
            'email': 'cust1@example.com',
            'username': 'custone',
            'password': 'Password123!',
            'confirm_password': 'Password123!',
        }, HTTP_HOST='codex.localhost:8000')
        self.assertEqual(s1.status_code, 302)
        self.assertTrue(
            ResellerCustomer.objects.filter(reseller=self.reseller_a, user__username='custone').exists()
        )
        self.client.get('/logout/', HTTP_HOST='codex.localhost:8000')

        # Customer 1 CANNOT log in on techworld.localhost or main SmartB
        bad_login = self.client.post('/login/', {
            'login_identifier': 'custone',
            'password': 'Password123!',
        }, HTTP_HOST='techworld.localhost:8000')
        self.assertEqual(bad_login.status_code, 200)
        self.assertContains(bad_login, 'Invalid email/username or password')

        # Reseller B's Customer Activity does NOT see Customer 1
        self.client.post(reverse('reseller_login'), {
            'email': 'b@techworld.in',
            'password': 'Password123!',
        })
        cust_b = self.client.get(reverse('reseller_customers'))
        self.assertEqual(cust_b.status_code, 200)
        self.assertNotContains(cust_b, 'Cust One')

        # Reseller A's Customer Activity DOES see Customer 1
        self.client.get(reverse('reseller_logout'))
        self.client.post(reverse('reseller_login'), {
            'email': 'a@codex.in',
            'password': 'Password123!',
        })
        cust_a = self.client.get(reverse('reseller_customers'))
        self.assertEqual(cust_a.status_code, 200)
        self.assertContains(cust_a, 'Cust One')


class Phase5WalletAndGlobalPricingTests(TestCase):
    def setUp(self):
        self.admin_user = User.objects.create_superuser(
            username='superadmin5',
            email='admin5@smartb.com',
            password='AdminPassword123!',
        )
        self.reseller_user = User.objects.create_user(
            username='res_wallet',
            email='wallet@codex.in',
            password='Password123!',
        )
        self.reseller = ResellerAccount.objects.create(
            user=self.reseller_user,
            full_name='Wallet Owner',
            business_name='Codex Wallet',
            email='wallet@codex.in',
            phone='+91 9000000010',
            subdomain='codexw',
            publishing_status='live',
            brand_name='Codex Wallet',
        )

    def test_test_razorpay_wallet_recharge_verification_and_idempotency(self):
        self.client.post(reverse('reseller_login'), {
            'email': 'wallet@codex.in',
            'password': 'Password123!',
        })

        # 1. Create order
        ord_res = self.client.post(
            reverse('reseller_wallet_create_order'),
            data=json.dumps({'amount': '1000'}),
            content_type='application/json',
        )
        self.assertEqual(ord_res.status_code, 200)
        data = ord_res.json()
        order_id = data['order_id']
        pay_id = data['test_payment_id']
        sig = data['test_signature']

        # 2. Failed outcome or bad signature must NOT credit wallet
        bad_sig = self.client.post(
            reverse('reseller_wallet_verify'),
            data=json.dumps({
                'razorpay_order_id': order_id,
                'razorpay_payment_id': pay_id,
                'razorpay_signature': 'invalid_sig',
                'outcome': 'success',
            }),
            content_type='application/json',
        )
        self.assertEqual(bad_sig.status_code, 400)
        self.reseller.refresh_from_db()
        self.assertEqual(self.reseller.wallet_balance, Decimal('0.00'))

        # 3. Valid signature credits wallet
        ok_res = self.client.post(
            reverse('reseller_wallet_verify'),
            data=json.dumps({
                'razorpay_order_id': order_id,
                'razorpay_payment_id': pay_id,
                'razorpay_signature': sig,
                'outcome': 'success',
            }),
            content_type='application/json',
        )
        self.assertEqual(ok_res.status_code, 200)
        self.reseller.refresh_from_db()
        self.assertEqual(self.reseller.wallet_balance, Decimal('1000.00'))

        # 4. Duplicate verify call does NOT double-credit
        dup_res = self.client.post(
            reverse('reseller_wallet_verify'),
            data=json.dumps({
                'razorpay_order_id': order_id,
                'razorpay_payment_id': pay_id,
                'razorpay_signature': sig,
                'outcome': 'success',
            }),
            content_type='application/json',
        )
        self.assertEqual(dup_res.status_code, 200)
        self.assertEqual(dup_res.json()['status'], 'already_processed')
        self.reseller.refresh_from_db()
        self.assertEqual(self.reseller.wallet_balance, Decimal('1000.00'))

    def test_payment_gateway_toggles_and_api_config(self):
        self.client.post(reverse('reseller_login'), {
            'email': 'wallet@codex.in',
            'password': 'Password123!',
        })
        res = self.client.post(reverse('reseller_wallet'), {
            'action': 'save_gateway_config',
            'active_gateway': 'cashfree',
            'razorpay_enabled': 'on',
            'razorpay_test_mode': 'on',
            'razorpay_key_id': 'rzp_test_custom123',
            'cashfree_enabled': 'on',
            'cashfree_app_id': 'cf_app_999',
        })
        self.assertRedirects(res, reverse('reseller_wallet'))
        cfg = ResellerPaymentGatewayConfig.objects.get(reseller=self.reseller)
        self.assertEqual(cfg.active_gateway, 'cashfree')
        self.assertTrue(cfg.cashfree_enabled)
        self.assertEqual(cfg.razorpay_key_id, 'rzp_test_custom123')

    def test_global_pricing_and_qualifying_card_deductions_no_draft_or_edit_charge(self):
        # Super Admin updates global pricing
        self.client.force_login(self.admin_user)
        pr_res = self.client.post(reverse('superadmin_reseller_pricing'), {
            'personal_card_deduction': '350',
            'enterprise_slot_deduction': '500',
            'low_balance_threshold': '200',
            'note': 'Phase 5 test rate',
        })
        self.assertRedirects(pr_res, reverse('superadmin_reseller_pricing'))
        self.assertEqual(GlobalResellerPricing.get_pricing().personal_card_deduction, Decimal('350.00'))
        self.assertEqual(GlobalPricingHistory.objects.count(), 1)

        # Credit reseller wallet with 600
        self.reseller.wallet_balance = Decimal('600.00')
        self.reseller.save()

        # Customer signs up on codexw.localhost
        self.client.logout()
        self.client.post('/signup/', {
            'full_name': 'Buyer One',
            'email': 'buyer1@example.com',
            'username': 'buyer1',
            'password': 'Password123!',
            'confirm_password': 'Password123!',
        }, HTTP_HOST='codexw.localhost:8000')

        # 1. Saving a draft does NOT deduct wallet
        self.client.post('/card/create/', {
            'business_name': 'Draft Biz',
            'owner_name': 'Buyer One',
            'save_draft': '1',
        }, HTTP_HOST='codexw.localhost:8000')
        self.reseller.refresh_from_db()
        self.assertEqual(self.reseller.wallet_balance, Decimal('600.00'))

        # 2. Publishing a new personal card deducts ₹350 once
        self.client.post('/card/create/', {
            'business_name': 'Live Biz',
            'owner_name': 'Buyer One',
            'razorpay_payment_id': 'pay_cust_1',
        }, HTTP_HOST='codexw.localhost:8000')
        self.reseller.refresh_from_db()
        self.assertEqual(self.reseller.wallet_balance, Decimal('250.00'))
        live_card = BusinessCard.objects.get(business_name='Live Biz')
        self.assertTrue(live_card.is_published)

        # 3. Editing an already-published card does NOT deduct again
        self.client.post(f'/card/edit/{live_card.card_id}/', {
            'business_name': 'Live Biz Updated',
            'owner_name': 'Buyer One',
        }, HTTP_HOST='codexw.localhost:8000')
        self.reseller.refresh_from_db()
        self.assertEqual(self.reseller.wallet_balance, Decimal('250.00'))

        # 4. Second customer signs up and tries to publish a new personal card (needs ₹350, balance ₹250) -> blocked, saved as draft
        self.client.get('/logout/', HTTP_HOST='codexw.localhost:8000')
        self.client.post('/signup/', {
            'full_name': 'Buyer Two',
            'email': 'buyer2@example.com',
            'username': 'buyer2',
            'password': 'Password123!',
            'confirm_password': 'Password123!',
        }, HTTP_HOST='codexw.localhost:8000')
        self.client.post('/card/create/', {
            'business_name': 'Blocked Biz',
            'owner_name': 'Buyer Two',
            'razorpay_payment_id': 'pay_cust_2',
        }, HTTP_HOST='codexw.localhost:8000')
        self.reseller.refresh_from_db()
        self.assertEqual(self.reseller.wallet_balance, Decimal('250.00'))
        blocked_card = BusinessCard.objects.get(business_name='Blocked Biz')
        self.assertFalse(blocked_card.is_published)

        # 5. Direct deduction idempotency check
        ok, _, _ = deduct_reseller_wallet(
            reseller_id=self.reseller.id,
            amount=Decimal('100.00'),
            category='enterprise_slot_deduction',
            idempotency_key='idem_ent_1',
            description='Test slot',
        )
        self.assertTrue(ok)
        ok2, _, _ = deduct_reseller_wallet(
            reseller_id=self.reseller.id,
            amount=Decimal('100.00'),
            category='enterprise_slot_deduction',
            idempotency_key='idem_ent_1',
            description='Test slot',
        )
        self.assertTrue(ok2)
        self.reseller.refresh_from_db()
        self.assertEqual(self.reseller.wallet_balance, Decimal('150.00'))

    def test_reseller_can_customize_customer_page_pricing(self):
        self.client.post(reverse('reseller_login'), {
            'email': 'wallet@codex.in',
            'password': 'Password123!',
        })
        res = self.client.post(reverse('reseller_pricing'), {
            'personal_digital_price': '1499',
            'personal_nfc_price': '1999',
            'enterprise_5_digital_price': '4995',
            'enterprise_10_digital_price': '9990',
            'enterprise_15_digital_price': '14985',
            'enterprise_5_nfc_price': '6999',
            'enterprise_10_nfc_price': '12999',
            'enterprise_15_nfc_price': '17999',
            'enterprise_extra_card_price': '999',
        })
        self.assertRedirects(res, reverse('reseller_pricing'))

        choose_reseller = self.client.get('/card/choose/', HTTP_HOST='codexw.localhost:8000')
        self.assertEqual(choose_reseller.status_code, 200)
        self.assertContains(choose_reseller, '1499')

        choose_main = self.client.get('/card/choose/', HTTP_HOST='localhost:8000')
        self.assertEqual(choose_main.status_code, 200)
        self.assertNotContains(choose_main, '1499')


class Phase6And7PendingResumeAndSuperAdminTests(TestCase):
    def setUp(self):
        self.admin_user = User.objects.create_superuser(
            username='superadmin67',
            email='admin67@smartb.com',
            password='AdminPassword123!',
        )
        self.reseller_user = User.objects.create_user(
            username='res_p6',
            email='p6@codex.in',
            password='Password123!',
        )
        self.reseller = ResellerAccount.objects.create(
            user=self.reseller_user,
            full_name='Phase Six',
            business_name='Codex Phase6',
            email='p6@codex.in',
            phone='+91 9000000099',
            subdomain='codexp6',
            publishing_status='live',
            brand_name='Codex Phase6',
            wallet_balance=Decimal('100.00'),
        )

    def test_insufficient_balance_saves_pending_and_resumes_after_recharge_without_double_deduction(self):
        # Customer signs up and tries to publish a Personal card (needs ₹300, reseller has ₹100)
        self.client.post('/signup/', {
            'full_name': 'Pending Buyer',
            'email': 'pending@example.com',
            'username': 'pendingbuyer',
            'password': 'Password123!',
            'confirm_password': 'Password123!',
        }, HTTP_HOST='codexp6.localhost:8000')

        # When reseller wallet is ₹100 (< ₹300), card_builder hides payment button and shows unavailability message
        builder_blocked = self.client.get('/card/create/', HTTP_HOST='codexp6.localhost:8000')
        self.assertEqual(builder_blocked.status_code, 200)
        self.assertContains(builder_blocked, "Can't generate business card right now")
        self.assertNotContains(builder_blocked, 'id="btnGenerateCard"')

        res = self.client.post('/card/create/', {
            'business_name': 'Pending Card Co',
            'owner_name': 'Pending Buyer',
            'razorpay_payment_id': 'pay_cust_pending_1',
        }, HTTP_HOST='codexp6.localhost:8000')
        self.assertEqual(res.status_code, 302)

        card = BusinessCard.objects.get(business_name='Pending Card Co')
        self.assertFalse(card.is_published)
        self.reseller.refresh_from_db()
        self.assertEqual(self.reseller.wallet_balance, Decimal('100.00'))

        op = PendingPublishOperation.objects.get(reseller=self.reseller, business_card=card)
        self.assertEqual(op.status, 'pending')
        self.assertEqual(op.shortfall_amount, Decimal('200.00'))

        # Reseller logs in and recharges ₹500 via Test Razorpay -> wallet becomes ₹600 - ₹300 = ₹300, card becomes published!
        self.client.post(reverse('reseller_login'), {
            'email': 'p6@codex.in',
            'password': 'Password123!',
        })
        ord_res = self.client.post(
            reverse('reseller_wallet_create_order'),
            data=json.dumps({'amount': '500'}),
            content_type='application/json',
        ).json()
        ver_res = self.client.post(
            reverse('reseller_wallet_verify'),
            data=json.dumps({
                'razorpay_order_id': ord_res['order_id'],
                'razorpay_payment_id': ord_res['test_payment_id'],
                'razorpay_signature': ord_res['test_signature'],
                'outcome': 'success',
            }),
            content_type='application/json',
        )
        self.assertEqual(ver_res.status_code, 200)
        self.assertEqual(ver_res.json()['resumed_operations'], 1)

        card.refresh_from_db()
        op.refresh_from_db()
        self.reseller.refresh_from_db()
        self.assertTrue(card.is_published)
        self.assertEqual(op.status, 'completed')
        self.assertEqual(self.reseller.wallet_balance, Decimal('300.00'))

        # Re-verifying does not double-deduct
        self.client.post(
            reverse('reseller_wallet_verify'),
            data=json.dumps({
                'razorpay_order_id': ord_res['order_id'],
                'razorpay_payment_id': ord_res['test_payment_id'],
                'razorpay_signature': ord_res['test_signature'],
                'outcome': 'success',
            }),
            content_type='application/json',
        )
        self.reseller.refresh_from_db()
        self.assertEqual(self.reseller.wallet_balance, Decimal('300.00'))

    def test_superadmin_reseller_management_wallets_domains_and_analytics(self):
        self.client.force_login(self.admin_user)
        for name in [
            'superadmin_resellers_list',
            'superadmin_reseller_wallets',
            'superadmin_reseller_domains',
            'superadmin_reseller_analytics',
        ]:
            r = self.client.get(reverse(name))
            self.assertEqual(r.status_code, 200, f"{name} failed")
            if name == 'superadmin_reseller_analytics':
                self.assertContains(r, 'Total Resellers')
                self.assertContains(r, 'Codex Phase6')
            else:
                self.assertContains(r, 'Codex Phase6')

        # Approve directly from Super Admin Resellers List
        self.reseller.publishing_status = 'pending_approval'
        self.reseller.save()
        self.client.post(reverse('superadmin_resellers_list'), {
            'reseller_id': self.reseller.id,
            'action': 'approve',
        })
        self.reseller.refresh_from_db()
        self.assertEqual(self.reseller.publishing_status, 'live')

        # Suspend and reactivate from Super Admin Resellers List
        self.client.post(reverse('superadmin_resellers_list'), {
            'reseller_id': self.reseller.id,
            'action': 'suspend',
        })
        self.reseller.refresh_from_db()
        self.assertTrue(self.reseller.is_suspended)

        self.client.post(reverse('superadmin_resellers_list'), {
            'reseller_id': self.reseller.id,
            'action': 'reactivate',
        })
        self.reseller.refresh_from_db()
        self.assertFalse(self.reseller.is_suspended)
        self.assertEqual(self.reseller.publishing_status, 'live')

    def test_reseller_nfc_fulfillment_and_print_sheet(self):
        nfc_card = BusinessCard.objects.create(
            user=self.reseller_user,
            reseller=self.reseller,
            business_name='NFC Print Co',
            owner_name='John NFC',
            layout_config={
                'nfc_card': {
                    'ordered': True,
                    'theme': 'obsidian_black',
                    'foil': 'gold',
                    'status': 'Order Placed',
                }
            },
        )
        self.client.logout()
        self.client.post(reverse('reseller_login'), {
            'email': 'p6@codex.in',
            'password': 'Password123!',
        })

        nfc_res = self.client.get(reverse('reseller_nfc'))
        self.assertEqual(nfc_res.status_code, 200)
        self.assertContains(nfc_res, 'NFC Print Co')
        self.assertContains(nfc_res, 'Print Sheet')

        upd = self.client.post(reverse('reseller_nfc'), {
            'card_id': nfc_card.card_id,
            'nfc_status': 'Shipped',
            'tracking_info': 'BlueDart 12345',
        })
        self.assertRedirects(upd, reverse('reseller_nfc'))
        nfc_card.refresh_from_db()
        self.assertEqual(nfc_card.layout_config['nfc_card']['status'], 'Shipped')
        self.assertEqual(nfc_card.layout_config['nfc_card']['tracking_info'], 'BlueDart 12345')

        sheet = self.client.get(reverse('reseller_nfc_print_sheet', args=[nfc_card.card_id]))
        self.assertEqual(sheet.status_code, 200)
        self.assertContains(sheet, 'Codex Phase6 Hardware Fulfillment')
        self.assertContains(sheet, 'NFC Print Co')

        # Super Admin Reseller Panel also sees and manages reseller NFC orders & print sheet
        self.client.force_login(self.admin_user)
        sa_nfc = self.client.get(reverse('superadmin_reseller_nfc'))
        self.assertEqual(sa_nfc.status_code, 200)
        self.assertContains(sa_nfc, 'NFC Print Co')
        self.assertContains(sa_nfc, 'Codex Phase6')

        sa_sheet = self.client.get(reverse('superadmin_reseller_nfc_print_sheet', args=[nfc_card.card_id]))
        self.assertEqual(sa_sheet.status_code, 200)
        self.assertContains(sa_sheet, 'Codex Phase6 Hardware Fulfillment')
