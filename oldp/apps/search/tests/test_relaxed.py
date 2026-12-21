"""Relaxed retry of a search that found nothing (oldp.apps.search.relaxed)."""

from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase, override_settings

from oldp.apps.cases.mcp import CaseTools
from oldp.apps.laws.mcp import LawTools
from oldp.apps.search.relaxed import (
    MINIMUM_SHOULD_MATCH,
    current_relaxed_text,
    relaxed_query_text,
    relaxed_text_query,
)
from oldp.apps.search.tests.test_search_backend import _make_backend
from oldp.utils.test_utils import ElasticsearchTestMixin, real_es_test


class RelaxedQueryTextTest(SimpleTestCase):
    def test_long_keyword_list(self):
        self.assertEqual(
            relaxed_query_text("Mietminderung Schimmel Wohnung Beweislast"),
            "Mietminderung Schimmel Wohnung Beweislast",
        )

    def test_stopwords_and_the_and_keyword_are_dropped(self):
        self.assertEqual(
            relaxed_query_text("Mietminderung AND Schimmel in der Wohnung"),
            "Mietminderung Schimmel Wohnung",
        )

    def test_phrase_is_searched_as_words(self):
        self.assertEqual(
            relaxed_query_text('"fristlose Kündigung" Zahlungsverzug'),
            "fristlose Kündigung Zahlungsverzug",
        )
        self.assertEqual(relaxed_query_text('"Treu Glauben"'), "Treu Glauben")

    def test_section_numbers_stay_whole(self):
        self.assertEqual(
            relaxed_query_text("§ 823 BGB Schadensersatz Verkehrsunfall"),
            "823 BGB Schadensersatz Verkehrsunfall",
        )

    def test_file_number_lookups_are_not_relaxed(self):
        for query in (
            "VI ZR 123/22",
            "BGH VI ZR 123/22 Schadensersatz",
            "2 C 63.11 Beamtenrecht Besoldung",
            '"1 BvR 276/17" Recht auf Vergessen',
        ):
            with self.subTest(query=query):
                self.assertIsNone(relaxed_query_text(query))

    def test_short_queries_are_not_relaxed(self):
        for query in ("", None, "Mietminderung", "Mietminderung Schimmel", '"Notwehr"'):
            with self.subTest(query=query):
                self.assertIsNone(relaxed_query_text(query))

    def test_search_syntax_is_not_rewritten(self):
        for query in (
            "Mietminderung Schimmel -Gewerbe",
            "title:Mietminderung Schimmel Wohnung",
            "Miet* Schimmel Wohnung",
            "Mietminderung OR Schimmel OR Wohnung",
            "Mietminderung NOT Schimmel Wohnung",
            "(Mietminderung Schimmel) Wohnung",
            'Mietminderung "Schimmel Wohnung',
        ):
            with self.subTest(query=query):
                self.assertIsNone(relaxed_query_text(query))

    def test_context_is_reset(self):
        self.assertIsNone(current_relaxed_text())
        with relaxed_text_query("a b c"):
            self.assertEqual(current_relaxed_text(), "a b c")
        self.assertIsNone(current_relaxed_text())


class RelaxedBackendQueryTest(SimpleTestCase):
    def setUp(self):
        index = MagicMock()
        index.document_field = "text"
        connection = MagicMock()
        connection.get_unified_index.return_value = index
        patcher = patch(
            "oldp.apps.search.search_backend.haystack.connections",
            {"default": connection},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _main_query(kwargs):
        query = kwargs["query"]
        if "bool" in query and "filter" in query["bool"]:
            return query["bool"]["must"]
        return query

    def test_strict_query_is_unchanged_outside_the_context(self):
        main = self._main_query(_make_backend().build_search_kwargs("(a b c)"))
        self.assertIn("should", main["bool"])
        self.assertNotIn("minimum_should_match", str(main))

    def test_relaxed_text_without_filters(self):
        with relaxed_text_query("a b c"):
            kwargs = _make_backend().build_search_kwargs("*:*")
        main = self._main_query(kwargs)
        self.assertEqual(
            main["bool"]["must"],
            [
                {
                    "match": {
                        "text": {
                            "query": "a b c",
                            "operator": "or",
                            "minimum_should_match": MINIMUM_SHOULD_MATCH,
                        }
                    }
                }
            ],
        )

    def test_relaxed_text_keeps_the_field_filters_required(self):
        with relaxed_text_query("a b c"):
            kwargs = _make_backend().build_search_kwargs('court_exact:("BGH")')
        must = self._main_query(kwargs)["bool"]["must"]
        self.assertEqual(len(must), 2)
        self.assertIn("match", must[0])
        self.assertEqual(must[1]["query_string"]["query"], 'court_exact:("BGH")')
        # The latest-revision filter is still applied around it.
        self.assertIn("filter", kwargs["query"]["bool"])


class _FakeHit:
    def __init__(self, pk):
        self.pk = str(pk)
        self.title = "t"
        self.book_code = "BGB"
        self.slug = "1"
        self.highlighted = ["<em>x</em>"]


class _FakeSearchQuerySet:
    """Finds nothing for a text query, one hit in a relaxed search."""

    def __init__(self, log):
        self.log = log
        self.has_text = False

    def auto_query(self, query):
        self.has_text = True
        return self

    def filter(self, **kwargs):
        return self

    def narrow(self, query):
        return self

    def _hits(self):
        self.log.append((self.has_text, current_relaxed_text()))
        return [_FakeHit(7)] if current_relaxed_text() and not self.has_text else []

    def __getitem__(self, key):
        return self._hits()

    def count(self):
        return len(self._hits())


class RelaxedSearchLawsTest(TestCase):
    def _search(self, query):
        log = []
        builder = MagicMock()
        builder.build.side_effect = lambda: _FakeSearchQuerySet(log)
        with patch("oldp.apps.search.api.SearchQueryBuilder", return_value=builder):
            return LawTools().search_laws(query=query), log

    def test_zero_hits_are_retried_relaxed(self):
        result, log = self._search("Mietminderung Schimmel Wohnung")
        self.assertEqual(result["total"], 1, msg=result)
        self.assertTrue(result["relaxed"])
        self.assertIn("most of", result["message"])
        self.assertEqual(log[0], (True, None))
        self.assertEqual(log[1], (False, "Mietminderung Schimmel Wohnung"))
        self.assertIsNone(current_relaxed_text())

    def test_short_query_is_not_retried(self):
        result, log = self._search("Mietminderung Schimmel")
        self.assertEqual(result["total"], 0)
        self.assertNotIn("relaxed", result)
        self.assertEqual(log, [(True, None)])


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "search-relaxed-tests",
        }
    },
)
class RelaxedSearchRealESTest(ElasticsearchTestMixin, TestCase):
    """The relaxed query against real Elasticsearch.

    Case 1 of the fixtures reads "In diesem Satz sind Zitate ...". The
    invented word occurs nowhere, so the strict search finds nothing.
    """

    fixtures = [
        "locations/countries.json",
        "locations/states.json",
        "locations/cities.json",
        "courts/courts.json",
        "laws/laws.json",
        "cases/cases.json",
    ]

    def setUp(self):
        super().setUp()
        self.index_fixtures()

    @real_es_test
    def test_cases_with_most_of_the_words_are_found(self):
        result = CaseTools().search_cases(query="Satz Zitate Quarkstrudelxyz")
        self.assertTrue(result.get("relaxed"), msg=result)
        self.assertGreaterEqual(result["total"], 1)
        self.assertTrue(all(r["file_number"] for r in result["results"]))

    @real_es_test
    def test_one_word_of_three_is_not_enough(self):
        result = CaseTools().search_cases(query="Satz Quarkstrudelxyz Zimtschneckexyz")
        self.assertEqual(result["total"], 0, msg=result)
        self.assertNotIn("relaxed", result)

    @real_es_test
    def test_filters_stay_required(self):
        result = CaseTools().search_cases(
            query="Satz Zitate Quarkstrudelxyz", court_code="NOSUCHCOURT"
        )
        self.assertEqual(result["total"], 0, msg=result)

    @real_es_test
    def test_a_strict_hit_is_not_relaxed(self):
        result = CaseTools().search_cases(query="Satz Zitate")
        self.assertGreaterEqual(result["total"], 1, msg=result)
        self.assertNotIn("relaxed", result)

    @real_es_test
    def test_laws_are_not_mixed_into_relaxed_case_results(self):
        result = LawTools().search_laws(query="Satz Zitate Quarkstrudelxyz")
        for entry in result["results"]:
            self.assertTrue(entry.get("book_code"), msg=entry)
