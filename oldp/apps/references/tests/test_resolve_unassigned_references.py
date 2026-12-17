"""Tests for the ``resolve_unassigned_references`` command."""

import datetime
from io import StringIO

from django.core.management import call_command
from django.test import TestCase, tag

from oldp.apps.cases.models import Case
from oldp.apps.courts.models import Country, Court, State
from oldp.apps.laws.models import Law, LawBook
from oldp.apps.references.citation_text import spacing_variants, unassigned_hash
from oldp.apps.references.models import (
    CaseReferenceMarker,
    Reference,
    ReferenceFromCase,
)

DATE = datetime.date(2022, 8, 9)
CITED = "Vgl. Urteil vom 9. August 2022 - "


@tag("commands")
class ResolveUnassignedReferencesTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        country, _ = Country.objects.get_or_create(
            code="DE", defaults={"name": "Germany"}
        )
        state, _ = State.objects.get_or_create(
            pk=1, defaults={"name": "Test", "country": country, "slug": "test"}
        )
        cls.courts = [
            Court.objects.create(
                name=f"Court {code}",
                slug=f"court-{code.lower()}",
                code=code,
                state=state,
                review_status="accepted",
            )
            for code in ("AAA", "BBB")
        ]
        book = LawBook.objects.create(
            code="SGB 5", title="SGB 5", slug="sgb-5", revision_date=DATE
        )
        cls.law = Law.objects.create(
            book=book, section="§ 31", slug="31", review_status="accepted"
        )

    def _case(self, file_number, court=0, date=DATE, **kwargs):
        kwargs.setdefault("review_status", "accepted")
        return Case.objects.create(
            court=self.courts[court],
            file_number=file_number,
            slug=f"{court}-{file_number}-{date}".replace(" ", "-").replace("/", "-"),
            date=date,
            **kwargs,
        )

    def _cite(self, before, text, refs=1):
        """A case that cites ``text`` after ``before``, all unassigned."""
        number = Case.objects.count() + 900
        case = self._case(f"{number} Z 1/23", content=f"<p>{before}{text}</p>")
        start = case.content.index(text)
        marker = CaseReferenceMarker.objects.create(
            referenced_by=case, text=text, start=start, end=start + len(text)
        )
        result = []
        for _ in range(refs):
            ref = Reference(to=text)
            ref.set_to_hash()
            ref.save()
            ReferenceFromCase.objects.create(marker=marker, reference=ref)
            result.append(ref)
        return case, result[0]

    def _run(self, **options):
        out = StringIO()
        call_command("resolve_unassigned_references", stdout=out, **options)
        return out.getvalue()

    def test_links_law_stored_under_another_code(self):
        _, ref = self._cite("Nach ", "§ 31 SGB V")
        old_hash = ref.to_hash
        self._run()
        ref.refresh_from_db()
        self.assertEqual(ref.law, self.law)
        self.assertEqual((ref.law_book_slug, ref.law_section_slug), ("sgb-5", "31"))
        self.assertEqual(old_hash, unassigned_hash("§ 31 SGB V"))
        self.assertNotEqual(ref.to_hash, old_hash)

    def test_links_case_by_file_number_and_date(self):
        target = self._case("VI ZR 1244/20")
        _, ref = self._cite(CITED, "VI\xa0ZR\xa01244/20")
        self._run()
        ref.refresh_from_db()
        self.assertEqual(ref.case, target)

    def test_other_date_stays_unassigned(self):
        self._case("VI ZR 1244/20", date=datetime.date(2022, 10, 13))
        _, ref = self._cite(CITED, "VI ZR 1244/20")
        self._run()
        ref.refresh_from_db()
        self.assertFalse(ref.is_assigned())

    def test_no_date_stays_unassigned(self):
        self._case("VI ZR 1244/20")
        _, ref = self._cite("im Verfahren ", "VI ZR 1244/20")
        self._run()
        ref.refresh_from_db()
        self.assertFalse(ref.is_assigned())

    def test_two_courts_on_the_same_day_stay_unassigned(self):
        self._case("1 K 10/20", court=0)
        self._case("1 K 10/20", court=1)
        _, ref = self._cite(CITED, "1 K 10/20")
        self._run()
        ref.refresh_from_db()
        self.assertFalse(ref.is_assigned())

    def test_own_file_number_is_not_linked(self):
        case, ref = self._cite(CITED, "VI ZR 1244/20")
        Case.objects.filter(pk=case.pk).update(file_number="VI ZR 1244/20", date=DATE)
        self._run()
        ref.refresh_from_db()
        self.assertFalse(ref.is_assigned())

    def test_unpublished_case_is_not_linked(self):
        self._case("VI ZR 1244/20", review_status="pending")
        _, ref = self._cite(CITED, "VI ZR 1244/20")
        self._run()
        ref.refresh_from_db()
        self.assertFalse(ref.is_assigned())

    def test_marker_that_parses_differently_is_skipped(self):
        _, ref = self._cite("Nach ", "§ 31 SGB V", refs=3)
        self.assertIn("3 skipped", self._run())
        ref.refresh_from_db()
        self.assertFalse(ref.is_assigned())

    def test_dry_run_writes_nothing(self):
        _, ref = self._cite("Nach ", "§ 31 SGB V")
        self.assertIn("1 linked to laws", self._run(dry_run=True))
        ref.refresh_from_db()
        self.assertFalse(ref.is_assigned())

    def test_imported_since_only_visits_cases_citing_the_import(self):
        long_ago = datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)
        LawBook.objects.update(created_date=long_ago)
        target = self._case("VI ZR 1244/20")
        _, case_ref = self._cite(CITED, "VI\xa0ZR 1244/20")
        _, law_ref = self._cite("Nach ", "§ 31 SGB V")

        self._run(imported_since=datetime.date(2021, 1, 1))

        case_ref.refresh_from_db()
        law_ref.refresh_from_db()
        self.assertEqual(case_ref.case, target)
        self.assertFalse(law_ref.is_assigned())

    def test_imported_since_finds_a_new_law_book(self):
        _, ref = self._cite("Nach ", "§ 35 BauGB")
        book = LawBook.objects.create(
            code="BBauG", title="Baugesetzbuch", slug="bbaug", revision_date=DATE
        )
        law = Law.objects.create(
            book=book, section="§ 35", slug="35", review_status="accepted"
        )
        self._run(imported_since=datetime.date(2021, 1, 1))
        ref.refresh_from_db()
        self.assertEqual(ref.law, law)

    def test_mark_updated(self):
        case, _ = self._cite("Nach ", "§ 31 SGB V")
        other, _ = self._cite("Nach ", "§ 999 SGB V")
        long_ago = datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)
        Case.objects.update(updated_date=long_ago)
        self._run(mark_updated=True)
        case.refresh_from_db()
        other.refresh_from_db()
        self.assertGreater(case.updated_date, long_ago)
        self.assertEqual(other.updated_date, long_ago)

    def test_spacing_variants(self):
        self.assertEqual(
            spacing_variants("1 K 2"), {"1 K 2", "1\xa0K 2", "1 K\xa02", "1\xa0K\xa02"}
        )
