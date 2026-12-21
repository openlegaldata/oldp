"""validate_citation must not build the large refex pattern per call."""

from unittest.mock import patch

from django.test import TestCase

from oldp.apps.laws.models import Law, LawBook
from oldp.apps.references.services import citation_lookup
from oldp.apps.references.services.citation_lookup import (
    _extract_law_citation,
    _parse_simple_law_reference,
    reset_law_extractor,
    validate_citation,
)


class LawReferenceParsingTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        for code, slug, section in (
            ("BGB", "bgb-speed", "§ 823"),
            ("GG", "gg-speed", "Art 14"),
            ("SGB 5", "sgb-5-speed", "§ 31"),
            ("AO 1977", "ao-speed", "§ 147"),
            ("DSGVO", "dsgvo-speed", "Art. 6"),
        ):
            book = LawBook.objects.create(
                code=code, title=code, slug=slug, latest=True, review_status="accepted"
            )
            Law.objects.create(
                book=book, section=section, slug=slug, review_status="accepted"
            )

    def setUp(self):
        reset_law_extractor()

    def test_common_shapes_are_parsed_without_refex(self):
        cases = {
            "§ 823 BGB": ("BGB", "823"),
            "§823 BGB": ("BGB", "823"),
            "§ 823 Abs. 1 BGB": ("BGB", "823"),
            "§ 823 Abs. 1 Satz 2 BGB": ("BGB", "823"),
            "§ 823 Abs. 1 S. 2 Nr. 3 des BGB": ("BGB", "823"),
            "Art. 14 GG": ("GG", "14"),
            "Artikel 14 Abs. 1 GG": ("GG", "14"),
            "Art. 6 Abs. 1 lit. f DSGVO": ("DSGVO", "6"),
            "§ 31 SGB V": ("SGB V", "31"),
            "§ 147 AO": ("AO", "147"),
            "§ 823 a BGB": ("BGB", "823a"),
        }
        with patch.object(citation_lookup, "_law_extractor") as extractor:
            for citation, expected in cases.items():
                with self.subTest(citation=citation):
                    self.assertEqual(tuple(_extract_law_citation(citation)), expected)
        extractor.assert_not_called()

    def test_unknown_book_or_unusual_shape_goes_to_refex(self):
        for citation in (
            "§ 823 XYZG",
            "§§ 823, 826 BGB",
            "§ 823 BGB in Verbindung mit § 249 BGB",
            "823 BGB",
        ):
            with self.subTest(citation=citation):
                self.assertIsNone(_parse_simple_law_reference(citation))

    def test_validate_gives_the_same_answers(self):
        for citation in ("§ 823 BGB", "Art. 14 GG", "§ 31 SGB V", "§ 147 AO"):
            with self.subTest(citation=citation):
                self.assertTrue(validate_citation(citation)["found"])
        self.assertFalse(validate_citation("§ 9999 BGB")["found"])
        self.assertFalse(validate_citation("§ 1 XYZG")["found"])

    def test_refex_extractor_is_built_once(self):
        from refex.engines.regex import RegexLawExtractor

        with patch.object(
            RegexLawExtractor,
            "__init__",
            autospec=True,
            side_effect=RegexLawExtractor.__init__,
        ) as init:
            first = _extract_law_citation("§§ 823, 826 BGB")
            second = _extract_law_citation("§§ 823, 826 BGB")
        self.assertEqual(init.call_count, 1)
        self.assertEqual((first.book, first.number), (second.book, second.number))

    def test_refex_extractor_is_rebuilt_when_a_book_is_added(self):
        first = citation_lookup._law_extractor()
        self.assertIs(citation_lookup._law_extractor(), first)
        LawBook.objects.create(
            code="Neu-VO", title="Neu", slug="neu-vo", review_status="accepted"
        )
        rebuilt = citation_lookup._law_extractor()
        self.assertIsNot(rebuilt, first)
        self.assertIn("Neu-VO", rebuilt.engines[0].law_book_codes)
