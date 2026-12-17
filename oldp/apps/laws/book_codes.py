"""Resolve the way a law book is *cited* to the code it is *stored* under.

Books ingested from gesetze-im-internet.de keep that site's internal codes,
which often differ from the abbreviation used in practice: the Abgabenordnung
is cited as "AO" but stored as "AO 1977", "SGB V" is stored as "SGB 5" and
"BauGB" as "BBauG". A lookup by exact code therefore fails for some of the
most-cited statutes.

:func:`book_code_candidates` turns a cited code into the codes to try, best
first. :func:`find_book` runs them against the database. Both the reference
resolver and the citation lookups (REST, MCP) use this module, so a statute
that resolves in one place resolves in all of them.
"""

import datetime
import re

from django.db.models import Q

#: Arabic numbers of the books of the Sozialgesetzbuch ("SGB V" -> "SGB 5").
_ROMAN = {
    "i": 1,
    "ii": 2,
    "iii": 3,
    "iv": 4,
    "v": 5,
    "vi": 6,
    "vii": 7,
    "viii": 8,
    "ix": 9,
    "x": 10,
    "xi": 11,
    "xii": 12,
    "xiv": 14,
}

_ORDINALS = {
    "erstes": 1,
    "zweites": 2,
    "drittes": 3,
    "viertes": 4,
    "fünftes": 5,
    "sechstes": 6,
    "siebtes": 7,
    "siebentes": 7,
    "achtes": 8,
    "neuntes": 9,
    "zehntes": 10,
    "elftes": 11,
    "zwölftes": 12,
    "vierzehntes": 14,
}

_SGB_ROMAN_RE = re.compile(r"^sgb[ -]?([ivx]+)$")
_SGB_WRITTEN_RE = re.compile(r"^(\w+) buch (?:des )?sozialgesetzbuch(?:s|es)?$")

#: SGB IX was replaced as a whole (and renumbered) by the BTHG on this date.
#: The old and the new text are stored as separate books.
SGB_IX_REFORM = datetime.date(2018, 1, 1)

#: Cited abbreviation (lower case) -> stored code, for federal law whose stored
#: code cannot be derived from the cited one. Only unambiguous abbreviations
#: belong here: "LBG" or "SchulG" exist in several federal states and must stay
#: unresolved unless the state is known.
BOOK_CODE_ALIASES = {
    "asylg": "AsylVfG 1992",
    "aufenthaltsgesetz": "AufenthG 2004",
    "aufenthaltsgesetzes": "AufenthG 2004",
    "baugb": "BBauG",
    "bürgerlichen gesetzbuchs": "BGB",
    "bürgerlichen gesetzbuches": "BGB",
    "ds-gvo": "DSGVO",
    "efzg": "EntgFG",
    "egbgb": "BGBEG",
    "eggvg": "GVGEG",
    "eghgb": "HGBEG",
    "egstgb": "StGBEG",
    "egzpo": "ZPOEG",
    "grundgesetz": "GG",
    "grundgesetzes": "GG",
    "hpflg": "HaftPflG",
    "jbeitrg": "JBeitrO",
    "kwg": "KredWG",
    "stag": "RuStAG",
    "stbo": "StBerG",
    "weg": "WoEigG",
    "wpo": "WiPrO",
    "ärzte-zv": "ZO-Ärzte",
    "zahnärzte-zv": "ZO-Zahnärzte",
}


def normalize_book_code(code: str) -> str:
    """Collapse whitespace, including the no-break spaces common in judgments."""
    return re.sub(r"\s+", " ", code or "").strip()


def book_code_candidates(code: str, on_date: datetime.date | None = None) -> list[str]:
    """Codes a cited law book may be stored under, best match first.

    Args:
        code: Law book code as cited, e.g. ``"SGB V"`` or ``"BauGB"``.
        on_date: Date of the citing document. Only matters for SGB IX, whose
            sections were renumbered in 2018. Without a date the current text
            is assumed.

    Returns:
        The normalised code itself, followed by known alternatives. Empty for
        an empty ``code``.
    """
    normalized = normalize_book_code(code)
    if not normalized:
        return []

    candidates = [normalized]
    key = normalized.lower()

    number = None
    if match := _SGB_ROMAN_RE.match(key):
        number = _ROMAN.get(match.group(1))
    elif match := _SGB_WRITTEN_RE.match(key):
        number = _ORDINALS.get(match.group(1))

    if number == 9 and (on_date is None or on_date >= SGB_IX_REFORM):
        candidates.append("SGB 9 2018")
    elif number is not None:
        candidates.append(f"SGB {number}")

    if key in BOOK_CODE_ALIASES:
        candidates.append(BOOK_CODE_ALIASES[key])

    return candidates


def find_book(code: str, on_date: datetime.date | None = None, queryset=None):
    """The latest accepted revision of the law book cited as ``code``.

    Tries every candidate code as it is, then with a year suffix ("UWG" is
    stored as "UWG 2004"; the newest one wins if there are several).

    Args:
        code: Law book code as cited.
        on_date: Date of the citing document, see :func:`book_code_candidates`.
        queryset: ``LawBook`` queryset to search. Defaults to the latest
            accepted revisions.

    Returns:
        A ``LawBook`` or ``None``.
    """
    if queryset is None:
        from oldp.apps.laws.models import LawBook

        queryset = LawBook.objects.filter(latest=True, review_status="accepted")

    candidates = book_code_candidates(code, on_date)
    for condition in (
        lambda c: Q(code__iexact=c),
        lambda c: Q(code__iregex=rf"^{re.escape(c)} [0-9]{{4}}$"),
    ):
        for candidate in candidates:
            book = (
                queryset.filter(condition(candidate)).order_by("-revision_date").first()
            )
            if book is not None:
                return book
    return None
