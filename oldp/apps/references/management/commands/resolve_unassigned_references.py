"""Link citations in cases that had no target when they were extracted.

References are resolved once, while a case is processed. A citation of a
decision or law that is imported later, or that only a newer resolver
understands, stays unassigned until it is tried again. This command does that
without extracting the case text again: it parses the stored marker text,
resolves it with the current rules and updates the existing rows.

Run it

* without filters after a resolver change (walks all cases, can be resumed
  with ``--min-case-id``), and
* with ``--imported-since`` after an import: it only visits cases that cite
  one of the newly imported decisions or law books.

The search index stores the cited targets of every case. Pass
``--mark-updated`` so that an index update by date picks up the changed cases,
then run ``update_citing_counts``.
"""

import datetime
import itertools
from collections import defaultdict

from django.core.management import BaseCommand, CommandError
from django.utils import timezone
from refex.citations import CaseCitation, LawCitation
from refex.document import make_document
from refex.engines.regex import RegexCaseExtractor, RegexLawExtractor
from refex.orchestrator import CitationExtractor

from oldp.apps.cases.cache import invalidate_case_cache
from oldp.apps.cases.models import Case
from oldp.apps.laws.book_codes import BOOK_CODE_ALIASES, strip_year
from oldp.apps.laws.models import LawBook
from oldp.apps.processing.errors import ProcessingError
from oldp.apps.references.citation_text import spacing_variants, unassigned_hash
from oldp.apps.references.cited_date import cited_date_before_offset
from oldp.apps.references.models import (
    CaseReferenceMarker,
    Reference,
    ReferenceFromCase,
)
from oldp.apps.references.processing.processing_steps.extract_refs import (
    BaseExtractRefs,
)

UPDATED_FIELDS = ["law", "case", "law_book_slug", "law_section_slug", "to_hash"]


class _Resolver(BaseExtractRefs):
    marker_model = CaseReferenceMarker
    reference_from_content_model = ReferenceFromCase


class Command(BaseCommand):
    help = "Retry unassigned citations in cases against the current cases and laws."

    def add_arguments(self, parser):
        parser.add_argument("--min-case-id", type=int, default=0)
        parser.add_argument("--max-case-id", type=int, default=None)
        parser.add_argument(
            "--imported-since",
            type=datetime.date.fromisoformat,
            help="Only cases citing decisions or law books created since YYYY-MM-DD.",
        )
        parser.add_argument(
            "--batch-size", type=int, default=200, help="Cases per batch."
        )
        parser.add_argument("--limit", type=int, default=0, help="Stop after N cases.")
        parser.add_argument(
            "--mark-updated",
            action="store_true",
            help="Set updated_date on changed cases, for incremental index updates.",
        )
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        if options["batch_size"] < 1:
            raise CommandError("--batch-size must be at least 1")

        self.resolver = _Resolver()
        self.extractor = CitationExtractor(
            engines=[RegexLawExtractor(), RegexCaseExtractor()]
        )
        self.parsed = {}
        self.stats = defaultdict(int)

        for case_ids in self._case_id_batches(options):
            self._process(case_ids, options["dry_run"], options["mark_updated"])
            self.stdout.write(
                f"up to case {case_ids[-1]}: "
                f"{self.stats['law'] + self.stats['case']} linked"
            )

        prefix = "DRY RUN, nothing written. " if options["dry_run"] else ""
        self.stdout.write(
            f"{prefix}Checked {self.stats['checked']} unassigned references: "
            f"{self.stats['law']} linked to laws, {self.stats['case']} to cases, "
            f"{self.stats['mismatch']} skipped (marker parses differently today). "
            f"{self.stats['cases_changed']} cases changed."
        )

    def _case_id_batches(self, options):
        """Yield lists of case ids in ascending order."""
        cases = Case.objects.filter(pk__gte=options["min_case_id"]).order_by("pk")
        if options["max_case_id"] is not None:
            cases = cases.filter(pk__lte=options["max_case_id"])

        size, left = options["batch_size"], options["limit"] or None
        if options["imported_since"] is not None:
            citing = sorted(self._cases_citing_imports(options["imported_since"]))
            ids = [
                pk
                for pk in citing
                if pk >= options["min_case_id"]
                and (options["max_case_id"] is None or pk <= options["max_case_id"])
            ][:left]
            yield from (ids[i : i + size] for i in range(0, len(ids), size))
            return

        last = 0
        while left is None or left > 0:
            take = size if left is None else min(size, left)
            ids = list(cases.filter(pk__gt=last).values_list("pk", flat=True)[:take])
            if not ids:
                return
            yield ids
            last = ids[-1]
            if left is not None:
                left -= len(ids)

    def _cases_citing_imports(self, since: datetime.date) -> set[int]:
        """Cases with an unassigned citation of something imported since then."""
        start = timezone.make_aware(
            datetime.datetime.combine(since, datetime.time.min),
            datetime.timezone.utc,
        )
        citing = set()
        unassigned = ReferenceFromCase.objects.filter(
            reference__law__isnull=True, reference__case__isnull=True
        )

        # ``to_hash`` is indexed and the marker of a case citation is usually
        # just the file number, so new decisions are looked up by hash.
        file_numbers = (
            Case.objects.filter(created_date__gte=start, review_status="accepted")
            .values_list("file_number", flat=True)
            .iterator()
        )
        while chunk := list(itertools.islice(file_numbers, 200)):
            hashes = [
                unassigned_hash(variant)
                for file_number in chunk
                for variant in spacing_variants(file_number)
            ]
            citing.update(
                unassigned.filter(reference__to_hash__in=hashes).values_list(
                    "marker__referenced_by_id", flat=True
                )
            )

        # Law citations always carry the section too, so a new book needs a
        # scan. New revisions of known books are skipped: they add no book.
        new_books = LawBook.objects.filter(
            created_date__gte=start, review_status="accepted"
        ).exclude(
            code__in=LawBook.objects.filter(created_date__lt=start).values("code")
        )
        for code in new_books.values_list("code", flat=True).distinct():
            # Citations leave out the year suffix ("FeV" for "FeV 2010").
            base = strip_year(code)
            names = [base] + [
                a for a, c in BOOK_CODE_ALIASES.items() if strip_year(c) == base
            ]
            for name in names:
                citing.update(
                    unassigned.filter(reference__to__icontains=name).values_list(
                        "marker__referenced_by_id", flat=True
                    )
                )
        return citing

    def _parse(self, text: str) -> list:
        """Citations in a marker text, shaped like ``save_citations`` saves them."""
        if text not in self.parsed:
            if len(self.parsed) > 50_000:
                self.parsed.clear()
            result = self.extractor.extract(make_document(text, fmt="text"))
            self.parsed[text] = [
                expanded
                for citation in result.citations
                if citation.kind == "full"
                for expanded in self.resolver._expand_range(citation)
            ]
        return self.parsed[text]

    def _process(self, case_ids: list[int], dry_run: bool, mark_updated: bool):
        rows = (
            ReferenceFromCase.objects.filter(
                marker__referenced_by_id__in=case_ids,
                reference__law__isnull=True,
                reference__case__isnull=True,
            )
            .values_list("marker_id", flat=True)
            .distinct()
        )
        by_marker = defaultdict(list)
        for row in (
            ReferenceFromCase.objects.filter(marker_id__in=list(rows))
            .select_related("marker", "reference")
            .order_by("reference_id")
        ):
            by_marker[row.marker].append(row.reference)

        by_case = defaultdict(list)
        for marker, refs in by_marker.items():
            by_case[marker.referenced_by_id].append((marker, refs))

        changed_refs, changed_cases = [], []
        for case in Case.objects.filter(pk__in=list(by_case)).only(
            "pk", "slug", "date", "content"
        ):
            changed = self._resolve_case(case, by_case[case.pk])
            if changed:
                changed_refs.extend(changed)
                changed_cases.append(case)

        self.stats["cases_changed"] += len(changed_cases)
        if dry_run or not changed_refs:
            return

        Reference.objects.bulk_update(changed_refs, UPDATED_FIELDS, batch_size=500)
        if mark_updated:
            Case.objects.filter(pk__in=[c.pk for c in changed_cases]).update(
                updated_date=timezone.now()
            )
        for case in changed_cases:
            invalidate_case_cache(case.slug)

    def _resolve_case(self, case: Case, markers: list) -> list[Reference]:
        """Resolve the unassigned references of one case in memory."""
        changed, law_cache, case_cache = [], {}, {}
        for marker, refs in markers:
            open_count = sum(not ref.law_id and not ref.case_id for ref in refs)
            self.stats["checked"] += open_count
            citations = self._parse(marker.text)
            if len(citations) != len(refs):
                # Pairing by position would link the wrong sections.
                self.stats["mismatch"] += open_count
                continue
            for citation, ref in zip(citations, refs):
                if ref.law_id or ref.case_id:
                    continue
                try:
                    if isinstance(citation, LawCitation):
                        self.resolver._assign_law_cached(
                            citation, ref, law_cache, case.date
                        )
                        kind = "law"
                    elif isinstance(citation, CaseCitation):
                        self.resolver._assign_case_cached(
                            citation,
                            ref,
                            case_cache,
                            cited_date_before_offset(case.content, marker.start),
                            case,
                        )
                        kind = "case"
                    else:
                        continue
                except ProcessingError:
                    continue
                ref.set_to_hash()
                self.stats[kind] += 1
                changed.append(ref)
        return changed
