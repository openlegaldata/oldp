"""Helpers for looking up unassigned references by their citation text."""

import hashlib
import itertools
import re


def unassigned_hash(text: str) -> str:
    """``Reference.to_hash`` of an unassigned reference with this text."""
    return hashlib.md5(f"unassigend/{text}".encode()).hexdigest()


def spacing_variants(text: str) -> set[str]:
    """``text`` with every mix of normal and no-break spaces (up to 5 spaces)."""
    parts = text.split()
    if len(parts) > 6:
        return {" ".join(parts), "\xa0".join(parts)}
    return {
        "".join(itertools.chain(*zip(parts, (*gaps, ""))))
        for gaps in itertools.product(" \xa0", repeat=len(parts) - 1)
    }


def normalize_citation(text: str) -> str:
    """Citation text with single normal spaces."""
    return " ".join(text.split())


def citation_hash(text: str) -> str:
    """Key of a citation text that ignores spacing."""
    return hashlib.md5(normalize_citation(text).encode()).hexdigest()


#: Kinds returned by :func:`citation_kind`.
LAW, CASE, REPORTER = "law", "case", "reporter"

_LAW_RE = re.compile(r"§|\bArt(?:\.|ikel|\b)")
_REPORTER_RE = re.compile(
    r"^(?:BGHZ|BGHSt|BVerfGE|BVerfGK|BVerwGE|BSGE|BFHE|BFH/NV|BAGE|BStBl|NJW|NVwZ|NZA"
    r"|NStZ|NZS|NJOZ|GRUR|ZIP|MDR|FamRZ|VersR|DVBl|DÖV|InfAuslR|BeckRS|juris"
    r"|[A-Z][A-Za-zÄÖÜäöü/-]{1,11}\s+\d{4},\s*\d+)"
)


def citation_kind(text: str) -> str:
    """Rough kind of an unassigned citation, for the wording in the UI.

    Returns:
        ``"law"`` for provisions, ``"reporter"`` for places in journals and
        reporters ("NJW 2008, 63"), else ``"case"``.
    """
    text = normalize_citation(text)
    if _LAW_RE.search(text):
        return LAW
    if _REPORTER_RE.match(text):
        return REPORTER
    return CASE
