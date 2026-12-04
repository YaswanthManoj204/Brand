from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from .models import ResellerAccount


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
