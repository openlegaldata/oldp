"""Helpers for looking up unassigned references by their citation text."""

import hashlib
import itertools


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
