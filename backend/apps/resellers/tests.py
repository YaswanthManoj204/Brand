from unittest.mock import patch
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from .models import ResellerAccount, ResellerCustomer, WebsitePublishingRequest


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

        preview = self.client.get(reverse('reseller_preview'))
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
        res = self.client.get(reverse('reseller_preview'))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Smart Business Cards')
        self.assertContains(res, 'Codex Cards')
        self.assertContains(res, 'Powered by Codex Cards')
        self.assertNotContains(res, 'Powered by Medowa Global')
        self.assertNotContains(res, 'Become a Reseller')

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
