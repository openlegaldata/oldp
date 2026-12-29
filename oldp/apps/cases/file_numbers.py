"""Other spellings of a file number (Aktenzeichen) to look up.

A file number is stored the way its source writes it. People and language
models write it as it appears in a citation, which often differs:

* The Bundesverwaltungsgericht and the Berlin administrative courts write the
  year after a dot (``2 C 63.11``); most sources, and so most stored numbers,
  use a slash (``2 C 63/11``).
* Berlin courts put the court type into the number (``VG 2 K 242.23``).
* A citation names the court first (``BGH X ZR 107/16``, ``OLG Hamm, 1 U
  5/20``) or is a whole reference (``BGH, Urteil vom 12.03.2019 - VI ZR
  1/18``).

:func:`file_number_variants` lists the spellings to try, the given one first.
All lookups stay exact matches on the indexed column, so a variant can never
match a longer or shorter number.
"""

import re

from django.db.models import Q

#: Courts whose abbreviation alone names them.
_SINGLE_COURTS = (
    "BGH|BVerfG|BVerwG|BFH|BSG|BAG|BPatG|BayObLG|BayVGH|BayVerfGH|KG|EuGH|EuG|GmS-OGB"
)
#: Court types that are followed by a place ("OLG Hamm", "VG Frankfurt (Oder)").
_COURT_TYPES = "OLG|OVG|VGH|LAG|LSG|LG|AG|VG|SG|FG|ArbG|VerfGH|VerfG|StGH|AGH"
_PLACE = (
    r"[A-ZÄÖÜ][\w.\-]*"
    r"(?:\s+(?:am\s+Main|an\s+der\s+Oder|a\.\s?M\.|a\.\s?d\.\s?\w+|i\.\s?Br\.|\([^)]*\)))?"
)
_COURT_PREFIX_RE = re.compile(
    rf"^(?P<court>(?:{_SINGLE_COURTS})|(?:{_COURT_TYPES})\s+{_PLACE})"
    r"\s*[,:]?\s+(?P<rest>\S.*)$"
)
#: Berlin writes the court type into the number itself: "VG 2 K 242.23",
#: "OVG 10 S 5.20". Some sources store it without.
_BARE_COURT_TYPE_RE = re.compile(rf"^(?:{_COURT_TYPES})\s+(?=\d)")
#: "..., Urteil vom 12.03.2019 - VI ZR 1/18": the number follows the last dash.
_AFTER_DASH_RE = re.compile(r"^.+\s[-–—]\s+(?P<rest>[^-–—]*\d[./]\d{2,4}\b.*)$")
#: "Az." or "Az.:" in front of the number.
_AZ_RE = re.compile(r"^(?:Az\.?|Aktenzeichen):?\s+", re.IGNORECASE)
#: Register number and year at the end: "63/11", "63.11", "242.23 A".
_YEAR_SEPARATOR_RE = re.compile(r"(?<=\d)([./])(?=\d{2}(?:\d{2})?(?:\s+[A-Z]{1,3})?$)")

#: Upper bound for the spellings of one lookup (each is one index probe).
MAX_VARIANTS = 6


def normalize_file_number(text: str) -> str:
    """Collapse whitespace (also no-break spaces) and drop wrapping punctuation."""
    return re.sub(r"\s+", " ", text or "").strip(" ,;.")


def split_court_prefix(text: str) -> tuple[str | None, str]:
    """Split a leading court name off a file number.

    Args:
        text: A file number, maybe with the court in front.

    Returns:
        ``(court, file_number)``. ``court`` is ``None`` when the text does not
        start with a court name; the text is then returned unchanged.
    """
    match = _COURT_PREFIX_RE.match(text)
    if match is None or not re.search(r"\d", match["rest"]):
        return None, text
    return match["court"], match["rest"]


def _swap_year_separator(file_number: str) -> str | None:
    """``2 C 63.11`` <-> ``2 C 63/11``; ``None`` if there is no such ending."""
    match = _YEAR_SEPARATOR_RE.search(file_number)
    if match is None:
        return None
    other = "/" if match.group(1) == "." else "."
    return file_number[: match.start()] + other + file_number[match.end() :]


def file_number_variants(text: str) -> list[str]:
    """Spellings to look a file number up under, the given one first.

    Args:
        text: A file number as a user or a citation writes it.

    Returns:
        Distinct spellings, at most :data:`MAX_VARIANTS`. Empty for empty
        input.
    """
    given = normalize_file_number(text)
    if not given:
        return []

    bases = [given]
    current = _AZ_RE.sub("", given)
    if match := _AFTER_DASH_RE.match(current):
        current = normalize_file_number(match["rest"])
    bases.append(current)
    bases.append(split_court_prefix(current)[1])
    bases.append(_BARE_COURT_TYPE_RE.sub("", current))

    variants: list[str] = []
    for base in bases:
        for variant in (base, _swap_year_separator(base)):
            if variant and variant.lower() not in (v.lower() for v in variants):
                variants.append(variant)
    return variants[:MAX_VARIANTS]


def file_number_q(variants: list[str]) -> Q:
    """Exact, case-insensitive match on any of the spellings."""
    query = Q()
    for variant in variants:
        query |= Q(file_number__iexact=variant)
    return query


def cited_court(text: str) -> str | None:
    """The court a citation names before its file number, if any."""
    current = _AZ_RE.sub("", normalize_file_number(text))
    court, _ = split_court_prefix(current)
    return court


def is_court(court, name: str) -> bool:
    """Whether ``name`` (as cited, e.g. "BGH", "OLG Hamm") names ``court``."""
    if court is None or not name:
        return False
    wanted = re.sub(r"[\s,.]+", " ", name).strip().lower()
    known = [court.code or "", court.name or ""]
    known += (getattr(court, "aliases", "") or "").splitlines()
    return any(re.sub(r"[\s,.]+", " ", k).strip().lower() == wanted for k in known)
