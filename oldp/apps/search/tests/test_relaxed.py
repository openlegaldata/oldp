"""Opt-in ``match_mode="most"`` of the MCP search tools (oldp.apps.search.relaxed)."""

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


class MatchModeSearchLawsTest(TestCase):
    def _search(self, query, **kwargs):
        log = []
        builder = MagicMock()
        builder.build.side_effect = lambda: _FakeSearchQuerySet(log)
        with patch("oldp.apps.search.api.SearchQueryBuilder", return_value=builder):
            return LawTools().search_laws(query=query, **kwargs), log

    def test_default_is_strict_and_never_relaxed(self):
        result, log = self._search("Mietminderung Schimmel Wohnung")
        self.assertEqual(result["total"], 0)
        self.assertEqual(result["match_mode"], "all")
        self.assertEqual(log, [(True, None)])

    def test_zero_hits_carry_a_hint_to_match_mode_most(self):
        result, _ = self._search("Mietminderung Schimmel Wohnung")
        self.assertIn('match_mode="most"', result["message"])

    def test_no_hint_if_most_could_not_help(self):
        for query in ("Mietminderung Schimmel", "VI ZR 123/22", "Miet* Schimmel a"):
            with self.subTest(query=query):
                result, _ = self._search(query)
                self.assertNotIn("match_mode=", result["message"])

    def test_most_runs_one_relaxed_search(self):
        result, log = self._search("Mietminderung Schimmel Wohnung", match_mode="most")
        self.assertEqual(result["total"], 1, msg=result)
        self.assertEqual(result["match_mode"], "most")
        self.assertNotIn("match_mode_note", result)
        # No strict search first, and the count comes from the same search.
        self.assertEqual(
            {entry for entry in log}, {(False, "Mietminderung Schimmel Wohnung")}
        )
        self.assertIsNone(current_relaxed_text())

    def test_most_falls_back_to_strict_and_says_so(self):
        result, log = self._search("Mietminderung Schimmel", match_mode="most")
        self.assertEqual(result["match_mode"], "all")
        self.assertIn("was not applied", result["match_mode_note"])
        self.assertEqual(log, [(True, None)])

    def test_unknown_match_mode_is_an_error(self):
        result, log = self._search("Mietminderung", match_mode="any")
        self.assertIn("Invalid match_mode", result["error"])
        self.assertEqual(log, [])
        self.assertIn(
            "Invalid match_mode", CaseTools().search_cases("x", match_mode="")["error"]
        )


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

    QUERY = "Satz Zitate Quarkstrudelxyz"

    @real_es_test
    def test_default_stays_strict(self):
        result = CaseTools().search_cases(query=self.QUERY)
        self.assertEqual(result["total"], 0, msg=result)
        self.assertEqual(result["match_mode"], "all")
        self.assertIn('match_mode="most"', result["message"])

    @real_es_test
    def test_most_finds_cases_with_most_of_the_words(self):
        result = CaseTools().search_cases(query=self.QUERY, match_mode="most")
        self.assertEqual(result["match_mode"], "most", msg=result)
        self.assertGreaterEqual(result["total"], 1)
        self.assertTrue(all(r["file_number"] for r in result["results"]))

    @real_es_test
    def test_one_word_of_three_is_not_enough(self):
        result = CaseTools().search_cases(
            query="Satz Quarkstrudelxyz Zimtschneckexyz", match_mode="most"
        )
        self.assertEqual(result["total"], 0, msg=result)

    @real_es_test
    def test_filters_stay_required(self):
        result = CaseTools().search_cases(
            query=self.QUERY, court_code="NOSUCHCOURT", match_mode="most"
        )
        self.assertEqual(result["total"], 0, msg=result)

    @real_es_test
    def test_most_also_returns_documents_with_all_words(self):
        strict = CaseTools().search_cases(query="Satz Zitate")
        most = CaseTools().search_cases(
            query="Satz Zitate Quarkstrudelxyz", match_mode="most"
        )
        self.assertGreaterEqual(strict["total"], 1, msg=strict)
        self.assertTrue(
            {r["id"] for r in strict["results"]} & {r["id"] for r in most["results"]}
        )

    @real_es_test
    def test_laws_are_not_mixed_with_cases(self):
        result = LawTools().search_laws(query=self.QUERY, match_mode="most")
        for entry in result["results"]:
            self.assertTrue(entry.get("book_code"), msg=entry)

    @real_es_test
    def test_web_and_rest_search_stay_strict(self):
        """Only the MCP tools can ask for "most"; the other surfaces cannot."""
        from django.urls import reverse

        web = self.client.get(reverse("haystack_search"), {"q": self.QUERY})
        self.assertEqual(web.status_code, 200)
        self.assertEqual(len(web.context["object_list"]), 0)
        rest = self.client.get("/api/cases/search/", {"text": self.QUERY})
        self.assertEqual(rest.status_code, 200, msg=rest.content[:300])
        self.assertEqual(rest.json()["results"], [])
