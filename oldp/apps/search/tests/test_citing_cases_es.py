"""Tests for the Elasticsearch-backed citing-case helpers."""

from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from oldp.apps.cases.models import Case
from oldp.apps.search.mock_backend import MockElasticsearchBackend
from oldp.apps.search.utils import citing_cases_queryset_via_es, citing_cases_via_es

LOCMEM = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "citing-panel-tests",
    }
}


class CitingCasesQuerysetViaESTest(TestCase):
    fixtures = [
        "locations/countries.json",
        "locations/states.json",
        "locations/cities.json",
        "courts/courts.json",
        "cases/cases.json",
    ]

    def _call(self, pks, total, **kwargs):
        """Run the helper with ES id resolution stubbed.

        The full-document ``search`` path must not be used: it returns
        stored document bodies (``_source``), which for 10k citing cases
        is enough to trip Elasticsearch's circuit breaker.
        """
        with (
            patch.object(
                MockElasticsearchBackend,
                "search_ids",
                autospec=True,
                return_value=(pks, total),
            ) as search_ids,
            patch.object(
                MockElasticsearchBackend,
                "search",
                side_effect=AssertionError("full-document ES search used"),
            ),
        ):
            result = citing_cases_queryset_via_es("cited_cases", "99", **kwargs)
        return result, search_ids

    def test_resolves_ids_without_fetching_documents(self):
        (qs, total), search_ids = self._call(["3", "2", "1"], 3)

        # Case 2 is pending review and must not be surfaced.
        self.assertEqual(list(qs.values_list("pk", flat=True)), [1, 3])
        self.assertEqual(total, 3)

        _backend, query_string = search_ids.call_args.args
        self.assertIn("cited_cases", query_string)
        self.assertEqual(search_ids.call_args.kwargs["model_ct"], "cases.case")
        self.assertEqual(search_ids.call_args.kwargs["max_results"], 10000)
        self.assertEqual(search_ids.call_args.kwargs["sort_by"], ["-date"])

    def test_passes_order_and_cap_through(self):
        (qs, _total), search_ids = self._call(
            ["1", "3"], 2, max_results=50, order_by="date"
        )

        self.assertEqual(list(qs.values_list("pk", flat=True)), [3, 1])
        self.assertEqual(search_ids.call_args.kwargs["max_results"], 50)
        self.assertEqual(search_ids.call_args.kwargs["sort_by"], ["date"])

    def test_no_hits_returns_empty_queryset(self):
        (qs, total), _search_ids = self._call([], 0)

        self.assertFalse(qs.exists())
        self.assertEqual(total, 0)


@override_settings(CACHES=LOCMEM)
class CitingCasesPanelTest(TestCase):
    """``citing_cases_via_es`` backs the "Cited by" panel of every case and
    law page view, so it must stay at one id-only ES request and one lean
    SQL query, and reuse the ES answer.
    """

    fixtures = [
        "locations/countries.json",
        "locations/states.json",
        "locations/cities.json",
        "courts/courts.json",
        "cases/cases.json",
    ]

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def _patched(self, pks, total):
        return (
            patch.object(
                MockElasticsearchBackend,
                "search_ids",
                autospec=True,
                return_value=(pks, total),
            ),
            patch.object(
                MockElasticsearchBackend,
                "search",
                side_effect=AssertionError("full-document ES search used"),
            ),
        )

    def test_one_id_request_and_one_lean_query(self):
        ids_patch, search_patch = self._patched(["3", "2", "1"], 42)
        with ids_patch as search_ids, search_patch:
            with CaptureQueriesContext(connection) as queries:
                cases, total, error = citing_cases_via_es("cited_cases", "99")
                # What cases/table.html renders.
                for case in cases:
                    case.get_title()
                    case.court.name

        self.assertIsNone(error)
        self.assertEqual(total, 42)
        # ES order is kept; case 2 is pending review and is dropped.
        self.assertEqual([case.pk for case in cases], [3, 1])
        self.assertEqual(len(queries), 1)
        self.assertNotIn("`content`", queries[0]["sql"])
        self.assertNotIn('"content"', queries[0]["sql"])

        search_ids.assert_called_once()
        self.assertEqual(search_ids.call_args.kwargs["max_results"], 10)
        self.assertEqual(search_ids.call_args.kwargs["model_ct"], "cases.case")
        self.assertEqual(search_ids.call_args.kwargs["sort_by"], ["-date"])

    def test_second_call_reuses_the_search_answer(self):
        ids_patch, search_patch = self._patched(["3", "1"], 2)
        with ids_patch as search_ids, search_patch:
            first = citing_cases_via_es("cited_cases", "99")
            second = citing_cases_via_es("cited_cases", "99")
            citing_cases_via_es("cited_cases", "100")

        self.assertEqual([c.pk for c in first[0]], [c.pk for c in second[0]])
        self.assertEqual(second[1], 2)
        # One request for case 99 (second call cached), one for case 100.
        self.assertEqual(search_ids.call_count, 2)

    def test_cached_answer_cannot_show_a_case_rejected_later(self):
        ids_patch, search_patch = self._patched(["3", "1"], 2)
        with ids_patch, search_patch:
            citing_cases_via_es("cited_cases", "99")
            Case.objects.filter(pk=3).update(review_status="rejected")
            cases, _total, _error = citing_cases_via_es("cited_cases", "99")

        self.assertEqual([case.pk for case in cases], [1])

    def test_no_hits(self):
        ids_patch, search_patch = self._patched([], 0)
        with ids_patch, search_patch:
            with CaptureQueriesContext(connection) as queries:
                result = citing_cases_via_es("cited_laws", "bgb__823")

        self.assertEqual(result, ([], 0, None))
        self.assertEqual(len(queries), 0)

    def test_backend_error_is_not_cached(self):
        try:
            from elasticsearch.exceptions import ConnectionError as ESConnectionError
        except ImportError:
            self.skipTest("elasticsearch package not installed")

        with patch.object(
            MockElasticsearchBackend,
            "search_ids",
            side_effect=ESConnectionError("ES down"),
        ):
            cases, total, error = citing_cases_via_es("cited_cases", "99")
        self.assertEqual((cases, total), ([], None))
        self.assertIsNotNone(error)

        ids_patch, search_patch = self._patched(["1"], 1)
        with ids_patch, search_patch:
            cases, total, error = citing_cases_via_es("cited_cases", "99")
        self.assertEqual(([case.pk for case in cases], total, error), ([1], 1, None))
