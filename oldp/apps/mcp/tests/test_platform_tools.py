"""Unit tests for platform-level MCP tools."""

from datetime import date, timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings

from oldp.apps.cases.models import Case
from oldp.apps.courts.models import Court
from oldp.apps.mcp.mcp import PlatformTools


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}}
)
class PlatformToolsTests(TestCase):
    """Tests for get_platform_info tool (cache disabled)."""

    fixtures = [
        "locations/countries.json",
        "locations/states.json",
        "locations/cities.json",
        "courts/courts.json",
    ]

    def setUp(self):
        self.tools = PlatformTools()

    def test_get_platform_info_returns_dict(self):
        result = self.tools.get_platform_info()
        self.assertIsInstance(result, dict)

    def test_get_platform_info_has_required_keys(self):
        result = self.tools.get_platform_info()
        self.assertIn("platform", result)
        self.assertIn("data_coverage", result)
        self.assertIn("available_tools", result)
        self.assertIn("disclaimer", result)

    def test_data_coverage_has_counts(self):
        result = self.tools.get_platform_info()
        coverage = result["data_coverage"]
        self.assertIn("total_cases", coverage)
        self.assertIn("total_courts", coverage)
        self.assertIn("total_law_books", coverage)
        self.assertIn("total_law_sections", coverage)
        self.assertIn("total_references", coverage)
        # Counts should be non-negative integers
        self.assertGreaterEqual(coverage["total_cases"], 0)
        self.assertGreaterEqual(coverage["total_courts"], 0)

    def test_case_date_range_excludes_future_dated(self):
        """Regression test.

        Production reported case_date_range.latest = 2029-11-13 (a
        date-extraction artefact). The advertised "latest" should
        reflect actual recent decisions, not bogus rows.
        """
        court = Court.objects.filter(review_status="accepted").first()
        if not court:
            self.skipTest("No court fixture")
        # A "real" recent case and a bogus future-dated one.
        recent = date.today() - timedelta(days=30)
        far_future = date.today() + timedelta(days=365 * 3)
        Case.objects.create(
            court=court,
            file_number="REC 001/24",
            date=recent,
            content="<p>recent</p>",
            slug="recent-test",
            review_status="accepted",
        )
        Case.objects.create(
            court=court,
            file_number="FUT 001/99",
            date=far_future,
            content="<p>bogus future</p>",
            slug="future-test",
            review_status="accepted",
        )

        result = self.tools.get_platform_info()
        latest = result["data_coverage"]["case_date_range"]["latest"]
        self.assertEqual(
            latest,
            str(recent),
            msg=(
                f"Expected case_date_range.latest == {recent}, got {latest}. "
                "Future-dated rows are leaking into the date range."
            ),
        )

    def test_available_tools_categories(self):
        result = self.tools.get_platform_info()
        tools = result["available_tools"]
        self.assertIn("discovery", tools)
        self.assertIn("search", tools)
        self.assertIn("retrieval", tools)
        self.assertIn("cross_references", tools)
        self.assertIn("statistics", tools)


class _FakeResult:
    def __init__(self, pk, **attrs):
        self.pk = str(pk)
        self.highlighted = attrs.pop("highlighted", [])
        for k, v in attrs.items():
            setattr(self, k, v)


class _FakeSQS:
    """Records the facet clamp and returns canned results per facet."""

    def __init__(self, by_facet, raise_exc=None):
        self._by_facet = by_facet
        self._raise = raise_exc
        self._results = []

    def auto_query(self, q):
        return self

    def narrow(self, query):
        # The model clamp now arrives as a filter-context narrow,
        # e.g. 'facet_model_name_exact:"Law"'. It selects the canned
        # result set for that facet.
        prefix = 'facet_model_name_exact:"'
        if query.startswith(prefix):
            facet = query[len(prefix) : -1]
            self._results = self._by_facet.get(facet, [])
        return self

    def filter(self, **kw):
        # Non-clamp filters (e.g. date__lte future-date guard) are no-ops.
        return self

    def __getitem__(self, s):
        if self._raise:
            raise self._raise
        return self._results[s]

    def count(self):
        return len(self._results)


class _FakeBuilder:
    def __init__(self, by_facet, raise_exc=None):
        self._by_facet = by_facet
        self._raise = raise_exc

    def filter_review_status(self, s):
        return self

    def apply_highlight(self):
        return self

    def build(self):
        return _FakeSQS(self._by_facet, self._raise)


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}}
)
class SearchLegalTests(TestCase):
    """Tests for the unified search_legal tool (laws + cases grouped)."""

    def setUp(self):
        self.tools = PlatformTools()
        self.by_facet = {
            "Law": [_FakeResult(10, title="§ 573 BGB", book_code="BGB", slug="573")],
            "Case": [
                _FakeResult(
                    20,
                    title="BGH VIII ZR 1/20",
                    slug="bgh-1",
                    date="2020-01-01",
                    court="BGH",
                    decision_type="Urteil",
                    highlighted=["…Eigenbedarf…"],
                )
            ],
        }

    def _patch(self, by_facet, raise_exc=None):
        return patch(
            "oldp.apps.search.api.SearchQueryBuilder",
            lambda: _FakeBuilder(by_facet, raise_exc),
        )

    def test_groups_laws_and_cases_by_type(self):
        with self._patch(self.by_facet):
            result = self.tools.search_legal(query="Eigenbedarf")
        self.assertEqual([law["type"] for law in result["laws"]], ["law"])
        self.assertEqual([c["type"] for c in result["cases"]], ["case"])
        self.assertEqual(result["laws"][0]["book_code"], "BGB")
        self.assertEqual(result["cases"][0]["id"], 20)
        self.assertEqual(result["total_laws"], 1)
        self.assertEqual(result["total_cases"], 1)

    def test_empty_yields_message(self):
        with self._patch({"Law": [], "Case": []}):
            result = self.tools.search_legal(query="zzzznotarealterm")
        self.assertEqual(result["laws"], [])
        self.assertEqual(result["cases"], [])
        self.assertIn("message", result)

    def test_limit_clamped(self):
        with self._patch(self.by_facet):
            result = self.tools.search_legal(query="x", limit=999)
        self.assertTrue(result["limit_clamped"])
        self.assertEqual(result["requested_limit"], 999)

    def test_timeout_is_retryable(self):
        from elasticsearch.exceptions import ConnectionTimeout

        exc = ConnectionTimeout("TIMEOUT", "read timed out", None)
        with self._patch(self.by_facet, raise_exc=exc):
            result = self.tools.search_legal(query="x")
        self.assertTrue(result["retryable"])


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "platform-info-cache-tests",
        }
    },
    MCP_PLATFORM_INFO_CACHE_TTL=60,
)
class PlatformInfoCachingTests(TestCase):
    """Verify ``get_platform_info`` caches its expensive aggregate queries."""

    fixtures = [
        "locations/countries.json",
        "locations/states.json",
        "locations/cities.json",
        "courts/courts.json",
    ]

    def setUp(self):
        cache.clear()
        self.tools = PlatformTools()

    def test_second_call_uses_cache(self):
        """The second invocation should hit the cache and skip DB aggregates."""
        with patch.object(
            PlatformTools,
            "_build_platform_info",
            wraps=PlatformTools._build_platform_info,
        ) as spy:
            first = self.tools.get_platform_info()
            second = self.tools.get_platform_info()

        self.assertEqual(first, second)
        self.assertEqual(spy.call_count, 1)

    def test_cache_lifetime_comes_from_setting(self):
        """The response counts as fresh for MCP_PLATFORM_INFO_CACHE_TTL seconds."""
        with patch("oldp.apps.mcp.mcp.get_or_refresh", return_value={}) as cached:
            self.tools.get_platform_info()

        cached.assert_called_once()
        self.assertEqual(cached.call_args.args[1], 60)

    def test_cache_returns_equivalent_payload(self):
        first = self.tools.get_platform_info()
        second = self.tools.get_platform_info()
        # Must be equal and include the same top-level keys in both calls.
        self.assertEqual(set(first.keys()), set(second.keys()))
        self.assertEqual(
            first["data_coverage"]["total_courts"],
            second["data_coverage"]["total_courts"],
        )
