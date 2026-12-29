"""The content pages of a replica: cases, laws, courts and search.

A replica shows them to signed-in users only, never changes anything
through them, counts each page view against the team's budget and caches
nothing that one user could get from another (docs/replica.md, "Content
pages"). ``test_replica_routes`` walks every route for the first two rules;
this module looks at the pages themselves.
"""

import re

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from oldp.apps.accounts.models import APIToken
from oldp.apps.cases.filters import PlainCaseFilter
from oldp.apps.cases.models import Case
from oldp.apps.courts.filters import PlainCourtFilter
from oldp.apps.courts.models import Court
from oldp.apps.laws.models import Law, LawBook
from oldp.apps.usage import metering, teams
from oldp.apps.usage.models import UsageDaily
from oldp.apps.usage.tests.base import UsageTestMixin
from oldp.utils.cache_per_user import shared_cache_allowed
from oldp.utils.replica_pages import content_page, is_content_page
from oldp.utils.replica_testing import TEST_SITE_TITLE, replica_overrides

User = get_user_model()

URLCONF = "oldp.urls_replica"

FIXTURES = [
    "locations/countries.json",
    "locations/states.json",
    "locations/cities.json",
    "courts/courts.json",
    "laws/laws.json",
    "cases/cases.json",
]

# What only the website has: its scripts, its forms and its menus.
WEBSITE_ONLY = (
    "/contact/",
    "/accounts/signup/",
    "/accounts/profile/",
    "/annotation",
    "csrfmiddlewaretoken",
    "bootstrap",
    "jquery",
    "cdn.",
    "data-toggle",
    "Report an issue",
)


class ContentPageTestCase(UsageTestMixin, TestCase):
    """Fixtures, a signed-in browser and the URLs of one object of each kind."""

    fixtures = FIXTURES

    @classmethod
    def setUpTestData(cls):
        Case.objects.update(review_status="accepted")
        LawBook.objects.update(review_status="accepted")
        Law.objects.update(review_status="accepted")
        Court.objects.update(review_status="accepted")
        cls.case = Case.objects.select_related("court").first()
        cls.law = Law.objects.filter(book__latest=True).select_related("book").first()

    def setUp(self):
        super().setUp()
        self.user = self.make_user("reader@example.org")
        self.browser = Client()
        self.browser.force_login(self.user)

    def url(self, name, **kwargs):
        return reverse(name, urlconf=URLCONF, kwargs=kwargs or None)

    def pages(self) -> dict:
        """Name -> URL of every kind of content page."""
        case, law = self.case, self.law
        return {
            "cases": self.url("cases:index"),
            "case": self.url("cases:case", case_slug=case.slug),
            "laws": self.url("laws:index"),
            "laws by letter": self.url("laws:index_char", char=law.book.slug[0]),
            "law book": self.url("laws:book", book_slug=law.book.slug),
            "law": self.url("laws:law", book_slug=law.book.slug, law_slug=law.slug),
            "courts": self.url("courts:index"),
            "court": self.url("courts:detail", court_slug=case.court.slug),
            "search": self.url("haystack_search") + "?q=test",
        }

    def used(self, surface=UsageDaily.WEB) -> int:
        """Requests of the surface that were counted so far."""
        metering.flush()
        rows = UsageDaily.objects.filter(surface=surface)
        return sum(row.count for row in rows)


@override_settings(**replica_overrides(LANGUAGE_CODE="en"))
class PagesTests(ContentPageTestCase):
    def test_every_page_is_shown_in_the_replica_layout(self):
        for name, url in self.pages().items():
            html = self.browser.get(url).content.decode()
            with self.subTest(page=name):
                self.assertIn('<body class="replica">', html)
                self.assertIn(f"- {TEST_SITE_TITLE}</title>", html)
                self.assertIn('class="replica-sections"', html)
                self.assertIn('href="/accounts/api/tokens/"', html)
                for foreign in WEBSITE_ONLY:
                    self.assertNotIn(foreign, html)

    def test_pages_carry_no_script_but_the_layouts(self):
        for name, url in self.pages().items():
            html = self.browser.get(url).content.decode()
            with self.subTest(page=name):
                self.assertEqual(
                    re.findall(r"<script[^>]*>", html),
                    ['<script src="/static/js/replica.js">'],
                )

    def test_pages_have_no_form_that_writes(self):
        for name, url in self.pages().items():
            html = self.browser.get(url).content.decode()
            with self.subTest(page=name):
                for form in re.findall(r"<form[^>]*>", html):
                    self.assertNotIn("post", form.lower())

    def test_anonymous_visitor_is_sent_to_the_login_page(self):
        for name, url in self.pages().items():
            response = Client().get(url)
            with self.subTest(page=name):
                self.assertEqual(response.status_code, 302)
                self.assertTrue(
                    response["Location"].startswith("/accounts/login/?next=/"),
                    response["Location"],
                )
        self.assertEqual(self.used(), 0)

    def test_pages_answer_get_and_head_only(self):
        for name, url in self.pages().items():
            with self.subTest(page=name):
                self.assertEqual(self.browser.head(url).status_code, 200)
                for method in ("post", "put", "patch", "delete"):
                    response = getattr(self.browser, method)(url, {"title": "x"})
                    self.assertEqual(response.status_code, 405)

    def test_start_page_links_the_sections(self):
        html = self.browser.get("/").content.decode()

        self.assertIn('<body class="replica">', html)
        for name in ("cases:index", "laws:index", "courts:index"):
            self.assertIn(f'href="{self.url(name)}"', html)
        self.assertIn(f'action="{self.url("haystack_search")}"', html)
        self.assertIn('href="/accounts/api/tokens/"', html)

    def test_start_page_needs_a_login_too(self):
        response = Client().get("/")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/accounts/login/?next=/")

    def test_sections_are_offered_to_signed_in_users_only(self):
        html = Client().get("/accounts/login/").content.decode()

        self.assertNotIn("replica-sections", html)
        self.assertNotIn(self.url("cases:index"), html)

    def test_case_page_shows_the_decision_and_links_within_the_replica(self):
        html = self.browser.get(self.pages()["case"]).content.decode()

        self.assertIn(self.case.get_title(), html)
        self.assertIn(self.case.file_number, html)
        self.assertIn(self.case.court.name, html)
        self.assertIn(
            f'href="{self.url("courts:detail", court_slug=self.case.court.slug)}"',
            html,
        )
        self.assertIn(f"/api/cases/{self.case.pk}/", html)

    def test_case_page_does_not_name_where_the_text_came_from(self):
        Case.objects.filter(pk=self.case.pk).update(
            source_url="https://source.example/decision/4711",
            pdf_url="https://source.example/decision/4711.pdf",
        )

        html = self.browser.get(self.pages()["case"]).content.decode()

        self.assertNotIn("source.example", html)

    def test_numeric_case_urls_lead_to_the_page(self):
        target = self.pages()["case"]
        for url in (
            self.url("cases:case_by_id", case_id=self.case.pk),
            self.url("cases_short_url", pk=self.case.pk),
        ):
            with self.subTest(url=url):
                response = self.browser.get(url)
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response["Location"], target)

    def test_unknown_documents_are_not_found(self):
        for url in (
            self.url("cases:case", case_slug="no-such-case"),
            self.url("laws:book", book_slug="no-such-book"),
            self.url("courts:detail", court_slug="no-such-court"),
        ):
            with self.subTest(url=url):
                response = self.browser.get(url)
                self.assertEqual(response.status_code, 404)
                self.assertIn('<body class="replica">', response.content.decode())

    def test_law_page_shows_the_section_and_its_book(self):
        html = self.browser.get(self.pages()["law"]).content.decode()

        self.assertIn(self.law.book.title, html)
        self.assertIn(
            f'href="{self.url("laws:book", book_slug=self.law.book.slug)}"', html
        )
        self.assertIn(f"/api/laws/{self.law.pk}/", html)

    def test_court_page_lists_the_courts_cases(self):
        html = self.browser.get(self.pages()["court"]).content.decode()

        self.assertIn(self.case.court.name, html)
        self.assertIn(
            f'href="{self.url("cases:case", case_slug=self.case.slug)}"', html
        )


@override_settings(**replica_overrides(LANGUAGE_CODE="en"))
class FilterTests(ContentPageTestCase):
    def test_case_filters_are_plain_selects_and_date_inputs(self):
        html = self.browser.get(self.pages()["cases"]).content.decode()

        self.assertIn('<select name="court"', html)
        self.assertIn('<select name="court__state"', html)
        self.assertEqual(html.count('type="date"'), 2)
        self.assertIn('<option value="" selected>All</option>', html)
        self.assertIn(
            f'<option value="{self.case.court.pk}">{self.case.court.name}</option>',
            html,
        )
        # The website's widgets need scripts the replica layout has not.
        self.assertNotIn("autocomplete", html)
        self.assertNotIn("select2", html)

    def test_cases_are_filtered_by_court(self):
        other = Case.objects.exclude(court=self.case.court).first()
        self.assertIsNotNone(other)

        url = self.pages()["cases"] + f"?court={self.case.court.pk}"
        html = self.browser.get(url).content.decode()

        self.assertIn(self.url("cases:case", case_slug=self.case.slug), html)
        self.assertNotIn(self.url("cases:case", case_slug=other.slug), html)
        self.assertIn(f'<option value="{self.case.court.pk}" selected>', html)

    def test_plain_filters_filter_like_the_websites(self):
        from oldp.apps.cases.filters import CaseFilter
        from oldp.apps.courts.filters import CourtFilter

        cases = Case.get_queryset()
        data = {"court": str(self.case.court.pk)}
        self.assertEqual(
            sorted(PlainCaseFilter(data=data, queryset=cases).qs.values_list("pk")),
            sorted(CaseFilter(data=data, queryset=cases).qs.values_list("pk")),
        )
        courts = Court.objects.all()
        data = {"state": str(self.case.court.state_id)}
        self.assertEqual(
            sorted(PlainCourtFilter(data=data, queryset=courts).qs.values_list("pk")),
            sorted(CourtFilter(data=data, queryset=courts).qs.values_list("pk")),
        )

    def test_an_invalid_filter_value_is_no_error_page(self):
        for query in ("?court=not-a-number", "?date_after=tomorrow", "?o=nothing"):
            with self.subTest(query=query):
                response = self.browser.get(self.pages()["cases"] + query)
                self.assertEqual(response.status_code, 200)

    def test_court_filter_is_a_plain_select(self):
        html = self.browser.get(self.pages()["courts"]).content.decode()

        self.assertIn("<select name=", html)
        self.assertNotIn("autocomplete", html)


@override_settings(**replica_overrides(LANGUAGE_CODE="en"))
class BudgetTests(ContentPageTestCase):
    """Page views are requests of the team, like API requests."""

    def test_page_views_are_counted_as_web(self):
        for url in self.pages().values():
            self.assertEqual(self.browser.get(url).status_code, 200)

        self.assertEqual(self.used(), len(self.pages()))
        self.assertEqual(self.used(UsageDaily.API), 0)
        row = UsageDaily.objects.get(surface=UsageDaily.WEB)
        self.assertEqual(row.user, self.user)

    def test_start_and_account_pages_are_not_counted(self):
        for url in ("/", "/accounts/api/tokens/", "/pages/imprint/", "/theme.css"):
            self.assertEqual(self.browser.get(url).status_code, 200)

        self.assertEqual(self.used(), 0)

    def test_pages_and_api_share_the_monthly_quota(self):
        team = self.make_team(monthly_quota=2)
        teams.assign(self.user, team)
        api = APIClient()
        token = APIToken.objects.create(user=self.user, name="t")
        api.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")

        self.assertEqual(api.get("/api/courts/").status_code, 200)
        self.assertEqual(self.browser.get(self.pages()["cases"]).status_code, 200)
        refused = self.browser.get(self.pages()["case"])

        self.assertEqual(refused.status_code, 429)
        html = refused.content.decode()
        self.assertIn('<body class="replica">', html)
        self.assertIn("Too many requests", html)
        self.assertNotIn(self.case.get_title(), html)
        self.assertGreater(int(refused["Retry-After"]), 0)
        self.assertEqual(api.get("/api/courts/").status_code, 429)
        # The refused page view is not counted.
        self.assertEqual(metering.month_used(team), 2)

    def test_pages_and_api_share_the_hourly_rate(self):
        team = self.make_team(rate_limit_per_hour=2)
        teams.assign(self.user, team)

        first = self.browser.get(self.pages()["cases"])
        second = self.browser.get(self.pages()["laws"])
        third = self.browser.get(self.pages()["courts"])

        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertEqual(third.status_code, 429)
        self.assertIn("Retry-After", third)
        self.assertIn("Too many requests", third.content.decode())

    def test_member_of_a_suspended_team_gets_no_content(self):
        team = self.make_team()
        teams.assign(self.user, team)
        teams.set_active(team, False)

        response = self.browser.get(self.pages()["case"])

        self.assertEqual(response.status_code, 403)
        html = response.content.decode()
        self.assertIn("Not available", html)
        self.assertNotIn(self.case.get_title(), html)
        self.assertEqual(self.used(), 0)
        # The account pages stay reachable, to see why.
        self.assertEqual(self.browser.get("/accounts/api/tokens/").status_code, 200)

    def test_a_refused_page_still_offers_the_way_out(self):
        team = self.make_team(monthly_quota=0)
        teams.assign(self.user, team)
        teams.set_active(team, False)

        html = self.browser.get(self.pages()["cases"]).content.decode()

        self.assertIn('href="/accounts/logout/"', html)
        self.assertIn("mailto:", html)


@override_settings(**replica_overrides(LANGUAGE_CODE="en"))
class NoSharedCacheTests(ContentPageTestCase):
    """Nothing one user was shown is kept for the next request."""

    def test_a_page_is_not_served_from_another_users_cache(self):
        other = self.make_user("second@example.org")
        second = Client()
        second.force_login(other)
        for name, url in self.pages().items():
            first_html = self.browser.get(url).content.decode()
            second_html = second.get(url).content.decode()
            with self.subTest(page=name):
                self.assertIn("reader@example.org", first_html)
                self.assertIn("second@example.org", second_html)
                self.assertNotIn("reader@example.org", second_html)

    def test_a_signed_out_user_gets_nothing_from_a_cache(self):
        urls = self.pages()
        for url in urls.values():
            self.assertEqual(self.browser.get(url).status_code, 200)
        self.browser.logout()

        for name, url in urls.items():
            with self.subTest(page=name):
                self.assertEqual(self.browser.get(url).status_code, 302)

    def test_a_removed_case_is_gone_with_the_next_request(self):
        url = self.pages()["case"]
        listing = self.pages()["cases"] + f"?court={self.case.court.pk}"
        self.assertEqual(self.browser.get(url).status_code, 200)
        self.assertIn(url, self.browser.get(listing).content.decode())

        # What an import of a snapshot does with a case that left the export.
        Case.objects.filter(pk=self.case.pk).delete()

        self.assertEqual(self.browser.get(url).status_code, 404)
        self.assertNotIn(url, self.browser.get(listing).content.decode())

    def test_a_changed_case_is_shown_with_the_next_request(self):
        url = self.pages()["case"]
        self.assertEqual(self.browser.get(url).status_code, 200)

        Case.objects.filter(pk=self.case.pk).update(file_number="NEW 1/26")

        self.assertIn("NEW 1/26", self.browser.get(url).content.decode())

    def test_nothing_of_a_page_view_is_left_in_the_cache(self):
        cache.clear()
        for url in self.pages().values():
            self.browser.get(url)

        kept = [
            key
            for key in getattr(cache, "_cache", {})
            if any(
                part in key
                for part in (
                    "views.decorators.cache",
                    "case_data",
                    "facet",
                    "citing_panel",
                )
            )
        ]

        self.assertEqual(kept, [])

    def test_the_citing_panel_keeps_its_answer_only_when_allowed(self):
        from oldp.apps.search.utils import (
            CITING_PANEL_CACHE_PREFIX,
            citing_cases_via_es,
        )

        def kept():
            return [
                key
                for key in getattr(cache, "_cache", {})
                if CITING_PANEL_CACHE_PREFIX in key
            ]

        cache.clear()
        citing_cases_via_es("cited_cases", str(self.case.pk), use_cache=False)
        self.assertEqual(kept(), [])

        # The website's own page views do keep it.
        citing_cases_via_es("cited_cases", str(self.case.pk))
        self.assertEqual(len(kept()), 1)


class ContentPageWrapperTests(TestCase):
    def test_wrapper_marks_the_view_and_the_request(self):
        seen = {}

        def view(request):
            seen["shared"] = shared_cache_allowed(request)
            from django.http import HttpResponse

            return HttpResponse("ok")

        wrapped = content_page(view)

        self.assertTrue(is_content_page(wrapped))
        self.assertFalse(is_content_page(view))
        user = User.objects.create_user("reader", "reader@example.org", "pw")
        from django.test import RequestFactory

        request = RequestFactory().get("/case/")
        request.user = user
        self.assertEqual(wrapped(request).status_code, 200)
        self.assertEqual(seen, {"shared": False})

    def test_requests_of_the_website_may_use_shared_caches(self):
        from django.test import RequestFactory

        self.assertTrue(shared_cache_allowed(RequestFactory().get("/case/")))

    def test_website_keeps_its_own_pages(self):
        """Without replica mode nothing of the replica's templates is used."""
        html = Client().get("/case/").content.decode()

        self.assertNotIn('<body class="replica">', html)
        self.assertNotIn("replica-table", html)
