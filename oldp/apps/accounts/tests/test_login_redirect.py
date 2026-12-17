"""After login and signup users return to the page they came from."""

import re
from urllib.parse import quote

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase
from django.urls import reverse

TARGET = "/search/?q=%22VI%20ZR%201244%2F20%22&page=2"
PASSWORD = "Xk9-quiet-harbour"


class LoginRedirectTestCase(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            "returning", "returning@example.com", PASSWORD
        )
        EmailAddress.objects.create(
            user=self.user, email=self.user.email, verified=True, primary=True
        )
        self.login_url = reverse("account_login")
        self.prompt_url = reverse("account_profile_enrichment")

    def _skip_prompt(self):
        self.user.profile.mark_enrichment_prompted()
        self.user.profile.save()

    def _login(self, **data):
        return self.client.post(
            self.login_url, {"login": "returning", "password": PASSWORD, **data}
        )

    def test_returns_to_page(self):
        self._skip_prompt()
        response = self._login(next=TARGET)
        self.assertRedirects(response, TARGET, fetch_redirect_response=False)
        self.assertEqual(response["Clear-Site-Data"], '"cache"')

    def test_signed_in_user_is_sent_on(self):
        self._skip_prompt()
        self.client.force_login(self.user)
        response = self.client.get(self.login_url, {"next": TARGET})
        self.assertRedirects(response, TARGET, fetch_redirect_response=False)

    def test_other_sites_are_ignored(self):
        self._skip_prompt()
        response = self._login(next="https://evil.example/")
        self.assertNotIn("evil", response["Location"])

    def test_prompt_continues_to_page(self):
        response = self._login(next=TARGET)
        self.assertEqual(
            response["Location"], f"{self.prompt_url}?next={quote(TARGET, safe='')}"
        )
        self.assertContains(
            self.client.get(response["Location"]), 'name="next" value="/search/'
        )
        response = self.client.post(self.prompt_url, {"skip": "1", "next": TARGET})
        self.assertRedirects(response, TARGET, fetch_redirect_response=False)

    def test_prompt_ignores_other_sites(self):
        self.client.force_login(self.user)
        response = self.client.post(
            self.prompt_url, {"skip": "1", "next": "https://evil.example/"}
        )
        self.assertRedirects(
            response, reverse("account_profile"), fetch_redirect_response=False
        )

    def test_oauth_login_is_not_interrupted(self):
        target = "/oauth/authorize/?client_id=abc"
        response = self._login(next=target)
        self.assertEqual(response["Location"], target)

    def test_login_page_links_to_signup_with_page(self):
        response = self.client.get(self.login_url, {"next": TARGET})
        self.assertContains(response, f"{reverse('account_signup')}?next=")

    def test_header_links_do_not_contain_page(self):
        self.assertNotContains(self.client.get("/"), "?next=")


class SignupRedirectTestCase(TestCase):
    def test_returns_to_page_after_confirmation(self):
        response = self.client.post(
            reverse("account_signup"),
            {
                "email": "new@example.com",
                "username": "newcomer",
                "password1": PASSWORD,
                "password2": PASSWORD,
                "next": TARGET,
            },
        )
        self.assertEqual(response.status_code, 302)
        path = re.search(r"/accounts/confirm-email/\S+", mail.outbox[-1].body).group()
        response = self.client.post(path)
        self.assertEqual(
            response["Location"],
            f"{reverse('account_login')}?next={quote(TARGET, safe='')}",
        )
