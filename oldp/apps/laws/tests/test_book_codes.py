"""Tests for resolving cited law book codes to stored ones."""

import datetime

from django.test import SimpleTestCase, TestCase

from oldp.apps.laws.book_codes import (
    BOOK_CODE_ALIASES,
    book_code_candidates,
    find_book,
    find_books,
    is_later_law,
)
from oldp.apps.laws.models import Law, LawBook
from oldp.apps.references.services.citation_graph import resolve_law_section
from oldp.apps.references.services.citation_lookup import validate_citation


class BookCodeCandidatesTestCase(SimpleTestCase):
    def test_cited_code_comes_first(self):
        self.assertEqual(book_code_candidates("BGB"), ["BGB"])

    def test_roman_sgb_number(self):
        self.assertEqual(book_code_candidates("SGB V"), ["SGB V", "SGB 5"])
        self.assertEqual(book_code_candidates("sgb xii"), ["sgb xii", "SGB 12"])

    def test_no_break_space(self):
        self.assertEqual(book_code_candidates("SGB\xa0V"), ["SGB V", "SGB 5"])

    def test_written_out_sgb_book(self):
        for name in ("Fünftes Buch Sozialgesetzbuch", "Sozialgesetzbuch Fünftes Buch"):
            self.assertIn("SGB 5", book_code_candidates(name))

    def test_alias(self):
        self.assertIn("BBauG", book_code_candidates("BauGB"))
        self.assertIn("UhVorschG", book_code_candidates("UVG"))

    def test_written_out_name(self):
        self.assertIn("MarkenG", book_code_candidates("Markengesetzes"))
        self.assertIn("BGB", book_code_candidates("Bürgerlichen Gesetzbuches"))
        self.assertIn("ZPO", book_code_candidates("Zivilprozeßordnung"))
        self.assertIn("Waffengesetz", book_code_candidates("Waffengesetzes"))

    def test_alias_keys_can_be_reached(self):
        for key, code in BOOK_CODE_ALIASES.items():
            self.assertIn(code, book_code_candidates(key))

    def test_egbgb_is_not_resolved(self):
        self.assertEqual(book_code_candidates("EGBGB"), ["EGBGB"])

    def test_is_later_law(self):
        date = datetime.date(2001, 5, 1)
        self.assertTrue(is_later_law("GKG 2004", "GKG", date))
        self.assertFalse(is_later_law("GKG 2004", "GKG 2004", date))
        self.assertFalse(is_later_law("GKG 2004", "GKG", None))
        self.assertFalse(is_later_law("AO 1977", "AO", date))
        self.assertFalse(is_later_law("BGB", "BGB", date))

    def test_sgb_ix_depends_on_the_citing_date(self):
        before = datetime.date(2017, 12, 31)
        after = datetime.date(2018, 1, 1)
        self.assertEqual(book_code_candidates("SGB IX", before)[-1], "SGB 9")
        self.assertEqual(book_code_candidates("SGB IX", after)[-1], "SGB 9 2018")
        self.assertEqual(book_code_candidates("SGB IX")[-1], "SGB 9 2018")

    def test_state_law_is_not_guessed(self):
        self.assertEqual(book_code_candidates("SchulG"), ["SchulG"])

    def test_empty(self):
        self.assertEqual(book_code_candidates(""), [])
        self.assertEqual(book_code_candidates(None), [])


class FindBookTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        def book(code, slug, year=2020, **kwargs):
            return LawBook.objects.create(
                code=code,
                title=code,
                slug=slug,
                revision_date=datetime.date(year, 1, 1),
                **kwargs,
            )

        cls.ao = book("AO 1977", "ao-1977")
        cls.sgb5 = book("SGB 5", "sgb-5")
        cls.bbaug = book("BBauG", "bbaug")
        book("UWG 1909", "uwg-1909", 1990)
        cls.uwg = book("UWG 2004", "uwg-2004", 2022)
        book("GKG 2004", "gkg-2004", review_status="pending")
        for parent, section in ((cls.ao, "§ 147"), (cls.sgb5, "§ 31")):
            Law.objects.create(
                book=parent,
                section=section,
                slug=section[2:],
                review_status="accepted",
            )

    def test_finds_stored_code(self):
        self.assertEqual(find_book("ao"), self.ao)
        self.assertEqual(find_book("SGB V"), self.sgb5)
        self.assertEqual(find_book("BauGB"), self.bbaug)

    def test_newest_year_wins(self):
        self.assertEqual(find_book("UWG"), self.uwg)

    def test_find_books_lists_every_match_once(self):
        self.assertEqual(
            [book.code for book in find_books("UWG")], ["UWG 2004", "UWG 1909"]
        )
        self.assertEqual([book.code for book in find_books("ao 1977")], ["AO 1977"])
        self.assertEqual(list(find_books("XYZ")), [])

    def test_no_law_from_after_the_citing_document(self):
        self.assertEqual(find_book("UWG", datetime.date(2010, 1, 1)), self.uwg)
        self.assertEqual(find_book("UWG", datetime.date(2001, 1, 1)).code, "UWG 1909")
        self.assertIsNone(find_book("UWG", datetime.date(1900, 1, 1)))

    def test_pending_or_unknown_book(self):
        self.assertIsNone(find_book("GKG"))
        self.assertIsNone(find_book("XYZ"))

    def test_lookups_accept_the_cited_code(self):
        self.assertTrue(validate_citation("§ 147 AO")["found"])
        self.assertTrue(validate_citation("§ 31 SGB V")["found"])
        self.assertIsNotNone(resolve_law_section("AO", "147")[0])
        self.assertEqual(resolve_law_section("XYZ", "147"), (None, []))
