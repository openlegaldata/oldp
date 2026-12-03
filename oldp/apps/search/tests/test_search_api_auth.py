"""``API_SEARCH_REQUIRE_AUTH`` restricts the search API to signed-in users."""

from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.response import Response

from oldp.apps.accounts.models import APIToken

LOCMEM_CACHE = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "search-api-auth-tests",
    }
}
SEARCH_URLS = ("/api/cases/search/?text=test", "/api/laws/search/?text=test")


def _fake_list(self, request, *args, **kwargs):
    """Stand-in for the Elasticsearch-backed listing."""
    return Response({"count": 0, "results": []})


@override_settings(CACHES=LOCMEM_CACHE, SITE_URL="https://example.org")
@mock.patch("rest_framework.mixins.ListModelMixin.list", _fake_list)
class SearchApiAuthTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("searcher", "s@example.org", "pw")

    def tearDown(self):
        cache.clear()

    def test_open_to_anonymous_by_default(self):
        for url in SEARCH_URLS:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    @override_settings(API_SEARCH_REQUIRE_AUTH=True)
    def test_anonymous_is_asked_to_sign_in(self):
        for url in SEARCH_URLS:
            with self.subTest(url=url):
                res = self.client.get(url)
                self.assertEqual(res.status_code, 401)
                detail = res.json()
                self.assertEqual(detail["code"], "search_authentication_required")
                self.assertIn("signed-in users", detail["message"])
                self.assertIn("https://example.org/accounts/signup/", detail["message"])
                self.assertIn("Authorization: Token", detail["message"])

    @override_settings(API_SEARCH_REQUIRE_AUTH=True)
    def test_token_user_can_search(self):
        token = APIToken.objects.create(user=self.user, name="t")
        for url in SEARCH_URLS:
            with self.subTest(url=url):
                res = self.client.get(url, HTTP_AUTHORIZATION=f"Token {token.key}")
                self.assertEqual(res.status_code, 200)

    @override_settings(API_SEARCH_REQUIRE_AUTH=True)
    def test_session_user_can_search(self):
        self.client.force_login(self.user)
        for url in SEARCH_URLS:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    @override_settings(API_SEARCH_REQUIRE_AUTH=True)
    def test_invalid_token_is_rejected(self):
        res = self.client.get(SEARCH_URLS[0], HTTP_AUTHORIZATION="Token nope")
        self.assertEqual(res.status_code, 401)

    def test_cached_anonymous_result_is_not_served_once_restricted(self):
        """A result cached while search was open must not leak afterwards."""
        for url in SEARCH_URLS:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)
                with override_settings(API_SEARCH_REQUIRE_AUTH=True):
                    self.assertEqual(self.client.get(url).status_code, 401)

    @override_settings(API_SEARCH_REQUIRE_AUTH=True)
    def test_other_endpoints_stay_open(self):
        self.assertEqual(self.client.get("/api/").status_code, 200)
