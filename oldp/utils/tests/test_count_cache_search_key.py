"""The cached count of a search must be keyed on its facets and filters.

``str()`` of a Haystack query is only the query string. Selected facets are
applied with ``narrow()`` and are not part of it, so the count cache gave
``/search/?q=x`` and ``/search/?q=x&selected_facets=...`` the same total:
whichever was counted first. The total is shown on the page and decides the
number of pages.
"""

from django.core.cache import cache
from django.test import TestCase, override_settings
from haystack.query import SearchQuerySet

from oldp.apps.cases.models import Case
from oldp.apps.laws.models import Law
from oldp.utils.cached_count_paginator import (
    CachedCountPaginator,
    _count_cache_key,
)

LOCMEM = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "count-cache-search",
    }
}


class FakeSearchQuerySet:
    """A sliceable stand-in with a real Haystack query and a fixed count."""

    def __init__(self, sqs, count):
        self.query = sqs.query
        self._count = count
        self.count_calls = 0

    def count(self):
        self.count_calls += 1
        return self._count

    def __getitem__(self, key):
        return []


@override_settings(CACHES=LOCMEM)
class SearchCountCacheKeyTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.base = SearchQuerySet().auto_query("Vertrag")

    def test_narrow_queries_are_not_in_the_query_string(self):
        """Guard the premise: ``str()`` alone cannot tell the two apart."""
        narrowed = self.base.narrow('facet_model_name_exact:"Case"')

        self.assertEqual(str(narrowed.query), str(self.base.query))

    def test_key_differs_per_facet(self):
        keys = {
            _count_cache_key(self.base),
            _count_cache_key(self.base.narrow('facet_model_name_exact:"Case"')),
            _count_cache_key(self.base.narrow('facet_model_name_exact:"Law"')),
            _count_cache_key(
                self.base.narrow('facet_model_name_exact:"Case"').narrow(
                    'court_exact:"BGH"'
                )
            ),
        }

        self.assertEqual(len(keys), 4)

    def test_key_differs_per_model(self):
        self.assertNotEqual(
            _count_cache_key(self.base.models(Case)),
            _count_cache_key(self.base.models(Law)),
        )
        self.assertNotEqual(
            _count_cache_key(self.base), _count_cache_key(self.base.models(Case))
        )

    def test_key_is_stable(self):
        def build():
            return (
                SearchQuerySet()
                .auto_query("Vertrag")
                .narrow('court_exact:"BGH"')
                .narrow('facet_model_name_exact:"Case"')
                .models(Case)
            )

        other_order = (
            SearchQuerySet()
            .auto_query("Vertrag")
            .models(Case)
            .narrow('facet_model_name_exact:"Case"')
            .narrow('court_exact:"BGH"')
        )

        self.assertEqual(_count_cache_key(build()), _count_cache_key(build()))
        self.assertEqual(_count_cache_key(build()), _count_cache_key(other_order))

    def test_paging_and_sorting_share_the_count(self):
        """Offsets, highlighting and the sort order do not change the total."""
        self.assertEqual(
            _count_cache_key(self.base),
            _count_cache_key(self.base.order_by("-date").highlight()),
        )

    def test_paginator_keeps_the_totals_apart(self):
        everything = FakeSearchQuerySet(self.base, 127)
        laws_only = FakeSearchQuerySet(
            self.base.narrow('facet_model_name_exact:"Law"'), 10
        )

        self.assertEqual(CachedCountPaginator(everything, 10).count, 127)
        self.assertEqual(CachedCountPaginator(laws_only, 10).count, 10)
        # And each of them comes from the cache the second time.
        self.assertEqual(CachedCountPaginator(everything, 10).count, 127)
        self.assertEqual(CachedCountPaginator(laws_only, 10).count, 10)
        self.assertEqual((everything.count_calls, laws_only.count_calls), (1, 1))

    def test_orm_querysets_are_still_keyed_on_their_sql(self):
        self.assertNotEqual(
            _count_cache_key(Case.objects.filter(pk=1)),
            _count_cache_key(Case.objects.filter(pk=2)),
        )
        self.assertEqual(
            _count_cache_key(Case.objects.filter(pk=1)),
            _count_cache_key(Case.objects.filter(pk=1)),
        )
