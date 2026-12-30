"""Accounts on a replica: no signup, users by command, tokens on the web.

See docs/replica.md. The pages are rendered through
``layout_replica.html``; the tests here also check that they do not link to
pages a replica does not have.
"""

import re
import tempfile
from datetime import timedelta
from io import StringIO
from pathlib import Path

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, RequestFactory, TestCase, override_settings
from django.utils import timezone
from oauth2_provider.models import AccessToken, get_application_model
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from oldp.apps.accounts import replica_users
from oldp.apps.accounts.adapters import (
    CustomAccountAdapter,
    CustomSocialAccountAdapter,
)
from oldp.apps.accounts.models import APIToken
from oldp.apps.pages import renderer as pages_renderer
from oldp.utils.replica_testing import TEST_SITE_URL, replica_overrides

User = get_user_model()
Application = get_application_model()

PASSWORD = "a-long-pass-phrase-41"
# Links of pages that exist on the website but not on a replica.
WEBSITE_LINKS = (
    "/accounts/signup/",
    "/accounts/profile/",
    "/accounts/email/",
    "/accounts/3rdparty/",
    "/contact/",
    "/sources/",
    "/case/stats/",
    "/accounts/data-export/",
)

# The sections of a replica. Their links are for signed-in users.
CONTENT_LINKS = ("/case/", "/law/", "/court/")


def run(*args):
    """Run ``manage.py replica_user`` and return what it printed."""
    out = StringIO()
    call_command("replica_user", *args, stdout=out)
    return out.getvalue()


def make_user(email="jane@example.com", password=PASSWORD):
    user = replica_users.create_user(email)
    if password:
        user.set_password(password)
        user.save()
    return user


class SignupSwitchTests(TestCase):
    def setUp(self):
        self.request = RequestFactory().get("/accounts/signup/")

    def test_signup_is_open_by_default(self):
        self.assertTrue(CustomAccountAdapter().is_open_for_signup(self.request))
        self.assertTrue(
            CustomSocialAccountAdapter().is_open_for_signup(self.request, None)
        )

    @override_settings(ACCOUNT_SIGNUP_OPEN=False)
    def test_signup_can_be_closed(self):
        self.assertFalse(CustomAccountAdapter().is_open_for_signup(self.request))
        self.assertFalse(
            CustomSocialAccountAdapter().is_open_for_signup(self.request, None)
        )

    def test_new_user_gets_the_legacy_token(self):
        user = User.objects.create_user("legacy", "legacy@example.com", PASSWORD)

        self.assertTrue(Token.objects.filter(user=user).exists())

    @override_settings(REPLICA_MODE=True)
    def test_replica_user_gets_no_legacy_token(self):
        # The page that shows and renews it is not routed on a replica.
        user = User.objects.create_user("modern", "modern@example.com", PASSWORD)

        self.assertFalse(Token.objects.filter(user=user).exists())


@override_settings(**replica_overrides())
class ReplicaPagesTests(TestCase):
    """What a browser sees."""

    def setUp(self):
        cache.clear()
        self.client = Client()

    def assertReplicaPage(self, response, status=200):
        self.assertEqual(response.status_code, status)
        html = response.content.decode()
        self.assertIn("css/replica.css", html)
        self.assertIn('content="noindex, nofollow"', html)
        for link in WEBSITE_LINKS:
            self.assertNotIn(f'href="{link}', html)
        signed_in = response.wsgi_request.user.is_authenticated
        for link in CONTENT_LINKS:
            self.assertEqual(f'href="{link}"' in html, signed_in, link)
        return html

    def test_login_page(self):
        html = self.assertReplicaPage(self.client.get("/accounts/login/"))

        self.assertIn('name="password"', html)
        self.assertIn('href="/accounts/password/reset/"', html)
        self.assertNotIn("sign up", html.lower())
        self.assertNotIn("github", html.lower())
        self.assertNotIn("google", html.lower())

    def test_footer_links_to_the_legal_pages(self):
        html = self.client.get("/accounts/login/").content.decode()

        for slug in ("imprint", "privacy", "terms"):
            self.assertIn(f'href="/pages/{slug}/"', html)

    def test_legal_pages_are_public(self):
        for slug, title in (
            ("imprint", "Replica imprint"),
            ("privacy", "Replica privacy policy"),
            ("terms", "Replica terms"),
        ):
            with self.subTest(page=slug):
                html = self.assertReplicaPage(self.client.get(f"/pages/{slug}/"))
                self.assertIn(title, html)

    def test_imprint_shows_the_operator_from_the_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "imprint.md").write_text(
                "title: Imprint\n\n# Imprint\n\n"
                "{{ operator.name }}, {{ operator.city }}\n",
                encoding="utf-8",
            )
            with override_settings(
                MARKDOWN_PAGES_DIR=directory,
                SITE_OPERATOR={"name": "Example e.V.", "city": "Sample Town"},
            ):
                pages_renderer._render.cache_clear()
                # No session: a visitor reads it before signing in.
                html = self.assertReplicaPage(self.client.get("/pages/imprint/"))
        pages_renderer._render.cache_clear()

        self.assertIn("Example e.V., Sample Town", html)
        self.assertIn('href="/pages/imprint/"', html)

    def test_unknown_page_is_a_replica_404(self):
        self.assertReplicaPage(self.client.get("/pages/nothing-here/"), status=404)
        self.assertReplicaPage(self.client.get("/contact/"), status=404)

    def test_home_leads_to_the_login_page(self):
        response = self.client.get("/", follow=True)

        self.assertEqual(response.redirect_chain, [("/accounts/login/?next=/", 302)])

    def test_robots_txt_keeps_crawlers_out(self):
        response = self.client.get("/robots.txt")

        self.assertEqual(response.content.decode(), "User-agent: *\nDisallow: /\n")

    def test_login_leads_to_the_token_page(self):
        make_user()

        response = self.client.post(
            "/accounts/login/", {"login": "jane@example.com", "password": PASSWORD}
        )

        # Not to the profile prompt, which a replica does not have.
        self.assertRedirects(response, "/accounts/api/tokens/")

    def test_wrong_password_does_not_sign_in(self):
        make_user()

        response = self.client.post(
            "/accounts/login/", {"login": "jane@example.com", "password": "wrong"}
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_signed_in_pages(self):
        self.client.force_login(make_user())

        for url in (
            "/accounts/api/tokens/",
            "/accounts/api/tokens/create/",
            "/accounts/password/change/",
            "/accounts/logout/",
        ):
            with self.subTest(url=url):
                html = self.assertReplicaPage(self.client.get(url))
                self.assertIn('href="/accounts/logout/"', html)
                self.assertNotIn("Personal Tokens", html)

    def test_logout_leads_to_the_login_page(self):
        self.client.force_login(make_user())

        response = self.client.post("/accounts/logout/")

        self.assertRedirects(response, "/accounts/login/")

    def test_password_reset_mail(self):
        make_user()

        response = self.client.post(
            "/accounts/password/reset/", {"email": "jane@example.com"}
        )

        self.assertRedirects(response, "/accounts/password/reset/done/")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("/accounts/password/reset/key/", mail.outbox[0].body)

    def test_oauth_consent_page(self):
        self.client.force_login(make_user())
        app = Application.objects.create(
            name="Desk assistant",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://client.example/callback",
        )

        response = self.client.get(
            "/oauth/authorize/",
            {
                "client_id": app.client_id,
                "response_type": "code",
                "redirect_uri": "https://client.example/callback",
                "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
                "code_challenge_method": "S256",
                "scope": "read",
            },
        )

        html = self.assertReplicaPage(response)
        self.assertIn("Desk assistant", html)


@override_settings(**replica_overrides())
class ReplicaTokenPagesTests(TestCase):
    """A user creates a token on the web, uses it and revokes it."""

    fixtures = [
        "locations/countries.json",
        "locations/states.json",
        "locations/cities.json",
        "courts/courts.json",
    ]

    def setUp(self):
        cache.clear()
        self.user = make_user()
        self.client = Client()
        self.client.force_login(self.user)

    def test_create_use_and_revoke_a_token(self):
        response = self.client.post(
            "/accounts/api/tokens/create/",
            {"name": "Pipeline", "expiration_days": "365"},
            follow=True,
        )
        token = APIToken.objects.get(user=self.user)

        # The key is shown once, on the page after creation.
        self.assertContains(response, token.key)
        self.assertNotContains(self.client.get("/accounts/api/tokens/"), token.key)

        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        self.assertEqual(api.get("/api/courts/").status_code, 200)
        self.assertEqual(api.post("/api/courts/", {}).status_code, 403)

        response = self.client.post(f"/accounts/api/tokens/{token.pk}/revoke/")

        self.assertRedirects(response, "/accounts/api/tokens/")
        self.assertEqual(api.get("/api/courts/").status_code, 401)

    def test_token_limit(self):
        with self.settings(API_TOKENS_PER_USER_DEFAULT=1):
            self.client.post("/accounts/api/tokens/create/", {"name": "One"})
            self.client.post("/accounts/api/tokens/create/", {"name": "Two"})

        self.assertEqual(APIToken.objects.filter(user=self.user).count(), 1)

    def test_another_users_token_cannot_be_revoked(self):
        other = make_user("other@example.com")
        token = APIToken.objects.create(user=other, name="theirs")

        response = self.client.post(f"/accounts/api/tokens/{token.pk}/revoke/")

        self.assertEqual(response.status_code, 404)
        self.assertTrue(APIToken.objects.filter(pk=token.pk).exists())


@override_settings(**replica_overrides())
class ReplicaUserCommandTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_add_creates_a_user_who_cannot_sign_in_yet(self):
        output = run("add", "Jane@Example.com")

        user = User.objects.get(email="jane@example.com")
        self.assertIn("Created jane@example.com", output)
        self.assertFalse(user.has_usable_password())
        self.assertTrue(user.is_active)
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        address = EmailAddress.objects.get(user=user)
        self.assertTrue(address.verified and address.primary)

    def test_add_mails_a_link_that_sets_the_password(self):
        run("add", "jane@example.com")

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["jane@example.com"])
        link = re.search(
            rf"{re.escape(TEST_SITE_URL)}(/accounts/password/reset/key/\S+)",
            message.body,
        ).group(1)

        client = Client()
        page = client.get(link, follow=True)
        self.assertEqual(page.status_code, 200)
        response = client.post(
            page.redirect_chain[-1][0],
            {"password1": PASSWORD, "password2": PASSWORD},
        )
        self.assertEqual(response.status_code, 302)

        response = client.post(
            "/accounts/login/", {"login": "jane@example.com", "password": PASSWORD}
        )
        self.assertRedirects(response, "/accounts/api/tokens/")

    def test_add_without_mail_prints_the_link(self):
        output = run("add", "jane@example.com", "--no-mail")

        self.assertEqual(mail.outbox, [])
        self.assertIn(f"{TEST_SITE_URL}/accounts/password/reset/key/", output)

    def test_add_with_username(self):
        run("add", "jane@example.com", "--username", "jane", "--no-mail")

        self.assertEqual(User.objects.get(email="jane@example.com").username, "jane")

    def test_add_refuses_a_taken_address(self):
        run("add", "jane@example.com", "--no-mail")

        with self.assertRaisesMessage(CommandError, "exists"):
            run("add", "JANE@example.com")
        self.assertEqual(User.objects.count(), 1)

    def test_add_refuses_a_taken_username(self):
        run("add", "jane@example.com", "--username", "jane", "--no-mail")

        with self.assertRaisesMessage(CommandError, "taken"):
            run("add", "other@example.com", "--username", "jane")

    def test_default_usernames_do_not_collide(self):
        User.objects.create_user("jane@example.com", "elsewhere@example.com")

        run("add", "jane@example.com", "--no-mail")

        user = User.objects.get(email="jane@example.com")
        self.assertEqual(user.username, "jane@example.com-2")

    def test_invite_sends_a_new_link(self):
        run("add", "jane@example.com", "--no-mail")

        run("invite", "jane@example.com")

        self.assertEqual(len(mail.outbox), 1)

    def test_unknown_user(self):
        for action in ("invite", "disable", "enable", "remove"):
            with (
                self.subTest(action=action),
                self.assertRaisesMessage(CommandError, "No user"),
            ):
                run(action, "nobody@example.com")

    def test_disable_cuts_off_every_way_in(self):
        user = make_user()
        token = APIToken.objects.create(user=user, name="t")
        app = Application.objects.create(
            name="client",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://client.example/callback",
        )
        AccessToken.objects.create(
            user=user,
            application=app,
            token="oauth-token",
            expires=timezone.now() + timedelta(hours=1),
            scope="read",
        )
        browser = Client()
        browser.force_login(user)
        other = make_user("other@example.com")
        other_browser = Client()
        other_browser.force_login(other)
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        self.assertEqual(api.get("/api/cases/").status_code, 200)

        run("disable", "jane@example.com")

        self.assertEqual(api.get("/api/cases/").status_code, 401)
        self.assertEqual(browser.get("/accounts/api/tokens/").status_code, 302)
        self.assertFalse(AccessToken.objects.filter(user=user).exists())
        # Other users are not signed out.
        self.assertEqual(other_browser.get("/accounts/api/tokens/").status_code, 200)
        self.assertEqual(Session.objects.count(), 1)
        login = Client().post(
            "/accounts/login/", {"login": "jane@example.com", "password": PASSWORD}
        )
        self.assertNotEqual(login.get("Location"), "/accounts/api/tokens/")
        with self.assertRaisesMessage(CommandError, "disabled"):
            run("invite", "jane@example.com")

    def test_enable_brings_api_tokens_back(self):
        user = make_user()
        token = APIToken.objects.create(user=user, name="t")
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        run("disable", "jane@example.com")

        run("enable", "jane@example.com")

        self.assertEqual(api.get("/api/cases/").status_code, 200)

    def test_remove_needs_confirmation(self):
        make_user()

        with self.assertRaisesMessage(CommandError, "--yes"):
            run("remove", "jane@example.com")
        self.assertTrue(User.objects.filter(email="jane@example.com").exists())

    def test_remove_deletes_user_and_tokens(self):
        user = make_user()
        APIToken.objects.create(user=user, name="t")

        run("remove", "jane@example.com", "--yes")

        self.assertFalse(User.objects.exists())
        self.assertFalse(APIToken.objects.exists())
        self.assertFalse(EmailAddress.objects.exists())

    def test_grant_and_revoke_the_right_to_read_the_version(self):
        run("add", "monitor@example.com", "--no-mail")
        user = User.objects.get(email="monitor@example.com")
        token = APIToken.objects.create(user=user, name="probe")
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        self.assertEqual(client.get("/api/version/").status_code, 403)

        self.assertIn(
            "may now read: version", run("grant", "monitor@example.com", "version")
        )
        self.assertEqual(client.get("/api/version/").status_code, 200)
        self.assertIn("may read: version", run("list"))

        run("revoke", "monitor@example.com", "version")
        self.assertEqual(client.get("/api/version/").status_code, 403)
        self.assertNotIn("may read", run("list"))

    def test_grant_knows_only_its_rights(self):
        run("add", "monitor@example.com", "--no-mail")
        with self.assertRaises(CommandError):
            run("grant", "monitor@example.com", "everything")
        with self.assertRaises(CommandError):
            run("grant", "nobody@example.com", "version")
        self.assertFalse(
            User.objects.get(email="monitor@example.com").user_permissions.exists()
        )

    def test_list(self):
        user = make_user()
        APIToken.objects.create(user=user, name="t")
        run("add", "new@example.com", "--no-mail")
        run("disable", "jane@example.com")

        output = run("list")

        self.assertIn(
            "jane@example.com  disabled, 1 token(s), last login never", output
        )
        self.assertIn("new@example.com  active, no password yet, 0 token(s)", output)
        self.assertIn("2 user(s).", output)


class SiteRowTests(TestCase):
    """The name that allauth's mails greet with."""

    def _migrate_signal(self, app_label="sites"):
        from django.apps import apps

        from oldp.apps.accounts.signals import name_site_of_replica

        name_site_of_replica(sender=apps.get_app_config(app_label))

    def _site(self):
        from django.contrib.sites.models import Site

        return Site.objects.get(pk=1)

    @override_settings(**replica_overrides(SITE_TITLE="Legal Data Desk"))
    def test_migrate_names_the_site_of_a_replica(self):
        self._migrate_signal()

        site = self._site()
        self.assertEqual(site.name, "Legal Data Desk")
        self.assertEqual(site.domain, "replica.example")

    @override_settings(**replica_overrides(SITE_TITLE="Legal Data Desk"))
    def test_only_the_sites_app_triggers_it(self):
        self._migrate_signal("accounts")

        self.assertEqual(self._site().name, "example.com")

    def test_other_servers_keep_their_site_row(self):
        self._migrate_signal()

        self.assertEqual(self._site().name, "example.com")

    @override_settings(**replica_overrides(SITE_TITLE="Legal Data Desk"))
    def test_password_reset_mail_is_from_the_replica(self):
        self._migrate_signal()
        make_user()

        Client().post("/accounts/password/reset/", {"email": "jane@example.com"})

        message = mail.outbox[0]
        self.assertIn("Legal Data Desk", message.subject)
        self.assertIn("Hello from Legal Data Desk", message.body)
        self.assertNotIn("example.com!", message.body)


class ReplicaUserCommandElsewhereTests(TestCase):
    def test_command_is_refused_outside_replica_mode(self):
        with self.assertRaisesMessage(CommandError, "REPLICA_MODE"):
            run("add", "jane@example.com")
        self.assertFalse(User.objects.exists())
