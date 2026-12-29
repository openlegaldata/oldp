import datetime

from django.test import SimpleTestCase, TestCase

from oldp.apps.cases.file_numbers import (
    MAX_VARIANTS,
    cited_court,
    file_number_q,
    file_number_variants,
    is_court,
    split_court_prefix,
)
from oldp.apps.cases.mcp import CaseTools
from oldp.apps.cases.models import Case
from oldp.apps.courts.models import Country, Court, State
from oldp.apps.references.services.citation_lookup import validate_citation


class FileNumberVariantsTest(SimpleTestCase):
    def test_given_spelling_comes_first(self):
        self.assertEqual(file_number_variants("VI ZR 100/21")[0], "VI ZR 100/21")
        self.assertEqual(file_number_variants(" VI ZR  1/18, ")[0], "VI ZR 1/18")
        self.assertEqual(file_number_variants(""), [])
        self.assertEqual(file_number_variants(None), [])

    def test_dot_and_slash_before_the_year(self):
        self.assertIn("2 C 63/11", file_number_variants("2 C 63.11"))
        self.assertIn("2 C 63.11", file_number_variants("2 C 63/11"))
        self.assertIn("AN 13b D 24/1173", file_number_variants("AN 13b D 24.1173"))
        self.assertIn("S 12 AS 1234.19 ER", file_number_variants("S 12 AS 1234/19 ER"))

    def test_no_year_ending_no_variant(self):
        self.assertEqual(file_number_variants("VI ZR 100"), ["VI ZR 100"])

    def test_court_in_front(self):
        for text, number in [
            ("BGH X ZR 107/16", "X ZR 107/16"),
            ("BFH II B 37/21", "II B 37/21"),
            ("OLG Hamm, 1 U 5/20", "1 U 5/20"),
            ("VG Frankfurt (Oder) 5 K 12/20", "5 K 12/20"),
            ("LG Frankfurt am Main 2-03 O 1/20", "2-03 O 1/20"),
            ("BVerwG 2 C 63.11", "2 C 63/11"),
            ("Az.: 1 BvR 276/17", "1 BvR 276/17"),
            ("BGH, Urteil vom 12.03.2019 - VI ZR 1/18", "VI ZR 1/18"),
        ]:
            with self.subTest(text=text):
                self.assertIn(number, file_number_variants(text))

    def test_court_type_inside_the_number(self):
        """Berlin: "VG 2 K 242.23" is the number itself, with and without "VG"."""
        variants = file_number_variants("VG 2 K 242.23")
        self.assertEqual(variants[0], "VG 2 K 242.23")
        self.assertIn("VG 2 K 242/23", variants)
        self.assertIn("2 K 242/23", variants)
        self.assertEqual(split_court_prefix("VG 2 K 242.23"), (None, "VG 2 K 242.23"))

    def test_register_sign_is_not_a_court(self):
        """A court abbreviation alone, or before a word, is no court prefix."""
        self.assertEqual(cited_court("AR 5/20"), None)
        self.assertEqual(split_court_prefix("BGH"), (None, "BGH"))
        self.assertEqual(split_court_prefix("BGH Urteil"), (None, "BGH Urteil"))

    def test_cited_court(self):
        self.assertEqual(cited_court("BGH X ZR 107/16"), "BGH")
        self.assertEqual(cited_court("OLG Hamm, 1 U 5/20"), "OLG Hamm")
        self.assertIsNone(cited_court("X ZR 107/16"))

    def test_number_of_variants_is_bounded(self):
        text = "BGH, Urteil vom 12.03.2019 - VG 2 K 242.23"
        self.assertLessEqual(len(file_number_variants(text)), MAX_VARIANTS)


class FileNumberLookupTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        country = Country.objects.create(name="Testland", code="tl")
        state = State.objects.create(name="Teststaat", country=country, slug="tst")
        cls.bverwg = Court.objects.create(
            name="Bundesverwaltungsgericht",
            code="BVerwG",
            slug="bverwg-t",
            state=state,
        )
        cls.olg = Court.objects.create(
            name="Oberlandesgericht Hamm",
            code="OLGHAM",
            slug="olg-hamm-t",
            state=state,
            aliases="OLG Hamm\nOberlandesgericht Hamm",
        )

        def case(court, file_number, slug, **kwargs):
            return Case.objects.create(
                court=court,
                file_number=file_number,
                slug=slug,
                date=datetime.date(2020, 1, 1),
                content="<p>x</p>",
                review_status=kwargs.pop("review_status", "accepted"),
            )

        cls.slash = case(cls.bverwg, "2 C 63/11", "fn-slash")
        cls.dot = case(cls.bverwg, "6 C 12.14", "fn-dot")
        cls.same_at_olg = case(cls.olg, "1 U 5/20", "fn-olg")
        cls.same_at_bverwg = case(cls.bverwg, "1 U 5/20", "fn-other")
        case(cls.bverwg, "9 C 1/20", "fn-pending", review_status="pending")
        case(cls.bverwg, "12 C 63/11", "fn-longer")

    def test_query_matches_only_the_exact_spellings(self):
        found = Case.objects.filter(file_number_q(file_number_variants("2 C 63.11")))
        self.assertEqual(list(found), [self.slash])

    def test_validate_dot_for_stored_slash(self):
        result = validate_citation("2 C 63.11")
        self.assertTrue(result["found"], msg=result)
        self.assertEqual(result["matches"][0]["id"], self.slash.id)
        self.assertEqual(result["matched_as"], "2 C 63/11")

    def test_validate_slash_for_stored_dot(self):
        result = validate_citation("BVerwG 6 C 12/14")
        self.assertTrue(result["found"], msg=result)
        self.assertEqual(result["matched_as"], "6 C 12.14")

    def test_validate_exact_spelling_has_no_matched_as(self):
        result = validate_citation("2 c 63/11")
        self.assertTrue(result["found"])
        self.assertNotIn("matched_as", result)

    def test_validate_prefers_the_cited_court(self):
        result = validate_citation("OLG Hamm, 1 U 5/20")
        self.assertEqual([m["id"] for m in result["matches"]], [self.same_at_olg.id])
        both = validate_citation("1 U 5/20")
        self.assertEqual(len(both["matches"]), 2)

    def test_validate_keeps_matches_if_the_cited_court_has_none(self):
        result = validate_citation("BGH 2 C 63/11")
        self.assertTrue(result["found"])
        self.assertEqual(result["matches"][0]["id"], self.slash.id)

    def test_validate_not_found(self):
        for citation in ("2 C 63", "C 63/11", "9 C 1/20", "BGH X ZR 1/99"):
            with self.subTest(citation=citation):
                self.assertFalse(validate_citation(citation)["found"])

    def test_filter_cases_accepts_other_spellings(self):
        tools = CaseTools()
        for file_number in ("2 C 63.11", "BVerwG 2 C 63/11", "2 C 63/11"):
            with self.subTest(file_number=file_number):
                result = tools.filter_cases(file_number=file_number)
                self.assertEqual(
                    [c["id"] for c in result["results"]], [self.slash.id], msg=result
                )
        self.assertEqual(tools.filter_cases(file_number="2 C 63")["total"], 0)

    def test_is_court(self):
        self.assertTrue(is_court(self.olg, "OLG Hamm"))
        self.assertTrue(is_court(self.bverwg, "bverwg"))
        self.assertFalse(is_court(self.olg, "OLG Köln"))
        self.assertFalse(is_court(None, "BGH"))
