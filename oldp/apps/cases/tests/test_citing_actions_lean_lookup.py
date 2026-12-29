"""The citing actions must not load the decision text to resolve the case.

``/api/cases/<id>/citing_cases/`` and ``/citing_laws/`` need the source case
only for its id and the visibility check. Loading it with the detail fields
pulled ``content`` (up to megabytes) and joined the court on every call.
"""

from unittest import mock

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from oldp.apps.cases.models import Case

DUMMY_CACHE = {"default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}}


@override_settings(CACHES=DUMMY_CACHE, API_CITATIONS_REQUIRE_AUTH=False)
@mock.patch(
    "oldp.apps.search.utils.citing_cases_queryset_via_es",
    lambda field, token, **kwargs: ([], 0),
)
class CitingActionsLeanLookupTestCase(APITestCase):
    fixtures = [
        "locations/countries.json",
        "locations/states.json",
        "locations/cities.json",
        "courts/courts.json",
        "cases/cases.json",
    ]

    def _case_queries(self, action):
        case = Case.objects.filter(review_status="accepted").first()
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(f"/api/cases/{case.pk}/{action}/")
        self.assertEqual(response.status_code, 200, response.content)
        lookups = [
            q["sql"]
            for q in ctx.captured_queries
            if 'FROM "cases_case"' in q["sql"] or "FROM `cases_case`" in q["sql"]
        ]
        self.assertTrue(lookups)
        return lookups

    def test_citing_cases_and_citing_laws_skip_content_and_court(self):
        for action in ("citing_cases", "citing_laws", "references"):
            with self.subTest(action=action):
                for sql in self._case_queries(action):
                    selected = sql.split(" FROM ")[0]
                    self.assertNotIn("content", selected)
                    self.assertNotIn("courts_court", sql)

    def test_unknown_or_hidden_case_is_still_a_404(self):
        hidden = Case.objects.exclude(review_status="accepted").first()
        self.assertIsNotNone(hidden)

        for pk in (hidden.pk, 99999999):
            for action in ("citing_cases", "citing_laws"):
                response = self.client.get(f"/api/cases/{pk}/{action}/")
                self.assertEqual(response.status_code, 404)
