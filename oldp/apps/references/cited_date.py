"""Read the decision date that a judgment states in front of a file number.

German citations name the decision date right before the file number:
"BGH, Urteil vom 9. August 2022 - VI ZR 1244/20". File numbers alone are not
unique (every court counts its own, and one proceeding can have several
decisions), but file number plus date almost always is.
"""

import datetime
import html
import re

_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mär": 3,
    "mrz": 3,
    "apr": 4,
    "mai": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "okt": 10,
    "nov": 11,
    "dez": 12,
}

#: How much text in front of the citation is looked at.
CONTEXT_LENGTH = 80

# Anchored at the end: only a date directly in front of the file number counts.
# Anything else in between means the date belongs to another citation.
_DATE_BEFORE_RE = re.compile(
    r"(?<!\d)(\d{1,2})\.\s*(?:(\d{1,2})\.|([A-Za-zä]{3,9})\.?)\s*(\d{4})"
    r"(?:\s|[-‐-―−,;:(]|Az\.?|Aktenzeichen)*$"
)
_TAG_RE = re.compile(r"<[^>]*>")


def cited_date_before(text: str) -> datetime.date | None:
    """Date stated at the very end of ``text``, the text before a citation.

    Args:
        text: Plain text that precedes the file number.

    Returns:
        The date, or ``None`` if the text does not end with a valid one.
    """
    match = _DATE_BEFORE_RE.search(text[-CONTEXT_LENGTH:])
    if match is None:
        return None
    day, month_number, month_name, year = match.groups()
    month = (
        int(month_number) if month_number else _MONTHS.get(month_name[:3].lower(), 0)
    )
    try:
        return datetime.date(int(year), month, int(day))
    except ValueError:
        return None


def cited_date_before_offset(content: str, offset: int) -> datetime.date | None:
    """Like :func:`cited_date_before`, for a raw HTML offset in ``content``."""
    raw = content[max(0, offset - 4 * CONTEXT_LENGTH) : offset]
    # The window may start inside a tag: drop the cut-off rest of it.
    if 0 <= raw.find(">") < (raw.find("<") if "<" in raw else len(raw)):
        raw = raw[raw.find(">") + 1 :]
    return cited_date_before(html.unescape(_TAG_RE.sub(" ", raw)))
