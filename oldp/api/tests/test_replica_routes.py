"""Walk every route of a replica and check who may do what.

A replica serves public data to signed-in users and never changes content
(docs/replica.md). ``oldp.urls_replica`` wraps its API views to enforce that,
but a wrapper only protects the views somebody remembered to wrap. This test
does not trust that: it collects every route of the URLconf and asserts for
each one that

- a request without credentials gets no content (401/403, or a redirect to
  the login page), unless the route is on the short list of open routes;
  that holds for the content pages (cases, laws, courts, search) as for
  the API;
- a signed-in user gets an answer to a GET;
- a writing request is refused (401/403/405), also from a superuser with a
  token that may write everything, unless the route is on the list of routes
  that take a POST by design (login, password, tokens, OAuth, MCP).

A route that is added to the URLconf without a decision fails here.
"""

import re

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import (
    Resolver404,
    URLPattern,
    URLResolver,
    get_resolver,
    resolve,
    reverse,
)
from rest_framework.test import APIClient

from oldp.api.replica import is_read_only
from oldp.apps.accounts import replica_users
from oldp.apps.accounts.models import APIToken
from oldp.apps.cases.models import Case
from oldp.apps.courts.models import City, Country, Court, State
from oldp.apps.laws.models import Law, LawBook
from oldp.apps.mcp.oauth_views import DynamicClientRegistrationView
from oldp.apps.mcp.views import OLDPMCPView
from oldp.apps.references.models import Reference
from oldp.utils.replica_pages import is_content_page
from oldp.utils.replica_testing import TEST_SITE_TITLE, replica_overrides

User = get_user_model()

URLCONF = "oldp.urls_replica"

# Routes a request without credentials may read. Everything else must refuse
# it. Keep this list short and say why an entry is on it.
OPEN_TO_ANONYMOUS = {
    "account_login",
    "account_inactive",
    "account_reset_password",
    "account_reset_password_done",
    "account_reset_password_from_key",
    "account_reset_password_from_key_done",
    "markdown_page",  # imprint, privacy policy, terms
    "robots_txt",
    "theme_css",  # colours of the layout; the login page links it
    # OAuth discovery documents: an MCP client reads them before sign-in
    "oauth_protected_resource",
    "oauth_authorization_server",
    "mcp_oauth_protected_resource",
    "mcp_oauth_authorization_server",
    "oauth_protected_resource_rfc9728",
    "oauth_authorization_server_rfc9728",
}

# Routes that take a POST by design. None of them writes content: they change
# the caller's own session, password, tokens or OAuth grants, or carry an MCP
# message (which the MCP view authenticates itself).
ACCEPTS_POST = {
    "mcp_endpoint",
    "oauth_dcr",
    "oauth2_provider:authorize",
    "oauth2_provider:token",
    "oauth2_provider:revoke-token",
    "account_login",
    "account_logout",
    "account_change_password",
    "account_set_password",
    "account_reset_password",
    "account_reset_password_from_key",
    "account_api_token_create",
    "account_api_token_revoke",
}

# DRF views that are deliberately not wrapped with ``read_only``.
UNWRAPPED_API_VIEWS = {OLDPMCPView, DynamicClientRegistrationView}

# Routes that answer a GET with something other than 200 for a signed-in user.
GET_STATUS = {
    "api-version": {403},  # needs a permission of its own, see below
    "mcp_endpoint": {405},  # POST-only transport
    "oauth_dcr": {405},
    "oauth2_provider:token": {405},
    "oauth2_provider:revoke-token": {405},
    "oauth2_provider:authorize": {400},  # no client_id in the bare request
    "account_login": {302},  # already signed in
    # The numeric forms of a case URL lead to the page with the slug.
    "cases:case_by_id": {301},
    "cases_short_url": {301},
    "account_set_password": {302},  # has a password: sent to "change password"
    "account_reset_password_done": {200, 302},
    "account_inactive": {200, 302},
    # Staff only on every server. A replica receives the sources that the
    # website shows; sources marked private are replaced by a placeholder.
    "case-stats-by-source": {403},
}


# Query parameters without which a route answers 400.
GET_PARAMS = {
    "case-search-list": {"text": "test"},
    "law-search-list": {"text": "test"},
    "case-stats-by-court": {"state_slug": "baden-wurttemberg"},
    "haystack_search": {"q": "test"},
}

# Where the content pages live. Each route below one of these prefixes must
# be wrapped with ``oldp.utils.replica_pages.content_page``.
CONTENT_PAGE_PREFIXES = ("case/", "c/", "law/", "court/", "search/")


# Names of the site the code comes from. A replica shows its own.
FOREIGN_NAMES = re.compile(r"open\s*legal\s*data|openlegaldata|\boldp\b", re.I)


# A named parameter in a route's pattern: ``<int:pk>`` or ``(?P<pk>...)``.
ROUTE_PARAMETER = re.compile(r"<(?:\w+:)?(\w+)>")


def collect_routes(resolver=None, prefix="", namespace=""):
    """Yield ``(name, pattern_text, callback)`` for every route of the URLconf."""
    resolver = resolver or get_resolver(URLCONF)
    for entry in resolver.url_patterns:
        text = prefix + str(entry.pattern)
        if isinstance(entry, URLResolver):
            inner = entry.namespace or ""
            yield from collect_routes(
                entry, text, f"{namespace}{inner}:" if inner else namespace
            )
        elif isinstance(entry, URLPattern):
            yield f"{namespace}{entry.name}", text, entry.callback


@override_settings(**replica_overrides())
class ReplicaRouteWalkTests(TestCase):
    """Every route of ``oldp.urls_replica``, anonymous, signed in and writing."""

    fixtures = [
        "locations/countries.json",
        "locations/states.json",
        "locations/cities.json",
        "courts/courts.json",
        "laws/laws.json",
        "cases/cases.json",
    ]

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            "reader", "reader@example.com", "pass-word-1"
        )
        cls.superuser = User.objects.create_superuser(
            "root", "root@example.com", "pass-word-2"
        )
        # Tokens that may do everything, so that only the replica's own rule
        # stands between them and a write.
        cls.token = APIToken.objects.create(
            user=cls.user, name="t", scopes=["read", "write", "delete"]
        )
        cls.super_token = APIToken.objects.create(
            user=cls.superuser, name="s", scopes=["read", "write", "delete"]
        )
        Case.objects.update(review_status="accepted")
        LawBook.objects.update(review_status="accepted")
        Law.objects.update(review_status="accepted")
        Court.objects.update(review_status="accepted")
        cls.case = Case.objects.select_related("court").first()
        cls.reference = Reference.objects.create(to="§ 1 BGB", case=cls.case)
        cls.routes = sorted(collect_routes(), key=lambda route: route[1])

    def setUp(self):
        cache.clear()

    # -- helpers ---------------------------------------------------------

    def _pk_for(self, callback):
        """Primary key of an existing object for a detail route's view."""
        view_class = getattr(callback, "cls", None)
        queryset = getattr(view_class, "queryset", None)
        model = queryset.model if queryset is not None else None
        samples = {
            Case: Case.objects.first(),
            Law: Law.objects.first(),
            LawBook: LawBook.objects.first(),
            Court: Court.objects.first(),
            City: City.objects.first(),
            State: State.objects.first(),
            Country: Country.objects.first(),
            Reference: self.reference,
        }
        instance = samples.get(model)
        self.assertIsNotNone(instance, f"no sample object for {view_class}")
        return instance.pk

    def _url(self, name, callback):
        """A concrete URL for the route, with sample arguments filled in."""
        resolver = get_resolver(URLCONF)
        candidates = resolver.reverse_dict.getlist(callback)
        params = set()
        for possibility, _pattern, _defaults, _converters in candidates:
            for _result, names in possibility:
                params.update(names)
        # Routes of an included URLconf are not in the root's reverse dict.
        for route_name, text, _callback in self.routes:
            if route_name == name:
                params.update(ROUTE_PARAMETER.findall(text))
        kwargs = {}
        law = Law.objects.filter(book__latest=True).select_related("book").first()
        samples = {
            "case_slug": self.case.slug,
            "case_id": self.case.pk,
            "book_slug": law.book.slug,
            "law_slug": law.slug,
            "court_slug": self.case.court.slug,
            "char": law.book.slug[0],
        }
        kwargs.update({key: samples[key] for key in params if key in samples})
        if name == "cases_short_url":
            kwargs["pk"] = self.case.pk
        elif "pk" in params:
            kwargs["pk"] = self._pk_for(callback)
        if "format" in params:
            kwargs["format"] = ".json" if name == "schema-json" else "json"
        if "slug" in params:
            kwargs["slug"] = "imprint"
        if "token_id" in params:
            kwargs["token_id"] = self.token.pk
        if "uidb36" in params:
            kwargs.update(uidb36="1", key="not-a-valid-key")
        # Format-suffix variants of a route share its name; ask for the plain one.
        if name != "schema-json":
            kwargs.pop("format", None)
        return reverse(name, urlconf=URLCONF, kwargs=kwargs or None)

    def _api_client(self, token):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        return client

    def _is_html_route(self, url):
        return not url.startswith("/api/")

    # -- structure -------------------------------------------------------

    def test_routes_are_known(self):
        """Guard against the walk silently collecting nothing."""
        names = {name for name, _text, _callback in self.routes}
        for expected in (
            "case-list",
            "case-detail",
            "law-search-list",
            "api-whoami",
            "mcp_endpoint",
            "account_api_tokens",
            "markdown_page",
            "cases:index",
            "cases:case",
            "laws:law",
            "courts:detail",
            "haystack_search",
            "replica_home",
        ):
            self.assertIn(expected, names)
        self.assertGreater(len(self.routes), 70)

    def test_no_website_admin_or_write_only_routes(self):
        for path in (
            "/admin/",
            "/admin/login/",
            # Of the website's content routes a replica has the pages for
            # cases, laws, courts and search, and nothing else.
            "/case/stats/",
            "/case/stats/by_court/",
            "/court/state/bayern/",
            "/court/autocomplete/state/",
            "/search/autocomplete",
            "/sources/stats",
            "/contact/",
            "/accounts/signup/",
            "/accounts/profile/",
            "/accounts/profile/complete/",
            "/accounts/email/",
            "/accounts/api/",
            "/accounts/data-export/",
            "/accounts/delete/",
            "/accounts/3rdparty/",
            "/references/",
            "/api/users/",
            "/api/me/",
            "/api/me/cases/",
            "/api/token-auth/",
            "/api/annotation_labels/",
            "/api/case_annotations/",
            "/api/case_markers/",
            "/oauth/applications/",
            "/oauth/authorized_tokens/",
            "/oauth/introspect/",
            "/.well-known/mcp-registry-auth",
            "/.well-known/openai-apps-challenge",
            "/sitemap.xml",
        ):
            with self.subTest(path=path), self.assertRaises(Resolver404):
                resolve(path, urlconf=URLCONF)
            self.assertEqual(Client().get(path).status_code, 404, path)

    def test_every_api_view_is_wrapped(self):
        for name, text, callback in self.routes:
            view_class = getattr(callback, "cls", None)
            if view_class is None or not text.startswith(("api/", "mcp", "oauth/")):
                continue
            if view_class in UNWRAPPED_API_VIEWS:
                continue
            with self.subTest(route=name):
                from oldp.apps.accounts.permissions import ReplicaReadOnly

                wrapped = is_read_only(view_class)
                # The schema views are built by drf-yasg with the permission.
                declared = ReplicaReadOnly in getattr(
                    view_class, "permission_classes", ()
                )
                is_oauth = view_class.__module__.startswith("oauth2_provider")
                self.assertTrue(wrapped or declared or is_oauth, view_class)

    def test_every_content_page_is_wrapped(self):
        """Content pages need a login, are read-only and counted."""
        wrapped = 0
        for name, text, callback in self.routes:
            if not text.startswith(CONTENT_PAGE_PREFIXES):
                continue
            with self.subTest(route=name):
                self.assertTrue(is_content_page(callback), text)
            wrapped += 1
            self.assertNotIn(name, OPEN_TO_ANONYMOUS)
            self.assertNotIn(name, ACCEPTS_POST)
        self.assertGreaterEqual(wrapped, 10)

    def test_only_listed_pages_take_no_login(self):
        """Outside the API, a page is open only if it is on the list."""
        for name, text, callback in self.routes:
            if text.startswith(("api/", "mcp", "oauth/", ".well-known", "mcp/")):
                continue
            if name in OPEN_TO_ANONYMOUS:
                continue
            url = self._url(name, callback)
            response = Client().get(url)
            with self.subTest(route=name, url=url):
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response["Location"].startswith("/accounts/login/"))

    # -- anonymous -------------------------------------------------------

    def test_anonymous_requests_get_no_content(self):
        client = Client()
        for name, _text, callback in self.routes:
            url = self._url(name, callback)
            response = client.get(url)
            with self.subTest(route=name, url=url):
                if name in OPEN_TO_ANONYMOUS:
                    self.assertEqual(response.status_code, 200)
                    continue
                if response.status_code in (301, 302):
                    self.assertTrue(
                        response["Location"].startswith("/accounts/"),
                        response["Location"],
                    )
                    continue
                # 405: a POST-only endpoint, which shows nothing either.
                self.assertIn(response.status_code, (401, 403, 405))

    def test_anonymous_api_requests_are_told_how_to_sign_in(self):
        response = Client().get("/api/cases/")

        self.assertEqual(response.status_code, 401)
        body = response.json()
        self.assertEqual(body["code"], "authentication_required")
        detail = body["message"]
        self.assertIn("https://replica.example/accounts/login/", detail)
        self.assertIn("https://replica.example/accounts/api/tokens/", detail)
        self.assertNotIn("signup", detail)
        self.assertNotIn("free account", detail)

    def test_anonymous_writes_are_refused(self):
        client = APIClient()
        for name, _text, callback in self.routes:
            if name in ACCEPTS_POST:
                continue
            url = self._url(name, callback)
            for method in ("post", "put", "patch", "delete"):
                response = getattr(client, method)(url, {}, format="json")
                with self.subTest(route=name, method=method):
                    self.assertIn(response.status_code, (401, 403, 405))

    # -- signed in -------------------------------------------------------

    def test_signed_in_user_can_read_every_route(self):
        api = self._api_client(self.token)
        browser = Client()
        browser.force_login(self.user)
        for name, _text, callback in self.routes:
            url = self._url(name, callback)
            client = browser if self._is_html_route(url) else api
            if name == "account_logout":
                continue  # checked last: a GET would end the session
            response = client.get(url, GET_PARAMS.get(name))
            with self.subTest(route=name, url=url):
                self.assertIn(response.status_code, GET_STATUS.get(name, {200}))
        self.assertEqual(browser.get("/accounts/logout/").status_code, 200)

    def test_version_needs_its_own_permission(self):
        """Being signed in is not enough to learn which build a server runs."""
        url = reverse("api-version", urlconf=URLCONF)
        self.assertTrue(is_read_only(resolve(url, urlconf=URLCONF).func.cls))
        self.assertEqual(Client().get(url).status_code, 401)
        self.assertEqual(self._api_client(self.token).get(url).status_code, 403)

        monitor = User.objects.create_user("monitor", "monitor@example.com", "pw-3")
        replica_users.grant(monitor, "version")
        token = APIToken.objects.create(user=monitor, name="probe")
        response = self._api_client(token).get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("git_sha", response.json())
        self.assertEqual(self._api_client(self.super_token).get(url).status_code, 200)

        # Still read-only: the permission opens nothing but GET.
        self.assertIn(self._api_client(token).post(url, {}).status_code, (403, 405))

    def test_no_answer_names_another_site(self):
        """A replica runs under its own name, on every route.

        Bodies and headers of every answer, to a visitor and to a signed-in
        user, are searched for the names the code ships as defaults.
        """
        api = self._api_client(self.token)
        browser = Client()
        browser.force_login(self.user)
        titled = 0
        for name, _text, callback in self.routes:
            if name == "account_logout":
                continue
            url = self._url(name, callback)
            signed_in = browser if self._is_html_route(url) else api
            for who, client in (("anonymous", Client()), ("signed in", signed_in)):
                response = client.get(url, GET_PARAMS.get(name), follow=True)
                headers = "\n".join(f"{k}: {v}" for k, v in response.items())
                text = headers + "\n" + response.content.decode("utf-8", "replace")
                with self.subTest(route=name, url=url, who=who):
                    found = FOREIGN_NAMES.search(text)
                    self.assertIsNone(
                        found, found and text[max(0, found.start() - 150) :][:300]
                    )
                if "<html" in text:
                    titled += 1
                    with self.subTest(route=name, url=url, who=who, has="title"):
                        self.assertIn(TEST_SITE_TITLE, text)
        self.assertGreater(titled, 15)

    def test_cached_answers_never_reach_anonymous(self):
        """A signed-in user's answer must not be served from a cache later."""
        api = self._api_client(self.token)
        anonymous = Client()
        for name, _text, callback in self.routes:
            url = self._url(name, callback)
            if self._is_html_route(url) or name in OPEN_TO_ANONYMOUS:
                continue
            params = GET_PARAMS.get(name)
            first = api.get(url, params)
            again = api.get(url, params)
            response = anonymous.get(url, params)
            with self.subTest(route=name, url=url):
                self.assertEqual(first.status_code, again.status_code)
                self.assertEqual(response.status_code, 401)

    def test_writes_are_refused_even_for_a_superuser(self):
        before = (Case.objects.count(), Law.objects.count(), Court.objects.count())
        for token in (self.token, self.super_token):
            client = self._api_client(token)
            for name, _text, callback in self.routes:
                if name in ACCEPTS_POST:
                    continue
                url = self._url(name, callback)
                for method in ("post", "put", "patch", "delete"):
                    response = getattr(client, method)(
                        url, {"review_status": "pending"}, format="json"
                    )
                    with self.subTest(
                        route=name, method=method, user=token.user.username
                    ):
                        self.assertIn(response.status_code, (403, 405))
        after = (Case.objects.count(), Law.objects.count(), Court.objects.count())
        self.assertEqual(before, after)
        self.assertFalse(Case.objects.exclude(review_status="accepted").exists())

    def test_read_only_message(self):
        response = self._api_client(self.super_token).delete(
            f"/api/cases/{Case.objects.first().pk}/"
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.json(),
            {"message": "This server is read-only.", "code": "read_only"},
        )
        self.assertEqual(Case.objects.filter(pk=Case.objects.first().pk).count(), 1)

    def test_session_login_cannot_write_either(self):
        client = APIClient(enforce_csrf_checks=False)
        client.force_login(self.superuser)
        pk = Case.objects.first().pk

        response = client.patch(
            f"/api/cases/{pk}/", {"review_status": "pending"}, format="json"
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(Case.objects.get(pk=pk).review_status, "accepted")
