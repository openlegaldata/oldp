"""Tests for ``citing_cases_queryset_via_es``: paging inside Elasticsearch."""

from unittest.mock import patch

from django.core.paginator import Paginator
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from oldp.apps.cases.models import Case
from oldp.apps.search.mock_backend import MockElasticsearchBackend
from oldp.apps.search.utils import CitingCases, citing_cases_queryset_via_es
from oldp.utils.cached_count_paginator import CachedCountPaginator


class CitingCasesQuerysetViaESTest(TestCase):
    fixtures = [
        "locations/countries.json",
        "locations/states.json",
        "locations/cities.json",
        "courts/courts.json",
        "cases/cases.json",
    ]

    def _stub(self, all_pks, total=None):
        """Stub ES id resolution with ``all_pks`` as the full, sorted hit list.

        The full-document ``search`` path must not be used: it returns
        stored document bodies (``_source``), which for 10k citing cases
        is enough to trip Elasticsearch's circuit breaker.
        """
        total = len(all_pks) if total is None else total

        def search_ids(
            _backend, _query_string, max_results, model_ct, offset=0, **_kwargs
        ):
            return all_pks[offset : offset + max_results], total

        return (
            patch.object(
                MockElasticsearchBackend,
                "search_ids",
                autospec=True,
                side_effect=search_ids,
            ),
            patch.object(
                MockElasticsearchBackend,
                "search",
                side_effect=AssertionError("full-document ES search used"),
            ),
        )

    def test_first_request_resolves_only_the_first_ids(self):
        ids_patch, search_patch = self._stub(["3", "2", "1"], total=12345)
        with ids_patch as search_ids, search_patch:
            cases, total = citing_cases_queryset_via_es("cited_cases", "99")

            self.assertIsInstance(cases, CitingCases)
            self.assertEqual(total, 12345)
            # Reachable hits are capped at the result window.
            self.assertEqual(len(cases), 10000)

            _backend, query_string = search_ids.call_args.args
            self.assertIn("cited_cases", query_string)
            self.assertEqual(search_ids.call_args.kwargs["model_ct"], "cases.case")
            self.assertEqual(search_ids.call_args.kwargs["max_results"], 50)
            self.assertEqual(search_ids.call_args.kwargs["offset"], 0)
            self.assertEqual(search_ids.call_args.kwargs["sort_by"], ["-date"])

            # Case 2 is pending review and must not be surfaced. ES order is kept.
            self.assertEqual([case.pk for case in cases[0:10]], [3, 1])
            # The first page came out of the first answer.
            self.assertEqual(search_ids.call_count, 1)

    def test_first_page_is_one_lean_query(self):
        ids_patch, search_patch = self._stub(["3", "1"])
        with ids_patch, search_patch:
            cases, _total = citing_cases_queryset_via_es("cited_cases", "99")
            with CaptureQueriesContext(connection) as queries:
                page = cases[0:10]
                for case in page:
                    case.court.name
                    case.file_number

        self.assertEqual(len(queries), 1)
        self.assertNotIn("content", queries[0]["sql"].split(" FROM ")[0])
        # Only the ids of the page are in the query, not every citing case.
        self.assertLess(len(queries[0]["sql"]), 5000)

    def test_later_page_asks_for_exactly_that_slice(self):
        all_pks = [str(n) for n in range(1000, 1200)]
        ids_patch, search_patch = self._stub(all_pks)
        with ids_patch as search_ids, search_patch:
            cases, total = citing_cases_queryset_via_es("cited_cases", "99")
            self.assertEqual((total, len(cases)), (200, 200))

            cases[100:110]

            self.assertEqual(search_ids.call_count, 2)
            self.assertEqual(search_ids.call_args.kwargs["offset"], 100)
            self.assertEqual(search_ids.call_args.kwargs["max_results"], 10)

    def test_passes_order_cap_and_prefetch_through(self):
        ids_patch, search_patch = self._stub(["1", "3"], total=80)
        with ids_patch as search_ids, search_patch:
            cases, total = citing_cases_queryset_via_es(
                "cited_cases", "99", max_results=50, order_by="date", prefetch=20
            )

            self.assertEqual([case.pk for case in cases[:20]], [1, 3])
        self.assertEqual((total, len(cases)), (80, 50))
        self.assertEqual(search_ids.call_args.kwargs["max_results"], 20)
        self.assertEqual(search_ids.call_args.kwargs["sort_by"], ["date"])

    def test_no_hits(self):
        ids_patch, search_patch = self._stub([])
        with ids_patch, search_patch:
            cases, total = citing_cases_queryset_via_es("cited_cases", "99")
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(cases[0:10], [])
                self.assertEqual(list(cases), [])

        self.assertEqual((total, len(cases), bool(cases)), (0, 0, False))
        self.assertEqual(len(queries), 0)

    def test_works_with_the_paginators(self):
        accepted = list(
            Case.objects.filter(review_status="accepted").values_list("pk", flat=True)
        )
        self.assertGreaterEqual(len(accepted), 2)
        ids_patch, search_patch = self._stub([str(pk) for pk in accepted])
        with ids_patch, search_patch:
            for paginator_class in (Paginator, CachedCountPaginator):
                with self.subTest(paginator=paginator_class.__name__):
                    cases, _total = citing_cases_queryset_via_es("cited_cases", "99")
                    paginator = paginator_class(cases, 1)

                    self.assertEqual(paginator.count, len(accepted))
                    self.assertEqual(
                        [case.pk for case in paginator.page(2).object_list],
                        [accepted[1]],
                    )

    def test_only_contiguous_slices(self):
        ids_patch, search_patch = self._stub(["3", "1"])
        with ids_patch, search_patch:
            cases, _total = citing_cases_queryset_via_es("cited_cases", "99")
            with self.assertRaises(TypeError):
                cases[0]
            with self.assertRaises(TypeError):
                cases[0:10:2]
