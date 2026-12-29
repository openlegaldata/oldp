"""Citation parsing + validation.

Determines whether a free-form German citation string (Aktenzeichen,
ECLI, or paragraph reference) corresponds to a row in the local DB.
Mirrors the shape of the legacy ``ReferenceTools.validate_citation``
MCP tool — moved here so REST endpoints can reuse the same logic.

Law-reference parsing is delegated to the ``refex`` package
(legal-reference-extraction), which is the same library used by the
production reference-extraction pipeline. This means
``validate_citation`` accepts every citation shape that the extractor
itself recognises (``§ 823 BGB``, ``§ 823 Abs. 1 Satz 2 BGB``,
``Artikel 1 GG``, ``Art. 14 GG``, ``Art. 15 DSGVO``, …) without
re-implementing — and drifting from — that grammar here.
"""

from __future__ import annotations

import re
import threading
from typing import NamedTuple

from django.db.models import Count, Max

from oldp.apps.cases.file_numbers import (
    cited_court,
    file_number_q,
    file_number_variants,
    is_court,
)
from oldp.apps.cases.models import Case
from oldp.apps.laws.book_codes import find_book
from oldp.apps.laws.models import Law, LawBook

# ECLI has a fixed shape (`ECLI:DE:BGH:2023:…`); refex doesn't parse
# them yet, so a tiny regex is still the cleanest detector. Everything
# else (paragraph/article references, Aktenzeichen) goes through refex.
ECLI_PATTERN = re.compile(r"^ECLI:\w{2}:\w+:\d{4}:[\w.]+$", re.IGNORECASE)

# Lightweight detector for the law_reference vs file_number split in
# parse_citation_type. We don't extract from this — we just need to
# decide which validator to run. refex performs the actual parsing.
_LAW_REFERENCE_HINT = re.compile(r"(?:§|Artikel|Art\.?)\s", re.IGNORECASE)


# Leading section prefix of a user-provided identifier: "§", "§§", or an
# article prefix ("Art", "Art.", "Artikel", "Artikel."). An article prefix
# must be followed by whitespace or a digit so words such as "Arthur" are
# not mistaken for one.
_SECTION_PREFIX = re.compile(
    r"^(?:(?P<paragraph>§§?)\s*|(?P<article>art(?:ikel)?\.?)(?:\s+|(?=\d)))",
    re.IGNORECASE,
)


def section_variants(section: str) -> list[str]:
    """Return likely DB representations of a user-provided section identifier.

    Users pass bare numbers ("823", "16a") or prefixed forms ("§ 823",
    "Art. 14", "Artikel 1"), while the stored identifier follows the
    source of each book: "§ 823" for most codes, and "Art 20", "Art. 6"
    or "Artikel 1" for article-based books. The input is split into its
    prefix and the bare number, and the variants cover every spelling of
    the prefix family the caller chose ("§" or article). A bare number
    expands into both families. The input as given always comes first,
    followed by the bare number.
    """
    s = " ".join((section or "").split())
    if not s:
        return []
    match = _SECTION_PREFIX.match(s)
    number = s[match.end() :] if match else s
    if not number:
        return [s]

    paragraph = [f"§ {number}"]
    article = [f"Art {number}", f"Art. {number}", f"Artikel {number}"]
    if match and match.group("paragraph"):
        prefixed = paragraph
    elif match and match.group("article"):
        prefixed = article
    else:
        prefixed = paragraph + article

    variants: list[str] = []
    for variant in [s, number, *prefixed]:
        if variant.lower() not in (v.lower() for v in variants):
            variants.append(variant)
    return variants


def parse_citation_type(citation: str) -> str:
    """Detect the type of a German legal citation.

    Returns ``"ecli"``, ``"law_reference"``, or ``"file_number"`` (the
    default when no other pattern matches).
    """
    citation = citation.strip()
    if ECLI_PATTERN.match(citation):
        return "ecli"
    if _LAW_REFERENCE_HINT.match(citation):
        return "law_reference"
    return "file_number"


def _serialize_case_match(case: Case) -> dict:
    return {
        "id": case.id,
        "slug": case.slug,
        "file_number": case.file_number,
        "date": str(case.date) if case.date else None,
        "court": case.court.name if case.court else None,
        "ecli": case.ecli,
    }


def _serialize_law_match(law: Law, book_code: str) -> dict:
    return {
        "id": law.id,
        "book_code": book_code,
        "section": law.section,
        "title": law.title,
        "slug": law.slug,
    }


def _validate_ecli(citation: str) -> dict:
    cases = list(
        Case.objects.filter(
            ecli__iexact=citation, review_status="accepted"
        ).select_related("court")[:5]
    )
    if cases:
        return {
            "found": True,
            "type": "case",
            "matches": [_serialize_case_match(c) for c in cases],
        }
    return {
        "found": False,
        "type": "case",
        "citation_type": "ecli",
        "message": f"ECLI '{citation}' not found in database.",
    }


class ParsedLawCitation(NamedTuple):
    """Book and section of a law reference (the fields used from refex)."""

    book: str
    number: str


#: "Abs. 1", "Satz 2", "Nr. 3", "lit. a" ... between the section and the book.
_SUBDIVISION = (
    r"(?:Abs\.?|Absatz|S\.|Satz|Nr\.?|Nummer|lit\.?|Buchst\.?|Buchstabe"
    r"|Alt\.?|Alternative|Hs\.?|Halbs\.?|Halbsatz|UAbs\.?|Var\.?|Ziff\.?)"
)
#: The common shape of one cited provision: "§ 823 Abs. 1 Satz 2 BGB",
#: "Art. 14 GG", "Artikel 6 Abs. 1 lit. f DSGVO", "§ 5 SGB V".
_SIMPLE_LAW_REFERENCE = re.compile(
    r"^(?:§|Art\.?|Artikel)\s*(?P<number>\d+\s?[a-z]{0,2})"
    rf"(?:\s*,?\s*{_SUBDIVISION}\s*[0-9a-zIVX]+\.?)*"
    r"\s+(?:des\s+|der\s+)?(?P<book>[A-ZÄÖÜ][\w\-]*(?:\s(?:[IVX]+|\d+))?(?:\s\d{4})?)$",
)

_extractor_lock = threading.Lock()
_extractor = None
#: Number and newest id of the law books the extractor was built from.
_extractor_books = None


def _parse_simple_law_reference(citation: str) -> ParsedLawCitation | None:
    """Parse the common shape of a law reference without refex.

    Only accepted if the book is one we store, so anything unusual still goes
    to refex. This spares most calls the large pattern refex builds from all
    known book codes.
    """
    match = _SIMPLE_LAW_REFERENCE.match(" ".join(citation.split()))
    if match is None or find_book(match["book"]) is None:
        return None
    return ParsedLawCitation(match["book"], match["number"].replace(" ", ""))


def _law_extractor():
    """The refex extractor of this process, rebuilt when law books were added.

    The extractor's recognised-book set is the union of refex's bundled list
    (~1950 codes shipped with the library) and the codes actually present in
    the local DB. The DB additions let test books and any OLDP-specific codes
    resolve without monkeypatching refex; the bundle keeps coverage for codes
    that haven't been ingested locally yet.

    refex builds one regular expression from all codes. Doing that per call
    (a DISTINCT query over the books plus a pattern of about 7,000 codes) took
    over 2 s for a third of the statute citations on production. Whether
    books were added is checked with one cheap aggregate query.
    """
    global _extractor, _extractor_books
    from refex.engines.regex import RegexLawExtractor
    from refex.orchestrator import CitationExtractor

    books = LawBook.objects.aggregate(count=Count("id"), newest=Max("id"))
    signature = (books["count"], books["newest"])
    with _extractor_lock:
        if _extractor is None or _extractor_books != signature:
            engine = RegexLawExtractor()
            db_codes = LawBook.objects.values_list("code", flat=True).distinct()
            engine.law_book_codes = sorted(set(engine.law_book_codes) | set(db_codes))
            _extractor = CitationExtractor(engines=[engine])
            _extractor_books = signature
        return _extractor


def reset_law_extractor() -> None:
    """Forget the extractor of this process (for tests)."""
    global _extractor, _extractor_books
    with _extractor_lock:
        _extractor = None
        _extractor_books = None


def _extract_law_citation(citation: str):
    """Parse a free-form law reference.

    Returns an object with ``book`` and ``number``, or ``None`` if nothing
    parses. The common shape is parsed here (see
    :func:`_parse_simple_law_reference`); everything else goes to refex, the
    library of the reference-extraction pipeline. refex is imported inside
    the function so that an import failure doesn't break process startup.
    """
    simple = _parse_simple_law_reference(citation)
    if simple is not None:
        return simple

    from refex.document import make_document

    result = _law_extractor().extract(make_document(citation, fmt="text"))
    return next(iter(result.citations), None)


def _validate_law_reference(citation: str) -> dict:
    parsed = _extract_law_citation(citation)
    if parsed is None:
        return {
            "found": False,
            "type": "unknown",
            "message": f"Could not parse law reference: '{citation}'.",
        }

    # refex stores the law book code in lower-case (e.g. ``bgb``) and
    # the section number as a bare string ("823", "16a"). Resolve via
    # case-insensitive matching to be tolerant of either form.
    book_code = parsed.book or ""
    section = parsed.number or ""

    book = find_book(book_code)
    if not book:
        from oldp.apps.laws.suggestions import suggest_book_codes

        result = {
            "found": False,
            "type": "law",
            "citation_type": "law_reference",
            "message": f"Law book '{book_code}' not found.",
        }
        suggestions = suggest_book_codes(book_code)
        if suggestions:
            result["suggestions"] = suggestions
        return result

    # Try refex's bare-number form first (the most common storage), then
    # the common prefixed variants ("§ N", "Artikel N", …). Stop at the
    # first variant that yields hits and only accept exact matches; an
    # icontains fallback would surface spurious siblings (e.g. "§ 1823"
    # for "§ 823", "§ 132" for "§ 32").
    laws: list[Law] = []
    for variant in section_variants(section):
        laws = list(
            Law.objects.filter(
                book=book,
                section__iexact=variant,
                review_status="accepted",
            )[:5]
        )
        if laws:
            break

    if laws:
        return {
            "found": True,
            "type": "law",
            "matches": [_serialize_law_match(law, book.code) for law in laws],
        }
    return {
        "found": False,
        "type": "law",
        "citation_type": "law_reference",
        "message": (
            f"Section '{section}' not found in {book.code}. "
            "Use list_law_books to check available books."
        ),
    }


def _validate_file_number(citation: str) -> dict:
    # Exact matches only: a ``LIKE '%…%'`` scan over the Case table has no
    # index to use and timed out for invalid inputs, and a substring match
    # would report a different case as found. The citation is looked up
    # under its usual other spellings (``2 C 63.11`` / ``2 C 63/11``, a court
    # name in front), each an exact match on the indexed column.
    variants = file_number_variants(citation)
    cases = (
        list(
            Case.objects.filter(file_number_q(variants), review_status="accepted")
            .select_related("court")
            .order_by("-date", "pk")[:20]
        )
        if variants
        else []
    )
    # "BGH X ZR 107/16": keep the cases of the named court if there are any.
    # Without one the others stay, because the court of a stored case can be
    # wrong or unknown.
    court = cited_court(citation)
    if court:
        cases = [c for c in cases if is_court(c.court, court)] or cases
    cases = cases[:5]
    if cases:
        result = {
            "found": True,
            "type": "case",
            "matches": [_serialize_case_match(c) for c in cases],
        }
        stored = cases[0].file_number
        if stored.lower() != citation.lower():
            result["matched_as"] = stored
        return result
    return {
        "found": False,
        "type": "case",
        "citation_type": "file_number",
        "message": f"File number '{citation}' not found in database.",
    }


def validate_citation(citation: str, citation_type: str = "auto") -> dict:
    """Validate a German legal citation against the local DB.

    Args:
        citation: The citation string (e.g. ``"VI ZR 123/22"``,
            ``"ECLI:DE:BGH:2023:..."``, ``"§ 823 BGB"``,
            ``"Artikel 1 GG"``).
        citation_type: ``"auto"`` (default), ``"file_number"``,
            ``"ecli"``, or ``"law_reference"``.

    Returns:
        A dict with ``found``, ``type``, and either ``matches`` (list of
        record dicts) or ``message`` (human-readable not-found text).
        When the caller passes an explicit ``citation_type`` that
        conflicts with what auto-detection would have chosen, the
        response also includes ``input_type_mismatch`` describing the
        conflict so confused inputs aren't silently mis-routed.
    """
    citation = (citation or "").strip()
    if not citation:
        return {"error": "Citation cannot be empty."}

    detected_type = parse_citation_type(citation)
    mismatch_warning: dict | None = None
    if citation_type == "auto":
        citation_type = detected_type
    elif citation_type != detected_type:
        # Honour the caller's explicit override, but include a warning
        # so confused inputs don't silently return cryptic "not found"
        # messages. Common case: passing citation_type="ecli" for an
        # Aktenzeichen.
        mismatch_warning = {
            "requested_type": citation_type,
            "detected_type": detected_type,
            "message": (
                f"Input looks like '{detected_type}' but citation_type="
                f"'{citation_type}' was forced; results may be empty."
            ),
        }

    if citation_type == "ecli":
        result = _validate_ecli(citation)
    elif citation_type == "law_reference":
        result = _validate_law_reference(citation)
    else:
        result = _validate_file_number(citation)

    if mismatch_warning is not None:
        result["input_type_mismatch"] = mismatch_warning
    return result


__all__ = [
    "ECLI_PATTERN",
    "parse_citation_type",
    "section_variants",
    "validate_citation",
]
