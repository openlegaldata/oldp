import datetime

from django.test import TestCase, TransactionTestCase, tag
from refex.citations import LawCitation, Span

from oldp.apps.cases.models import Case
from oldp.apps.cases.processing.processing_steps.extract_refs import (
    ProcessingStep as ExtractRefsStep,
)
from oldp.apps.laws.models import Law, LawBook
from oldp.apps.processing.errors import ProcessingError
from oldp.apps.references.models import Reference
from oldp.apps.references.processing.processing_steps.extract_refs import (
    BaseExtractRefs,
)


@tag("processing")
class ExtractReferencesTestCase(TransactionTestCase):
    """./manage.py dumpdata references --output refs.json"""

    fixtures = [
        "courts/default.json",
        "cases/case_with_references.json",
        "laws/empty_bgb.json",
    ]

    def test_extract_law_refs_from_case(self):
        case = Case.objects.get(pk=1888)

        # law_book_codes left unset — the extractor uses the bundled
        # legal-reference-extraction code list (~1947 codes + unit hints).
        step = ExtractRefsStep(
            law_refs=True,
            case_refs=False,
            assign_refs=True,
        )

        processed = step.process(case)

        # Counts updated for legal-reference-extraction 0.5.0, which adds
        # `Art.` / Grundgesetz citation patterns (CHANGELOG Stream E).
        # The fixture now yields 5 additional Art. GG markers for 3 new
        # target groups (GG/2, GG/14, GG/34) compared to v0.4.x.
        # 0.5.3 (D6/D7 recall fixes) additionally recovers one `§ 91 ZPO`
        # citation the 0.5.2 regex missed (33 -> 34; new ZPO/91 group).
        # 0.5.5 recovers one more (34 -> 35). The `multi` span used to run past
        # its own book code, so this fixture produced a marker reading
        # `§§ 1, 2 Abs. 2, 3, 700 Abs. 1 Nr. 1 BGB nach §` -- swallowing the
        # start of the `§ 2 BGB` citation that follows it. With the span bounded
        # the marker ends at `BGB` and the swallowed cite surfaces as its own
        # marker (`§ 2 BGB` goes x1 -> x2). The extra reference is a recovery,
        # not a duplicate.
        self.assertEqual(35, len(processed.get_references()))

        groups = processed.get_grouped_references()

        # +1 vs 0.5.2: the recovered `§ 91 ZPO` is a new target (distinct
        # `to_hash` from the existing ZPO §§708/709/711), so it adds a group.
        self.assertEqual(17, len(groups))


@tag("processing")
class ExtractTableReferencesTestCase(TransactionTestCase):
    """Pin extraction of citations inside HTML tables.

    Production case 183007 surfaces references inside ``<table>``
    structures (one citation per ``<td>``). Pre-migration the legacy
    ``RefExtractor`` ran on the raw HTML as plain text and its naïve
    tokenisation didn't reach into table cells, so extraction yielded
    zero markers for these decisions.

    Post-migration ``CitationExtractor`` with ``fmt="html"`` lets refex
    normalise block-level structure (``<tr>`` is in the block-tag set)
    and the citations surface. This test pins both: (a) extraction
    finds the table-bound cites, and (b) the marker offsets point back
    into the original HTML correctly — i.e. ``map_span_to_raw`` is
    being applied. The slicing canary at the bottom is the load-bearing
    assertion: if anyone forgets to translate spans, the marker would
    point inside an HTML tag and ``insert_markers`` would emit broken
    markup on the case-detail view.
    """

    fixtures = [
        "courts/default.json",
        "cases/case_with_table_references.json",
        "laws/empty_bgb.json",
    ]

    def test_extracts_citations_inside_table_cells(self):
        case = Case.objects.get(pk=183007)
        step = ExtractRefsStep(law_refs=True, case_refs=False, assign_refs=False)

        processed = step.process(case)
        markers = list(processed.get_reference_markers())
        marker_texts = sorted(m.text for m in markers)

        # Bare-minimum guard: the regression that motivated the
        # migration is "table-shape decisions yielded zero markers".
        self.assertGreater(
            len(markers),
            0,
            "Table-formatted citations did not surface — refex's HTML "
            "normalizer is no longer descending into <tr>/<td>, or "
            "fmt='html' is not being passed through.",
        )

        # Specific BGB sections that live inside <td> cells.
        for expected in ("§ 823 BGB", "§ 826 BGB", "§ 280 BGB"):
            self.assertIn(
                expected,
                marker_texts,
                f"Expected table-cell cite {expected!r}; got {marker_texts}",
            )

        # Inline cite outside the table — sanity check that the table
        # path didn't displace the regular flow.
        self.assertIn("§ 249 BGB", marker_texts)

        # Slicing canary — proves map_span_to_raw is being applied.
        # If marker offsets were left in normalized-text coordinates,
        # this slice would land inside an HTML tag and produce broken
        # output when insert_markers wraps it for the case-detail view.
        for marker in markers:
            self.assertEqual(
                case.content[marker.start : marker.end],
                marker.text,
                f"Marker offsets out of sync with raw content: "
                f"content[{marker.start}:{marker.end}]="
                f"{case.content[marker.start : marker.end]!r} "
                f"≠ marker.text={marker.text!r}. "
                "Most likely map_span_to_raw is not being applied "
                "before persisting the marker.",
            )


@tag("processing")
class AssignLawRefTestCase(TestCase):
    """Direct unit tests for ``BaseExtractRefs.assign_law_ref``.

    The legacy assignment used a bare ``str.lower`` / ``replace(' ', '')``
    normalization that silently failed for non-ASCII codes
    (``ÄApprO 2002`` ≠ ``aappro-2002``) and for Grundgesetz Articles
    (refex emits ``number="1"`` for ``Art. 1 GG`` but the stored
    ``Law.slug`` is ``"artikel-1"``). It also missed the
    ``book__latest=True`` filter, so multiple revisions of one book
    matched the same ``(slug, slug)`` and ``.first()`` returned a
    non-deterministic stale revision.

    These tests pin the corrected behaviour: Django ``slugify``,
    unit-aware section slug, latest-revision filter, with a bare-slug
    fallback for Articles whose stored slug skips the ``"artikel-"``
    prefix.
    """

    def setUp(self):
        # Resolver borrows BaseExtractRefs directly; no engines needed.
        class _Resolver(BaseExtractRefs):
            pass

        self.resolver = _Resolver()

    def _make_book(self, *, code, slug, latest=True, revision_date):
        return LawBook.objects.create(
            code=code,
            title=code,
            slug=slug,
            latest=latest,
            revision_date=revision_date,
        )

    def _make_law(self, *, book, section, slug):
        return Law.objects.create(
            book=book,
            section=section,
            slug=slug,
            content="",
            title="",
        )

    def test_resolves_paragraph_citation(self):
        book = self._make_book(code="BGB", slug="bgb", revision_date="2024-01-01")
        law = self._make_law(book=book, section="§ 823", slug="823")

        citation = LawCitation(
            span=Span(0, 9, "§ 823 BGB"),
            book="BGB",
            number="823",
            unit="paragraph",
        )
        ref = self.resolver.assign_law_ref(citation, Reference(to="§ 823 BGB"))

        self.assertEqual(ref.law_id, law.id)

    def test_resolves_grundgesetz_article(self):
        """Article cite ``unit="article"`` must build slug ``artikel-N``."""
        book = self._make_book(code="GG", slug="gg", revision_date="2024-01-01")
        law = self._make_law(book=book, section="Artikel 1", slug="artikel-1")

        citation = LawCitation(
            span=Span(0, 8, "Art. 1 GG"),
            book="GG",
            number="1",
            unit="article",
        )
        ref = self.resolver.assign_law_ref(citation, Reference(to="Art. 1 GG"))

        self.assertEqual(ref.law_id, law.id)

    def test_resolves_non_ascii_book_code(self):
        """``ÄApprO 2002`` slugifies to ``aappro-2002``."""
        book = self._make_book(
            code="ÄApprO 2002", slug="aappro-2002", revision_date="2024-01-01"
        )
        law = self._make_law(book=book, section="§ 35", slug="35")

        citation = LawCitation(
            span=Span(0, 14, "§ 35 ÄApprO 2002"),
            book="ÄApprO 2002",
            number="35",
            unit="paragraph",
        )
        ref = self.resolver.assign_law_ref(citation, Reference(to="§ 35 ÄApprO 2002"))

        self.assertEqual(ref.law_id, law.id)

    def test_prefers_latest_revision(self):
        """Two revisions, both with a Law/823: only the latest must match."""
        old_book = self._make_book(
            code="BGB", slug="bgb", latest=False, revision_date="2010-01-01"
        )
        new_book = self._make_book(
            code="BGB", slug="bgb", latest=True, revision_date="2024-01-01"
        )
        self._make_law(book=old_book, section="§ 823", slug="823")
        new_law = self._make_law(book=new_book, section="§ 823", slug="823")

        citation = LawCitation(
            span=Span(0, 9, "§ 823 BGB"),
            book="BGB",
            number="823",
            unit="paragraph",
        )
        ref = self.resolver.assign_law_ref(citation, Reference(to="§ 823 BGB"))

        self.assertEqual(
            ref.law_id,
            new_law.id,
            "Resolver returned a non-latest revision; book__latest=True "
            "filter is missing or being dropped.",
        )

    def test_article_falls_back_to_bare_slug(self):
        """Refex labels a cite ``article`` but the row stores its slug bare."""
        book = self._make_book(code="GG", slug="gg", revision_date="2024-01-01")
        # Stored slug "1" rather than "artikel-1" — fixture inconsistency.
        law = self._make_law(book=book, section="Artikel 1", slug="1")

        citation = LawCitation(
            span=Span(0, 8, "Art. 1 GG"),
            book="GG",
            number="1",
            unit="article",
        )
        ref = self.resolver.assign_law_ref(citation, Reference(to="Art. 1 GG"))

        self.assertEqual(ref.law_id, law.id)

    def test_article_falls_back_to_art_prefix(self):
        """``unit="article"`` citations must also resolve to ``"art-N"`` slugs.

        The EUR-Lex provider in oldp-ingestor stamps section labels as
        ``"Art. N"`` (slugified to ``"art-N"``), which is neither the
        Grundgesetz convention (``"artikel-N"``) nor the bare-number form
        the existing fallback recognises. Without this third variant
        every cite of a EUR-Lex-sourced book (DSGVO, DSA, DMA, …) would
        fail to assign at extraction time and pile up as unresolved
        ``Reference`` rows.
        """
        book = self._make_book(code="DSGVO", slug="dsgvo", revision_date="2016-04-27")
        law = self._make_law(book=book, section="Art. 6", slug="art-6")

        citation = LawCitation(
            span=Span(0, 12, "Art. 6 DSGVO"),
            book="DSGVO",
            number="6",
            unit="article",
        )
        ref = self.resolver.assign_law_ref(citation, Reference(to="Art. 6 DSGVO"))

        self.assertEqual(ref.law_id, law.id)
        self.assertEqual(ref.law_section_slug, "art-6")

    def test_falls_back_to_year_suffix_book_code(self):
        """``§ N EnWG`` resolves to a DB book stored as ``"EnWG 2005"``.

        gesetze-im-internet.de disambiguates historical revisions of a
        code by stamping the year ("EnWG 2005", "GKG 2004",
        "AufenthG 2004", "BNatSchG 2009", "BLV 2026" …). Cases cite the
        bare current form ("§ 100 EnWG"). The exact-equality lookups on
        ``code`` and ``title`` will always miss for these books — the
        year-suffix fallback restores the link.
        """
        book = self._make_book(
            code="EnWG 2005", slug="enwg-2005", revision_date="2026-03-29"
        )
        law = self._make_law(book=book, section="§ 100", slug="100")

        citation = LawCitation(
            span=Span(0, 10, "§ 100 EnWG"),
            book="EnWG",
            number="100",
            unit="paragraph",
        )
        ref = self.resolver.assign_law_ref(citation, Reference(to="§ 100 EnWG"))

        self.assertEqual(ref.law_id, law.id)
        self.assertEqual(ref.law_book_slug, "enwg-2005")

    def test_year_suffix_prefers_most_recent_revision(self):
        """When two year-stamped books both carry ``latest=True``, the
        newer ``revision_date`` wins.

        Production data integrity is imperfect — at audit time ``BLV``
        had both ``BLV 2026`` (revision 2026-05-06) and ``BLV 2009``
        (revision 2017-01-18) flagged ``latest=True``. ``.first()`` on
        an unordered queryset would pick arbitrarily; ordering by
        ``revision_date desc`` makes the choice deterministic and
        sensible.
        """
        old = self._make_book(
            code="BLV 2009", slug="blv-2009", revision_date="2017-01-18"
        )
        new = self._make_book(
            code="BLV 2026", slug="blv-2026", revision_date="2026-05-06"
        )
        self._make_law(book=old, section="§ 2", slug="2")
        new_law = self._make_law(book=new, section="§ 2", slug="2")

        citation = LawCitation(
            span=Span(0, 7, "§ 2 BLV"),
            book="BLV",
            number="2",
            unit="paragraph",
        )
        ref = self.resolver.assign_law_ref(citation, Reference(to="§ 2 BLV"))

        self.assertEqual(
            ref.law_id,
            new_law.id,
            "Year-suffix fallback returned the older revision; ordering by "
            "revision_date desc is missing.",
        )

    def _resolve(self, text, book, number, unit="paragraph", on_date=None):
        citation = LawCitation(
            span=Span(0, len(text), text), book=book, number=number, unit=unit
        )
        return self.resolver.assign_law_ref(citation, Reference(to=text), on_date)

    def test_year_suffix_respects_the_citing_date(self):
        """A law from after the decision is never the target."""
        for year, revision in (("2012", "2017-01-18"), ("2024", "2024-07-20")):
            book = self._make_book(
                code=f"KapMuG {year}", slug=f"kapmug-{year}", revision_date=revision
            )
            self._make_law(book=book, section="§ 1", slug="1")

        for on_date, expected in (
            (datetime.date(2019, 11, 27), "KapMuG 2012"),
            (datetime.date(2025, 1, 1), "KapMuG 2024"),
            (None, "KapMuG 2024"),
        ):
            ref = self._resolve("§ 1 KapMuG", "KapMuG", "1", on_date=on_date)
            self.assertEqual(ref.law.book.code, expected)

        with self.assertRaises(ProcessingError):
            self._resolve(
                "§ 1 KapMuG", "KapMuG", "1", on_date=datetime.date(2011, 1, 1)
            )

    def test_same_title_respects_the_citing_date(self):
        for year, revision in (("2004", "2020-01-01"), ("2021", "2025-01-01")):
            book = LawBook.objects.create(
                code=f"TKG {year}",
                title="Telekommunikationsgesetz",
                slug=f"tkg-{year}",
                revision_date=revision,
            )
            self._make_law(book=book, section="§ 21", slug="21")

        ref = self._resolve(
            "§ 21 Telekommunikationsgesetz",
            "Telekommunikationsgesetz",
            "21",
            on_date=datetime.date(2010, 1, 1),
        )
        self.assertEqual(ref.law.book.code, "TKG 2004")

    def test_article_does_not_match_a_paragraph(self):
        """Article 6 "EUV" is not "§ 6" of another book stored as "EUV"."""
        book = self._make_book(code="EUV", slug="euv", revision_date="2024-01-01")
        self._make_law(book=book, section="§ 6", slug="6")

        self.assertEqual(self._resolve("§ 6 EUV", "EUV", "6").law.section, "§ 6")
        with self.assertRaises(ProcessingError):
            self._resolve("Art. 6 EUV", "EUV", "6", unit="article")

    def test_year_suffix_does_not_match_unrelated_prefixes(self):
        """``code__iregex=^<book> YYYY$`` must not match unrelated
        codes that share a prefix.

        ``EnWG`` should not accidentally hit ``EnWGKostV`` (a real prod
        entry) or any other ``EnWG…`` neighbour. The regex anchors a
        single space + 4-digit year + end-of-string.
        """
        # True year-suffix book that should match.
        target = self._make_book(
            code="EnWG 2005", slug="enwg-2005", revision_date="2026-03-29"
        )
        self._make_law(book=target, section="§ 1", slug="1")
        # Deceptive lookalike that must NOT match.
        decoy = self._make_book(
            code="EnWGKostV", slug="enwgkostv", revision_date="2025-12-01"
        )
        self._make_law(book=decoy, section="§ 1", slug="1")

        citation = LawCitation(
            span=Span(0, 8, "§ 1 EnWG"),
            book="EnWG",
            number="1",
            unit="paragraph",
        )
        ref = self.resolver.assign_law_ref(citation, Reference(to="§ 1 EnWG"))

        self.assertEqual(
            ref.law_book_slug,
            "enwg-2005",
            "Year-suffix regex matched an unrelated lookalike; the "
            "``^<book> YYYY$`` anchor is missing or too permissive.",
        )

    def test_raises_when_no_match(self):
        # No Law rows at all — assignment must surface as ProcessingError so
        # save_citations can count it toward the per-doc error rate.
        citation = LawCitation(
            span=Span(0, 9, "§ 999 ZZZ"),
            book="ZZZ",
            number="999",
            unit="paragraph",
        )
        with self.assertRaises(ProcessingError):
            self.resolver.assign_law_ref(citation, Reference(to="§ 999 ZZZ"))

    def test_populates_stable_slug_pair(self):
        """``assign_law_ref`` writes the (book_slug, section_slug) pair used by
        reverse-citation queries, not just the FK.
        """
        book = self._make_book(code="BGB", slug="bgb", revision_date="2024-01-01")
        self._make_law(book=book, section="§ 823", slug="823")

        citation = LawCitation(
            span=Span(0, 9, "§ 823 BGB"),
            book="BGB",
            number="823",
            unit="paragraph",
        )
        ref = self.resolver.assign_law_ref(citation, Reference(to="§ 823 BGB"))

        self.assertEqual(ref.law_book_slug, "bgb")
        self.assertEqual(ref.law_section_slug, "823")

    def test_save_backfills_slugs_when_only_fk_set(self):
        """Setting ``ref.law`` directly (no extraction) still ends up with
        the slug pair populated on save — the invariant
        "law set ⇒ slugs populated" is enforced by ``Reference.save``.
        """
        book = self._make_book(code="BGB", slug="bgb", revision_date="2024-01-01")
        law = self._make_law(book=book, section="§ 823", slug="823")

        ref = Reference(law=law, to="§ 823 BGB")
        ref.set_to_hash()
        ref.save()
        ref.refresh_from_db()

        self.assertEqual(ref.law_book_slug, "bgb")
        self.assertEqual(ref.law_section_slug, "823")


@tag("processing")
class AssignCaseRefTestCase(TestCase):
    """Tests for ``BaseExtractRefs.assign_case_ref`` line-anchored alias matching."""

    def setUp(self):
        from oldp.apps.references.processing.processing_steps.extract_refs import (
            BaseExtractRefs,
        )

        class _Resolver(BaseExtractRefs):
            pass

        self.resolver = _Resolver()

    def _make_court(self, *, code: str, slug: str, aliases: str = ""):
        from oldp.apps.courts.models import Country, Court, State

        de, _ = Country.objects.get_or_create(code="DE", defaults={"name": "Germany"})
        state, _ = State.objects.get_or_create(
            pk=1,
            defaults={"name": "Test", "country": de, "slug": "test"},
        )
        return Court.objects.create(
            name=f"Court {code}",
            slug=slug,
            code=code,
            aliases=aliases,
            state=state,
            review_status="accepted",
        )

    def _make_case(self, *, court, file_number: str):
        from datetime import date

        return Case.objects.create(
            court=court,
            file_number=file_number,
            slug=f"case-{file_number.replace(' ', '-').replace('/', '-')}",
            date=date(2024, 1, 1),
            ecli=f"ECLI:DE:TEST:{file_number}",
            review_status="accepted",
        )

    def test_resolves_via_court_code(self):
        """When ``citation.court`` matches ``Court.code`` exactly, resolve
        regardless of what's in ``aliases``. BGH cites where ``aliases``
        only ships the long form ("Bundesgerichtshof") still work because
        ``Court.code="BGH"`` is checked first.
        """
        from refex.citations import CaseCitation, Span

        court = self._make_court(code="BGH", slug="bgh", aliases="Bundesgerichtshof")
        case = self._make_case(court=court, file_number="VI ZR 100/22")

        citation = CaseCitation(
            span=Span(0, 14, "BGH VI ZR 100/22"),
            court="BGH",
            file_number="VI ZR 100/22",
        )
        ref = self.resolver.assign_case_ref(citation, Reference(to="x"))
        self.assertEqual(ref.case_id, case.id)

    def test_resolves_via_aliases_exact_line(self):
        """``Court.aliases`` is newline-delimited; the cite resolves only
        when the citation's court matches a complete alias line.
        """
        from refex.citations import CaseCitation, Span

        court = self._make_court(
            code="LSGNRW",
            slug="lsgnrw",
            aliases="Landessozialgericht NRW\nLSG NRW\nNordrhein-Westfalen LSG",
        )
        case = self._make_case(court=court, file_number="L 2 AS 273/14")

        citation = CaseCitation(
            span=Span(0, 18, "LSG NRW L 2 AS 273/14"),
            court="LSG NRW",
            file_number="L 2 AS 273/14",
        )
        ref = self.resolver.assign_case_ref(citation, Reference(to="x"))
        self.assertEqual(ref.case_id, case.id)

    def test_does_not_match_substring_of_alias(self):
        """Regression: legacy ``aliases__contains`` would match "BGH"
        as a substring of "OBGH" or similar. The line-anchored match
        prevents that false positive.
        """
        from refex.citations import CaseCitation, Span

        # Court whose alias *contains* the substring "BGH" but isn't BGH.
        wrong_court = self._make_court(
            code="OBGH", slug="obgh", aliases="OBGH-Hannover"
        )
        self._make_case(court=wrong_court, file_number="VI ZR 100/22")

        citation = CaseCitation(
            span=Span(0, 14, "BGH VI ZR 100/22"),
            court="BGH",
            file_number="VI ZR 100/22",
        )
        # No real BGH court / case exists in this test → should raise.
        with self.assertRaises(ProcessingError):
            self.resolver.assign_case_ref(citation, Reference(to="x"))

    def test_aliases_match_when_alias_is_first_or_last_line(self):
        """Edge case: alias appears as the first / last line of the
        TextField (no leading / trailing newline). The Concat-padded
        comparison should still match.
        """
        from refex.citations import CaseCitation, Span

        court_first = self._make_court(
            code="LGK", slug="lg-koln-first", aliases="LG Köln\nLandgericht Köln"
        )
        court_last = self._make_court(
            code="OLGD",
            slug="olg-d",
            aliases="Oberlandesgericht Düsseldorf\nOLG Düsseldorf",
        )
        first_case = self._make_case(court=court_first, file_number="1 O 1/24")
        last_case = self._make_case(court=court_last, file_number="2 U 2/24")

        cite_first = CaseCitation(
            span=Span(0, 1, "LG Köln 1 O 1/24"),
            court="LG Köln",
            file_number="1 O 1/24",
        )
        cite_last = CaseCitation(
            span=Span(0, 1, "OLG Düsseldorf 2 U 2/24"),
            court="OLG Düsseldorf",
            file_number="2 U 2/24",
        )
        self.assertEqual(
            self.resolver.assign_case_ref(cite_first, Reference(to="x")).case_id,
            first_case.id,
        )
        self.assertEqual(
            self.resolver.assign_case_ref(cite_last, Reference(to="x")).case_id,
            last_case.id,
        )


@tag("processing")
class BulkDeleteExistingMarkersTestCase(TestCase):
    """``BaseExtractRefs.bulk_delete_existing_markers`` semantics + cost.

    Two invariants worth pinning so a future refactor doesn't silently
    re-introduce the per-marker pre_delete signal cascade:

    1. **Same outcome** as the legacy
       ``CaseReferenceMarker.objects.filter(...).delete()`` plus signal
       — markers gone, orphan References gone, through-rows gone.
    2. **Bounded cost**: three ``DELETE`` statements regardless of how
       many markers the content has, vs. the legacy O(N) cascade that
       ran one SELECT + one DELETE per marker.
    """

    @classmethod
    def setUpTestData(cls):
        from datetime import date

        from oldp.apps.cases.models import Case
        from oldp.apps.courts.models import Country, Court, State
        from oldp.apps.references.models import (
            CaseReferenceMarker,
            ReferenceFromCase,
        )

        de, _ = Country.objects.get_or_create(code="DE", defaults={"name": "Germany"})
        state, _ = State.objects.get_or_create(
            pk=1,
            defaults={"name": "Test", "country": de, "slug": "test"},
        )
        cls.court = Court.objects.create(
            name="Court",
            slug="t",
            code="T",
            state=state,
            review_status="accepted",
        )
        cls.case = Case.objects.create(
            court=cls.court,
            file_number="X 1/24",
            slug="x-1-24",
            date=date(2024, 1, 1),
            ecli="ECLI:DE:T:1",
            review_status="accepted",
        )

        # Build N markers, each with one Reference, attached via the
        # through-row. Pick N intentionally larger than the historical
        # bug's "one query per marker" threshold so the test would
        # have failed against the legacy cascade.
        cls.N_MARKERS = 25
        for i in range(cls.N_MARKERS):
            marker = CaseReferenceMarker.objects.create(
                referenced_by=cls.case,
                text=f"§ {i} TEST",
                start=i,
                end=i + 9,
            )
            ref = Reference.objects.create(to=f"§ {i} TEST")
            ref.set_to_hash()
            ref.save()
            ReferenceFromCase.objects.create(marker=marker, reference=ref)

    def setUp(self):
        from oldp.apps.cases.processing.processing_steps.extract_refs import (
            ProcessingStep as ExtractRefsStep,
        )

        self.step = ExtractRefsStep(law_refs=False, case_refs=False, assign_refs=False)

    def test_removes_markers_and_orphan_references(self):
        from oldp.apps.references.models import (
            CaseReferenceMarker,
            ReferenceFromCase,
        )

        self.step.bulk_delete_existing_markers(self.case)

        self.assertEqual(
            CaseReferenceMarker.objects.filter(referenced_by=self.case).count(),
            0,
        )
        self.assertEqual(
            ReferenceFromCase.objects.filter(marker__referenced_by=self.case).count(),
            0,
        )
        # Reference rows that were attached only to this case's
        # markers should be gone too — that's the cleanup the legacy
        # ``pre_delete`` signal did per-marker; we're doing it in bulk.
        self.assertEqual(Reference.objects.count(), 0)

    def test_bounded_query_count(self):
        """DELETEs stay O(1) regardless of marker count.

        We expect three explicit bulk DELETEs (through-rows,
        References, markers). Django's ``Reference.objects.delete()``
        also fires redundant cascade DELETEs on both through-tables
        (empty no-ops in practice — the through-rows were already
        gone) which is why the upper bound is 6 rather than 3. The
        load-bearing assertion is that the count **doesn't grow with
        the marker fixture size** — a regression that re-introduced
        the per-marker ``pre_delete`` signal cascade would fire one
        SELECT + one DELETE per marker, blowing through the bound.
        """
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as ctx:
            self.step.bulk_delete_existing_markers(self.case)

        delete_count = sum(
            1
            for q in ctx.captured_queries
            if q["sql"].strip().upper().startswith("DELETE")
        )
        self.assertLessEqual(
            delete_count,
            6,
            msg=(
                f"Expected at most 6 DELETE statements (3 explicit + cascade "
                f"no-ops); got {delete_count} for {self.N_MARKERS} markers. "
                f"A regression here usually means the per-marker pre_delete "
                f"signal cascade was re-introduced."
            ),
        )


@tag("processing")
class SaveCitationsBulkCreateTestCase(TestCase):
    """``BaseExtractRefs.save_citations`` writes via ``bulk_create``.

    Pin the bulk shape so a future refactor that re-introduces per-row
    ``.save()`` calls trips the assertion. Three INSERTs (markers,
    references, through-rows) regardless of citation count, plus the
    cached law lookup keeps repeat targets from re-scanning ``Law``.
    """

    @classmethod
    def setUpTestData(cls):
        from datetime import date

        from oldp.apps.cases.models import Case
        from oldp.apps.courts.models import Country, Court, State
        from oldp.apps.laws.models import Law, LawBook

        de, _ = Country.objects.get_or_create(code="DE", defaults={"name": "Germany"})
        state, _ = State.objects.get_or_create(
            pk=1, defaults={"name": "Test", "country": de, "slug": "test"}
        )
        cls.court = Court.objects.create(
            name="Court",
            slug="t",
            code="T",
            state=state,
            review_status="accepted",
        )
        cls.case = Case.objects.create(
            court=cls.court,
            file_number="X 1/24",
            slug="x-1-24",
            date=date(2024, 1, 1),
            ecli="ECLI:DE:T:1",
            review_status="accepted",
        )
        cls.book = LawBook.objects.create(
            code="BGB",
            title="BGB",
            slug="bgb",
            latest=True,
            revision_date=date(2024, 1, 1),
            review_status="accepted",
        )
        cls.law_823 = Law.objects.create(
            book=cls.book, section="§ 823", slug="823", review_status="accepted"
        )

    def test_three_insert_statements_regardless_of_citation_count(self):
        """20 citations → still exactly 3 INSERTs (markers, refs, through-rows)."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from refex.citations import LawCitation, Span
        from refex.document import make_document

        from oldp.apps.cases.processing.processing_steps.extract_refs import (
            ProcessingStep as ExtractRefsStep,
        )

        step = ExtractRefsStep(law_refs=False, case_refs=False, assign_refs=True)
        # 20 citations all targeting the same Law → exercise both
        # bulk_create and the per-case lookup cache.
        citations = [
            LawCitation(
                span=Span(i * 10, i * 10 + 9, "§ 823 BGB"),
                book="BGB",
                number="823",
                unit="paragraph",
            )
            for i in range(20)
        ]
        # Group_by_span will fold identical-span citations together; use
        # distinct spans so each becomes its own marker.
        document = make_document(
            "<p>" + " ".join(["§ 823 BGB"] * 20) + "</p>", fmt="html"
        )

        with CaptureQueriesContext(connection) as ctx:
            step.save_citations(document, citations, self.case, assign_references=True)

        insert_count = sum(
            1
            for q in ctx.captured_queries
            if q["sql"].strip().upper().startswith("INSERT")
        )
        self.assertEqual(
            insert_count,
            3,
            msg=(
                f"Expected exactly 3 INSERT statements (markers, references, "
                f"through-rows); got {insert_count}. A regression here "
                f"usually means save_citations went back to per-row .save()."
            ),
        )

        # Per-case cache: 20 cites of the same Law → 1 SELECT to load
        # the Law, not 20.
        select_count = sum(
            1
            for q in ctx.captured_queries
            if q["sql"].strip().upper().startswith("SELECT") and "laws_law" in q["sql"]
        )
        self.assertLessEqual(
            select_count,
            2,
            msg=(
                f"Expected ≤2 SELECTs against laws_law (cache hit on repeat "
                f"targets); got {select_count}. The per-case cache in "
                f"_assign_law_cached may be missing or scoped wrong."
            ),
        )

    def test_unresolved_cites_emit_no_per_cite_log(self):
        """No per-cite log line is emitted for unresolved cites.

        At ~50 cites/case × ~80% unresolved × 300k cases the per-cite
        path would emit ~12M log records. Profiling on a 200-case
        sample showed dual-handler emit + flush dominating
        ``save_citations`` wall time even at DEBUG level (the global
        ``oldp``/``refex`` loggers are configured at DEBUG in dev),
        accounting for ~16% of total throughput. The operator-facing
        channel is the per-case aggregate (the >50% failure ERROR +
        the processor's end-of-run summary).
        """
        from refex.citations import LawCitation, Span
        from refex.document import make_document

        from oldp.apps.cases.processing.processing_steps.extract_refs import (
            ProcessingStep as ExtractRefsStep,
        )

        step = ExtractRefsStep(law_refs=False, case_refs=False, assign_refs=True)
        # Cite a law book that doesn't exist locally → assign fails
        # for every cite.
        citations = [
            LawCitation(
                span=Span(i * 10, i * 10 + 9, "§ 999 ZZZ"),
                book="ZZZ",
                number="999",
                unit="paragraph",
            )
            for i in range(5)
        ]
        document = make_document(
            "<p>" + " ".join(["§ 999 ZZZ"] * 5) + "</p>", fmt="html"
        )

        with self.assertLogs(
            "oldp.apps.references.processing.processing_steps.extract_refs",
            level="DEBUG",
        ) as captured:
            step.save_citations(document, citations, self.case, assign_references=True)

        per_cite_records = [
            r for r in captured.records if "Cannot find ref target" in r.getMessage()
        ]
        self.assertEqual(
            per_cite_records,
            [],
            msg=(
                "Per-cite log resurgence; got "
                f"{[(r.levelname, r.getMessage()) for r in per_cite_records]}. "
                "These were removed for backfill throughput."
            ),
        )
        # The per-*document* coverage summary is expected here and is logged at
        # WARNING (it reports a gap in extractor coverage, not an application
        # fault). What must never come back is per-*cite* logging: the property
        # under test is that log volume stays flat as citations grow, which is
        # what made backfills unusable.
        warning_lines = [r for r in captured.records if r.levelname == "WARNING"]
        self.assertLessEqual(
            len(warning_lines),
            1,
            msg=(
                f"Per-cite WARNING resurgence; got "
                f"{[r.getMessage() for r in warning_lines]}"
            ),
        )
        for record in warning_lines:
            self.assertIn(
                "References: saved=",
                record.getMessage(),
                msg="only the per-document summary may be logged at WARNING",
            )


@tag("processing")
class ShardingTestCase(TestCase):
    """Pin the ``--shards N --shard-index I`` filter in ``InputHandlerDB``.

    The pk-mod partition lets multiple worker processes split a backfill
    across the corpus without coordinating. The split needs to be
    stable across re-runs so a worker that crashes mid-shard resumes
    on its own slice.
    """

    @classmethod
    def setUpTestData(cls):
        from datetime import date

        from oldp.apps.cases.models import Case
        from oldp.apps.courts.models import Country, Court, State

        de, _ = Country.objects.get_or_create(code="DE", defaults={"name": "Germany"})
        state, _ = State.objects.get_or_create(
            pk=1, defaults={"name": "Test", "country": de, "slug": "test"}
        )
        cls.court = Court.objects.create(
            name="Court",
            slug="t-shard",
            code="TS",
            state=state,
            review_status="accepted",
        )
        cls.cases = [
            Case.objects.create(
                court=cls.court,
                file_number=f"X {i}/24",
                slug=f"shard-x-{i}",
                date=date(2024, 1, 1),
                ecli=f"ECLI:DE:T:{i}",
                review_status="accepted",
            )
            for i in range(20)
        ]

    def _shard_handler(self, shards: int, shard_index: int):
        from oldp.apps.cases.processing.case_processor import CaseInputHandlerDB

        return CaseInputHandlerDB(
            shards=shards,
            shard_index=shard_index,
            order_by="pk",
        )

    def test_shards_partition_is_disjoint_and_complete(self):
        """Every fixture case appears in exactly one shard."""
        from oldp.apps.cases.models import Case

        seen_ids: set[int] = set()
        for shard_index in range(4):
            handler = self._shard_handler(shards=4, shard_index=shard_index)
            shard_ids = set(handler.get_input().values_list("pk", flat=True))
            # Inter-shard disjoint
            self.assertFalse(seen_ids & shard_ids, msg=f"shard {shard_index} overlap")
            seen_ids |= shard_ids

        all_accepted = set(
            Case.objects.filter(review_status="accepted").values_list("pk", flat=True)
        )
        # Cover every accepted case exactly once.
        self.assertEqual(
            seen_ids,
            all_accepted,
            msg=(
                f"Expected shards 0..3 to union to all {len(all_accepted)} "
                f"accepted cases; got {len(seen_ids)} unique."
            ),
        )

    def test_shards_zero_is_no_op(self):
        """``--shards 0`` (default) returns the unsharded queryset."""
        from oldp.apps.cases.models import Case

        handler = self._shard_handler(shards=0, shard_index=0)
        self.assertEqual(
            handler.get_input().count(),
            Case.objects.filter(review_status="accepted").count() + 0,
            # CaseInputHandlerDB.get_queryset() is Case.objects.all();
            # accepted-only filter not applied. Compare against full
            # set for the shards=0 baseline.
        )

    def test_invalid_shard_index_raises(self):
        with self.assertRaises(ValueError):
            self._shard_handler(shards=4, shard_index=4)
        with self.assertRaises(ValueError):
            self._shard_handler(shards=4, shard_index=-1)


@tag("processing")
class SaveCitationsOverlongMarkerTestCase(TestCase):
    """A citation whose span text exceeds ``marker.text`` is skipped + logged.

    Genuine long multi-section enumerations (e.g. ``§ 3 Abs. 2 Satz 1, 11
    Abs. 3, ... 121 Satz 2 BSHG``) can exceed the column. Without the guard a
    single over-long row raises ``DataError`` and fails the whole case's
    ``bulk_create``, losing every reference for the case. The guard drops just
    that marker and logs an ERROR (never a silent drop); the other citations
    still save.
    """

    @classmethod
    def setUpTestData(cls):
        from datetime import date

        from oldp.apps.cases.models import Case
        from oldp.apps.courts.models import Country, Court, State

        de, _ = Country.objects.get_or_create(code="DE", defaults={"name": "Germany"})
        state, _ = State.objects.get_or_create(
            pk=1, defaults={"name": "Test", "country": de, "slug": "test"}
        )
        cls.court = Court.objects.create(
            name="Court", slug="t", code="T", state=state, review_status="accepted"
        )
        cls.case = Case.objects.create(
            court=cls.court,
            file_number="X 1/24",
            slug="x-1-24",
            date=date(2024, 1, 1),
            ecli="ECLI:DE:T:1",
            review_status="accepted",
        )

    def test_overlong_marker_skipped_and_logged(self):
        from refex.citations import LawCitation, Span
        from refex.document import make_document

        from oldp.apps.cases.processing.processing_steps.extract_refs import (
            ProcessingStep as ExtractRefsStep,
        )
        from oldp.apps.references.models import CaseReferenceMarker

        step = ExtractRefsStep(law_refs=True, case_refs=False, assign_refs=False)
        max_len = CaseReferenceMarker._meta.get_field("text").max_length
        long_text = "§ " + ", ".join(str(n) for n in range(1, 400)) + " BGB"
        self.assertGreater(len(long_text), max_len)

        citations = [
            LawCitation(
                span=Span(0, 9, "§ 823 BGB"), book="BGB", number="823", unit="paragraph"
            ),
            # over-long span — skipped before it can reach bulk_create
            LawCitation(
                span=Span(50, 55, long_text), book="BGB", number="1", unit="paragraph"
            ),
        ]
        document = make_document("§ 823 BGB", fmt="plain")

        logger_name = "oldp.apps.references.processing.processing_steps.extract_refs"
        with self.assertLogs(logger_name, level="ERROR") as cm:
            # Must NOT raise despite the over-long citation.
            step.save_citations(document, citations, self.case, assign_references=False)

        # Only the in-bounds marker was persisted; the case is not wiped out.
        markers = CaseReferenceMarker.objects.filter(referenced_by=self.case)
        self.assertEqual(markers.count(), 1)
        self.assertEqual(markers.first().text, "§ 823 BGB")
        # The drop is loud, not silent.
        self.assertTrue(
            any("over-long reference marker" in line for line in cm.output),
            msg=f"expected an over-long ERROR log; got {cm.output}",
        )

    def test_text_columns_are_1000(self):
        # marker.text AND Reference.to both hold the citation text and must
        # match — Reference(to=marker.text) mirrors one into the other.
        from oldp.apps.references.models import (
            CaseReferenceMarker,
            LawReferenceMarker,
            Reference,
        )

        self.assertEqual(CaseReferenceMarker._meta.get_field("text").max_length, 1000)
        self.assertEqual(LawReferenceMarker._meta.get_field("text").max_length, 1000)
        self.assertEqual(Reference._meta.get_field("to").max_length, 1000)

    def test_mid_length_citation_saves_to_both_columns(self):
        """A 250<len<=1000 enumeration must save (regression: prod case 304738).

        marker.text was widened in #244 but Reference.to (also 250) was missed,
        so a ~327-char citation fit the marker yet overflowed `to` -> DataError
        on the Reference bulk_create -> whole case lost its refs. With both
        columns at 1000 the marker AND its Reference now persist.
        """
        from refex.citations import LawCitation, Span
        from refex.document import make_document

        from oldp.apps.cases.processing.processing_steps.extract_refs import (
            ProcessingStep as ExtractRefsStep,
        )
        from oldp.apps.references.models import CaseReferenceMarker, Reference

        step = ExtractRefsStep(law_refs=True, case_refs=False, assign_refs=False)
        # ~330 chars: over the old 250, under the new 1000.
        mid_text = "§ " + ", ".join(str(n) for n in range(1, 70)) + " Abs. 2 BSHG"
        self.assertGreater(len(mid_text), 250)
        self.assertLessEqual(len(mid_text), 1000)

        citations = [
            LawCitation(span=Span(0, len(mid_text), mid_text), book="BSHG", number="1")
        ]
        document = make_document(mid_text, fmt="plain")

        # Must not raise (previously overflowed Reference.to).
        step.save_citations(document, citations, self.case, assign_references=False)

        marker = CaseReferenceMarker.objects.get(referenced_by=self.case)
        self.assertEqual(marker.text, mid_text)
        # The Reference mirrors the same text into `to` and persisted (the bug
        # was the Reference bulk_create failing on the `to` overflow).
        self.assertTrue(Reference.objects.filter(to=mid_text).exists())
