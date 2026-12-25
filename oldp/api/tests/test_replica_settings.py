"""The API switches that replica mode sets (docs/replica.md).

Each switch is an ordinary setting with the old behaviour as its default;
``ReplicaSettings`` only picks other values. The tests check both sides.
"""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from rest_framework.exceptions import Throttled
from rest_framework.request import Request
from rest_framework.test import APIClient

from oldp.api import CappedLimitOffsetPagination
from oldp.api.cache import cache_page_for_anonymous
from oldp.api.exceptions import full_details_exception_handler
from oldp.apps.accounts.models import APIToken
from oldp.apps.accounts.permissions import sign_in_instructions
from oldp.settings import ReplicaSettings
from oldp.utils.replica_testing import replica_overrides

User = get_user_model()

LOCMEM = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "replica-settings-tests",
    }
}


class ReplicaSettingsShapeTests(SimpleTestCase):
    """The values themselves: what a replica must never be without."""

    def test_closed_by_constants_not_by_environment(self):
        # Plain attributes cannot be changed through DJANGO_* variables.
        for name, expected in (
            ("REPLICA_MODE", True),
            ("DEBUG", False),
            ("ROOT_URLCONF", "oldp.urls_replica"),
            ("ACCOUNT_SIGNUP_OPEN", False),
            ("MCP_REQUIRE_AUTH", True),
            ("MCP_SEARCH_REQUIRE_AUTH", True),
            ("MCP_TRUSTED_ANON_CIDRS", []),
            ("API_SEARCH_REQUIRE_AUTH", True),
            ("API_CITATIONS_REQUIRE_AUTH", True),
            ("API_ANON_RESPONSE_CACHE", False),
            ("ANON_CACHE_ENABLED", False),
        ):
            with self.subTest(setting=name):
                self.assertEqual(vars(ReplicaSettings)[name], expected)

    def test_default_permission_and_renderer(self):
        rest = ReplicaSettings.REST_FRAMEWORK

        self.assertEqual(
            list(rest["DEFAULT_PERMISSION_CLASSES"]),
            ["oldp.apps.accounts.permissions.ReplicaReadOnly"],
        )
        self.assertEqual(
            list(rest["DEFAULT_RENDERER_CLASSES"]),
            ["rest_framework.renderers.JSONRenderer"],
        )

    def test_no_website_middleware(self):
        middleware = " ".join(ReplicaSettings.MIDDLEWARE)

        self.assertNotIn("FlatpageFallbackMiddleware", middleware)
        self.assertNotIn("AnonymousPublicCacheMiddleware", middleware)
        self.assertIn("SecurityMiddleware", middleware)
        self.assertIn("CsrfViewMiddleware", middleware)

    def test_mcp_instructions_do_not_offer_the_feedback_tool(self):
        instructions = ReplicaSettings.DJANGO_MCP_GLOBAL_SERVER_CONFIG["instructions"]

        self.assertNotIn("submit_feedback", instructions)
        self.assertIn("get_platform_info", instructions)


class SignInInstructionsTests(TestCase):
    def test_open_signup_points_at_the_signup_page(self):
        text = sign_in_instructions()

        self.assertIn("/accounts/signup/", text)
        self.assertIn("free account", text)

    @override_settings(**replica_overrides())
    def test_closed_signup_points_at_the_login_page(self):
        text = sign_in_instructions()

        self.assertIn("https://replica.example/accounts/login/", text)
        self.assertIn("https://replica.example/accounts/api/tokens/", text)
        self.assertNotIn("free account", text)


@override_settings(CACHES=LOCMEM)
class PageSizeSettingTests(TestCase):
    fixtures = [
        "locations/countries.json",
        "locations/states.json",
        "locations/cities.json",
        "courts/courts.json",
    ]

    def setUp(self):
        cache.clear()

    def _count(self, limit):
        response = APIClient().get("/api/courts/", {"limit": limit})
        self.assertEqual(response.status_code, 200)
        return len(response.json()["results"])

    def test_default_cap(self):
        self.assertEqual(CappedLimitOffsetPagination().max_limit, 1000)

    @override_settings(API_MAX_PAGE_SIZE=2)
    def test_cap_follows_the_setting(self):
        self.assertEqual(CappedLimitOffsetPagination().max_limit, 2)
        self.assertEqual(self._count(500), 2)

    def test_a_larger_page_is_served_without_the_lower_cap(self):
        self.assertGreater(self._count(500), 2)


@override_settings(CACHES=LOCMEM)
class AnonymousResponseCacheSwitchTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.calls = 0

        @cache_page_for_anonymous(60)
        def view(request):
            self.calls += 1
            return HttpResponse(f"answer {self.calls}")

        self.view = view

    def _get(self):
        return self.view(RequestFactory().get("/api/courts/")).content

    def test_anonymous_answers_are_cached_by_default(self):
        self.assertEqual(self._get(), self._get())
        self.assertEqual(self.calls, 1)

    @override_settings(API_ANON_RESPONSE_CACHE=False)
    def test_switch_turns_the_cache_off(self):
        self.assertNotEqual(self._get(), self._get())
        self.assertEqual(self.calls, 2)

    def test_switched_off_requests_leave_nothing_behind(self):
        with self.settings(API_ANON_RESPONSE_CACHE=False):
            self._get()

        # The first cached request still runs the view.
        self._get()
        self.assertEqual(self.calls, 2)


@override_settings(**replica_overrides())
class ReplicaWhoAmITests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            "reader", "reader@example.com", "pw-123456"
        )
        self.token = APIToken.objects.create(user=self.user, name="t")

    def test_anonymous_is_asked_to_sign_in(self):
        self.assertEqual(APIClient().get("/api/whoami/").status_code, 401)

    def test_no_hint_to_pages_a_replica_does_not_have(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}")

        response = client.get("/api/whoami/")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["authenticated"])
        self.assertEqual(body["user"]["username"], "reader")
        self.assertIsNone(body["upgrade"])


class RateLimitHintTests(TestCase):
    """The ``upgrade`` hint of a 429 where there is no signup or contact form."""

    def _handle(self, user=None):
        request = Request(RequestFactory().get("/api/cases/"))
        if user is not None:
            request.user = user
        response = full_details_exception_handler(
            Throttled(wait=12), {"request": request, "view": None}
        )
        return response

    @override_settings(**replica_overrides())
    def test_signed_in_user_on_a_replica(self):
        user = User.objects.create_user("reader", "reader@example.com", "pw-123456")

        response = self._handle(user)

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.data["retry_after"], 12)
        upgrade = response.data["upgrade"]
        self.assertEqual(set(upgrade), {"message"})
        self.assertIn("rate limit", upgrade["message"])
        self.assertNotIn("free", upgrade["message"])

    @override_settings(**replica_overrides())
    def test_anonymous_on_a_replica_does_not_fail(self):
        upgrade = self._handle().data["upgrade"]

        self.assertEqual(set(upgrade), {"message"})

    def test_open_server_keeps_its_links(self):
        upgrade = self._handle().data["upgrade"]

        self.assertIn("/accounts/signup/", upgrade["register_url"])
        self.assertIn("/contact/", upgrade["contact_url"])
