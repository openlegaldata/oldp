"""Suggested targets for unassigned citations: look up, accept, apply.

Users suggest a target, staff decide in the admin. Accepting links the
citation in the document it was suggested for, or in all documents if staff
choose that. Newly extracted references pick up accepted suggestions through
:func:`apply_to_new_references`.
"""

import re
from urllib.parse import urlsplit

from django.db.models import Q
from django.utils import timezone

from oldp.apps.cases.cache import invalidate_case_cache
from oldp.apps.cases.models import Case
from oldp.apps.laws.models import Law
from oldp.apps.references.citation_text import (
    CASE,
    LAW,
    citation_hash,
    citation_kind,
    normalize_citation,
    spacing_variants,
    unassigned_hash,
)
from oldp.apps.references.models import (
    CitationSuggestion,
    Reference,
    ReferenceFromCase,
    ReferenceFromLaw,
)
from oldp.apps.references.services.citation_lookup import validate_citation

#: Most entries offered for one citation.
MAX_MATCHES = 5

_CASE_PATH_RE = re.compile(r"^/case/([-A-Za-z0-9_]+)/?$")
_LAW_PATH_RE = re.compile(r"^/law/([-a-z0-9_]+)/([-a-z0-9_]+)/?$")


def _published_cases():
    return (
        Case.objects.filter(review_status="accepted")
        .select_related("court")
        .defer(*Case.defer_fields_list_view)
    )


def _published_laws():
    return (
        Law.objects.filter(review_status="accepted", book__latest=True)
        .select_related("book")
        .defer(*Law.defer_fields_list_view)
    )


def find_matches(text: str) -> list[Case | Law]:
    """Published cases or laws that a citation text could mean."""
    text = normalize_citation(text)
    kind = citation_kind(text)
    if kind == LAW:
        ids = [m["id"] for m in validate_citation(text).get("matches", [])]
        return list(_published_laws().filter(pk__in=ids)[:MAX_MATCHES])
    if kind == CASE:
        return list(
            _published_cases()
            .filter(Q(file_number__in=spacing_variants(text)) | Q(ecli=text))
            .order_by("-date")[:MAX_MATCHES]
        )
    return []


def find_targets(value: str) -> list[Case | Law]:
    """Like :func:`find_matches`, but also accepts a link to a page here."""
    value = value.strip()
    path = urlsplit(value).path if "/case/" in value or "/law/" in value else ""
    if match := _CASE_PATH_RE.match(path):
        return list(_published_cases().filter(slug=match.group(1)))
    if match := _LAW_PATH_RE.match(path):
        return list(
            _published_laws().filter(book__slug=match.group(1), slug=match.group(2))
        )
    return find_matches(value)


def _set_target(ref: Reference, target: Case | Law) -> None:
    if isinstance(target, Law):
        ref.law = target
        ref.law_book_slug = target.book.slug or ""
        ref.law_section_slug = target.slug or ""
    else:
        ref.case = target
    ref.set_to_hash()


def apply_to_new_references(refs: list[Reference], referenced_by) -> None:
    """Set the accepted target on unsaved references that found none.

    Args:
        refs: References that are about to be saved.
        referenced_by: The case or law that contains them.
    """
    unassigned = [ref for ref in refs if not ref.law_id and not ref.case_id]
    if not unassigned:
        return
    source = "source_case" if isinstance(referenced_by, Case) else "source_law"
    accepted = (
        CitationSuggestion.objects.filter(
            Q(scope=CitationSuggestion.Scope.EVERYWHERE) | Q(**{source: referenced_by}),
            status=CitationSuggestion.Status.ACCEPTED,
            citation_hash__in={citation_hash(ref.to) for ref in unassigned},
        )
        .select_related("target_case", "target_law__book")
        .order_by("reviewed_date")
    )
    targets = {}
    for suggestion in accepted:
        # A decision for this very document wins over a general one.
        if (
            suggestion.citation_hash not in targets
            or suggestion.scope == CitationSuggestion.Scope.DOCUMENT
        ):
            targets[suggestion.citation_hash] = suggestion.target
    for ref in unassigned:
        target = targets.get(citation_hash(ref.to))
        if target is not None:
            _set_target(ref, target)


def accept(suggestion: CitationSuggestion, user, scope: str) -> int:
    """Accept a suggestion and link the existing references.

    Args:
        suggestion: The suggestion.
        user: The reviewing staff member.
        scope: A ``CitationSuggestion.Scope`` value.

    Returns:
        Number of references that were linked.
    """
    suggestion.status = CitationSuggestion.Status.ACCEPTED
    suggestion.scope = scope
    suggestion.reviewed_by = user
    suggestion.reviewed_date = timezone.now()
    suggestion.save()

    refs = Reference.objects.filter(
        law__isnull=True,
        case__isnull=True,
        to_hash__in=[unassigned_hash(v) for v in spacing_variants(suggestion.citation)],
    )
    if scope == CitationSuggestion.Scope.DOCUMENT:
        through, source = (
            (ReferenceFromCase, suggestion.source_case)
            if suggestion.source_case_id
            else (ReferenceFromLaw, suggestion.source_law)
        )
        refs = refs.filter(
            pk__in=through.objects.filter(marker__referenced_by=source).values(
                "reference_id"
            )
        )

    ref_ids = list(refs.values_list("pk", flat=True))
    if not ref_ids:
        return 0
    template = Reference(to=suggestion.citation)
    _set_target(template, suggestion.target)
    Reference.objects.filter(pk__in=ref_ids).update(
        law=template.law,
        case=template.case,
        law_book_slug=template.law_book_slug,
        law_section_slug=template.law_section_slug,
        to_hash=template.to_hash,
    )

    # The search index and the page cache contain the links of each case.
    citing = Case.objects.filter(
        pk__in=ReferenceFromCase.objects.filter(reference_id__in=ref_ids).values(
            "marker__referenced_by_id"
        )
    )
    slugs = list(citing.values_list("slug", flat=True))
    Case.objects.filter(slug__in=slugs).update(updated_date=timezone.now())
    for slug in slugs:
        invalidate_case_cache(slug)
    return len(ref_ids)


def reject(suggestion: CitationSuggestion, user) -> None:
    """Reject a suggestion. References stay as they are."""
    suggestion.status = CitationSuggestion.Status.REJECTED
    suggestion.reviewed_by = user
    suggestion.reviewed_date = timezone.now()
    suggestion.save()
