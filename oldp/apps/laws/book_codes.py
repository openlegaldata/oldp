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
_SGB_WRITTEN_RE = re.compile(
    r"^(?:(\w+) buch (?:des )?sozialgesetzbuch(?:s|es)?|sozialgesetzbuch (\w+) buch)$"
)

#: "Markengesetzes" -> "Markengesetz", "Strafgesetzbuch(e)s" -> "Strafgesetzbuch"
_GENITIVE_RE = re.compile(r"(gesetz(?:buch)?)e?s$", re.IGNORECASE)

#: Year that tells apart several laws of the same name ("GKG 2004").
_YEAR_SUFFIX_RE = re.compile(r" ([0-9]{4})$")

#: SGB IX was replaced as a whole (and renumbered) by the BTHG on this date.
#: The old and the new text are stored as separate books.
SGB_IX_REFORM = datetime.date(2018, 1, 1)

#: Cited abbreviation or name -> stored code, for federal law whose stored code
#: cannot be derived from the cited one. Keys are lower case, with "ss" for "ß"
#: and without a genitive ending. A code without its year suffix ("FeV" for
#: "FeV 2010") leaves the choice between several laws to the lookup.
#:
#: Only unambiguous names belong here: "LBG" or "SchulG" exist in several
#: federal states and must stay unresolved unless the state is known. "HWG" is
#: both the Heilmittelwerbegesetz and the water act of Hesse. "EGBGB" is missing
#: because the stored book has only the "§" sections of some of its articles, so
#: a citation would link to the wrong provision.
BOOK_CODE_ALIASES = {
    # Abbreviations
    "alg ii-v": "AlgIIV 2008",
    "asylg": "AsylVfG 1992",
    "baugb": "BBauG",
    "ds-gvo": "DSGVO",
    "efzg": "EntgFG",
    "eggvg": "GVGEG",
    "eghgb": "HGBEG",
    "egstgb": "StGBEG",
    "egvvg": "VVGEG",
    "egzpo": "ZPOEG",
    "heizkv": "HeizkostenV",
    "hpflg": "HaftPflG",
    "jbeitrg": "JBeitrO",
    "kug": "KunstUrhG",
    "kwg": "KredWG",
    "lwvg": "LwVfG",
    "schkg": "BeratungsG",
    "stag": "RuStAG",
    "stbo": "StBerG",
    "uvg": "UhVorschG",
    "versg": "VersammlG",
    "weg": "WoEigG",
    "wpflg": "WehrPflG",
    "wpo": "WiPrO",
    "zdg": "ErsDiG",
    "ärzte-zv": "ZO-Ärzte",
    "zahnärzte-zv": "ZO-Zahnärzte",
    # Names that differ from the stored title
    "arzneimittelgesetz": "AMG",
    "asylverfahrensgesetz": "AsylVfG 1992",
    "aufenthaltsgesetz": "AufenthG",
    "baugesetzbuch": "BBauG",
    "baunutzungsverordnung": "BauNVO",
    "beamtenrechtsrahmengesetz": "BRRG",
    "beamtenstatusgesetz": "BeamtStG",
    "bundeslaufbahnverordnung": "BLV",
    "bundesversorgungsgesetz": "BVG",
    "bundesvertriebenengesetz": "BVFG",
    "bürgerlichen gesetzbuch": "BGB",
    "fahrerlaubnis-verordnung": "FeV",
    "fahrerlaubnisverordnung": "FeV",
    "gmbh-gesetz": "GmbHG",
    "grundgesetz": "GG",
    "handwerksordnung": "HwO",
    "infektionsschutzgesetz": "IfSG",
    "krankenhausentgeltgesetz": "KHEntgG",
    "krankenhausfinanzierungsgesetz": "KHG",
    "markengesetz": "MarkenG",
    "rechtsanwaltsvergütungsgesetz": "RVG",
    "soldatengesetz": "SG",
    "strafprozessordnung": "StPO",
    "versicherungsvertragsgesetz": "VVG",
    "wasserhaushaltsgesetz": "WHG",
    "zivilprozessordnung": "ZPO",
}


def normalize_book_code(code: str) -> str:
    """Collapse whitespace, including the no-break spaces common in judgments."""
    return re.sub(r"\s+", " ", code or "").strip()


def strip_year(code: str) -> str:
    """Stored code without its year suffix: ``"GKG 2004"`` -> ``"GKG"``."""
    return _YEAR_SUFFIX_RE.sub("", code)


def is_later_law(code: str, cited: str, on_date: datetime.date | None) -> bool:
    """Whether the stored ``code`` names a law from after ``on_date``.

    A decision of 2001 that cites the "GKG" does not mean the "GKG 2004", whose
    sections are numbered differently. Never true if the citation itself states
    the year, if the date is unknown, or for codes without a year suffix.

    Args:
        code: Stored law book code.
        cited: Law book code as cited.
        on_date: Date of the citing document.
    """
    match = _YEAR_SUFFIX_RE.search(code)
    if match is None or on_date is None or match.group(1) in cited:
        return False
    return int(match.group(1)) > on_date.year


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
        number = _ORDINALS.get(match.group(1) or match.group(2))

    if number == 9 and (on_date is None or on_date >= SGB_IX_REFORM):
        candidates.append("SGB 9 2018")
    elif number is not None:
        candidates.append(f"SGB {number}")

    base_form = _GENITIVE_RE.sub(r"\1", normalized)
    if base_form != normalized:
        candidates.append(base_form)  # may be the stored title
    alias = BOOK_CODE_ALIASES.get(base_form.lower().replace("ß", "ss"))
    if alias is not None:
        candidates.append(alias)

    return candidates


def find_books(code: str, on_date: datetime.date | None = None, queryset=None):
    """Yield the law books the cited ``code`` may mean, best match first.

    Tries every candidate code as it is, then with a year suffix ("UWG" is
    stored as "UWG 2004"; the newest one comes first if there are several).
    Laws from after ``on_date`` are left out, see :func:`is_later_law`.

    More than one book matches when a law was replaced as a whole and both
    texts are stored: "SGB 9" is the text until 2017, "SGB 9 2018" the current
    one. A caller that looks for a section can try the next book if the first
    does not have it.

    Args:
        code: Law book code as cited.
        on_date: Date of the citing document.
        queryset: ``LawBook`` queryset to search. Defaults to the latest
            accepted revisions.

    Yields:
        ``LawBook`` objects, each one once.
    """
    if queryset is None:
        from oldp.apps.laws.models import LawBook

        queryset = LawBook.objects.filter(latest=True, review_status="accepted")

    seen = set()
    candidates = book_code_candidates(code, on_date)
    for condition in (
        lambda c: Q(code__iexact=c),
        lambda c: Q(code__iregex=rf"^{re.escape(c)} [0-9]{{4}}$"),
    ):
        for candidate in candidates:
            for book in queryset.filter(condition(candidate)).order_by(
                "-revision_date"
            ):
                if book.pk not in seen and not is_later_law(book.code, code, on_date):
                    seen.add(book.pk)
                    yield book


def find_book(code: str, on_date: datetime.date | None = None, queryset=None):
    """The latest accepted revision of the law book cited as ``code``.

    The first match of :func:`find_books`.

    Args:
        code: Law book code as cited.
        on_date: Date of the citing document.
        queryset: ``LawBook`` queryset to search. Defaults to the latest
            accepted revisions.

    Returns:
        A ``LawBook`` or ``None``.
    """
    return next(find_books(code, on_date, queryset), None)
