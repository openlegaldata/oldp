"""``API_CITATIONS_REQUIRE_AUTH`` restricts the citation API to signed-in users."""

import os
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings

from oldp.apps.accounts.models import APIToken
from oldp.apps.cases.models import Case
from oldp.apps.laws.models import Law
from oldp.apps.references.permissions import citation_request_requires_login
from oldp.settings import BaseConfiguration

LOCMEM_CACHE = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "citation-api-auth-tests",
    }
}


@override_settings(CACHES=LOCMEM_CACHE, SITE_URL="https://example.org")
@mock.patch(
    "oldp.apps.search.utils.citing_cases_queryset_via_es",
    lambda field, token, **kwargs: (Case.objects.none(), 0),
)
class CitationApiAuthTestCase(TestCase):
    fixtures = [
        "locations/countries.json",
        "locations/states.json",
        "locations/cities.json",
        "courts/courts.json",
        "cases/cases.json",
        "laws/laws.json",
    ]

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("citer", "c@example.org", "pw")
        case = f"/api/cases/{Case.objects.filter(review_status='accepted').first().pk}/"
        law = f"/api/laws/{Law.objects.filter(review_status='accepted').first().pk}/"
        self.citation_urls = [
            f"{base}{action}/"
            for base in (case, law)
            for action in ("references", "citing_cases", "citing_laws")
        ] + ["/api/references/"]
        self.open_urls = [
            case,
            law,
            "/api/cases/",
            "/api/laws/",
            "/api/citations/validate/?citation=%C2%A7+823+BGB",
        ]

    def tearDown(self):
        cache.clear()

    def assert_status(self, urls, status, **headers):
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url, **headers).status_code, status)

    def test_open_to_anonymous_by_default(self):
        self.assert_status(self.citation_urls, 200)

    @override_settings(API_CITATIONS_REQUIRE_AUTH=True)
    def test_anonymous_is_asked_to_sign_in(self):
        for url in [*self.citation_urls, "/api/references/1/"]:
            with self.subTest(url=url):
                res = self.client.get(url)
                self.assertEqual(res.status_code, 401)
                body = res.json()
                self.assertEqual(body["code"], "citations_authentication_required")
                self.assertIn("The citation API is only available", body["message"])
                self.assertIn("https://example.org/accounts/signup/", body["message"])
                self.assertIn("Authorization: Token", body["message"])

    @override_settings(API_CITATIONS_REQUIRE_AUTH=True)
    def test_token_user_has_access(self):
        token = APIToken.objects.create(user=self.user, name="t")
        self.assert_status(
            self.citation_urls, 200, HTTP_AUTHORIZATION=f"Token {token.key}"
        )

    @override_settings(API_CITATIONS_REQUIRE_AUTH=True)
    def test_session_user_has_access(self):
        self.client.force_login(self.user)
        self.assert_status(self.citation_urls, 200)

    @override_settings(API_CITATIONS_REQUIRE_AUTH=True)
    def test_invalid_token_is_rejected(self):
        self.assert_status(self.citation_urls, 401, HTTP_AUTHORIZATION="Token nope")

    @override_settings(API_CITATIONS_REQUIRE_AUTH=True)
    def test_other_endpoints_stay_open(self):
        self.assert_status(self.open_urls, 200)

    @override_settings(API_SEARCH_REQUIRE_AUTH=True)
    def test_search_switch_does_not_restrict_citations(self):
        self.assert_status(self.citation_urls, 200)

    def test_cached_anonymous_result_is_not_served_once_restricted(self):
        """A result cached while the API was open must not leak afterwards."""
        self.assert_status(self.citation_urls, 200)
        with override_settings(API_CITATIONS_REQUIRE_AUTH=True):
            self.assert_status(self.citation_urls, 401)

    @override_settings(API_CITATIONS_REQUIRE_AUTH=True)
    def test_only_citation_actions_skip_the_cache(self):
        """The case and law detail pages keep their anonymous cache."""

        def bypassed(url):
            request = self.client.get(url).wsgi_request
            return citation_request_requires_login(request)

        for url in self.citation_urls[:-1]:
            with self.subTest(url=url):
                self.assertTrue(bypassed(url))
        for url in self.open_urls[:4]:
            with self.subTest(url=url):
                self.assertFalse(bypassed(url))

    def test_unrouted_request_skips_the_cache_only_when_restricted(self):
        request = RequestFactory().get("/api/cases/1/")
        self.assertFalse(citation_request_requires_login(request))
        with override_settings(API_CITATIONS_REQUIRE_AUTH=True):
            self.assertTrue(citation_request_requires_login(request))


class CitationApiAuthSettingTestCase(TestCase):
    def test_env_var(self):
        name = "DJANGO_API_CITATIONS_REQUIRE_AUTH"
        for env, expected in (({}, False), ({name: "True"}, True)):
            clean = {k: v for k, v in os.environ.items() if k != name}
            with (
                self.subTest(env=env),
                mock.patch.dict(os.environ, {**clean, **env}, clear=True),
            ):

                class Config(BaseConfiguration):
                    _DYNAMIC_SETTINGS_APPLIED = False

                Config.setup()
                self.assertIs(Config.API_CITATIONS_REQUIRE_AUTH, expected)
