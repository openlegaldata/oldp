"""Opt-in search for documents that contain most, not all, words of a query.

The search requires every word of a query (``default_operator`` AND) and
every quoted phrase as written. That is right for a person typing two or
three words, but language-model clients send lists of seven and more
keywords, and about four in ten of their searches found nothing: each
further word removes documents until none is left.

The MCP search tools therefore take ``match_mode``. ``"all"`` (the default)
is the strict search. ``"most"`` matches the text as single words of which
most must occur (:data:`MINIMUM_SHOULD_MATCH`). Nothing is relaxed without
the caller asking for it: a strict search without a hit only returns a hint
that ``"most"`` exists (:func:`zero_hit_hint`).

Only code that enters :func:`relaxed_text_query` is affected. The web
search and the REST search never do, so their queries are built as before.

The relaxed text travels to the search backend in a context variable: Haystack
has no way to pass a per-query option through a ``SearchQuerySet``, and the
text must not go through the query string, where it would be combined with
the filters under one operator.
"""

import contextvars
import re
from contextlib import contextmanager

from oldp.apps.search.utils import prepare_search_query

#: Elasticsearch ``minimum_should_match``: up to two words must all occur,
#: of more words 70% (3 -> 2, 5 -> 3, 7 -> 4, 10 -> 7).
MINIMUM_SHOULD_MATCH = "2<70%"

#: Fewer words cannot be relaxed: "2<70%" would require all of them again.
MIN_WORDS = 3

MATCH_ALL = "all"
MATCH_MOST = "most"
MATCH_MODES = (MATCH_ALL, MATCH_MOST)

ZERO_HIT_HINT = (
    'Every word of the query must occur in a document (match_mode="all"). '
    'Retry with match_mode="most" to get documents that contain most of the '
    "words, or use fewer, more specific terms."
)
NOT_APPLIED_NOTE = (
    'match_mode="most" was not applied, all terms were required: it needs at '
    "least three words (or a quoted phrase) and a query without search "
    "syntax (OR, NOT, exclusions, field queries, wildcards) or file number."
)

_relaxed_text = contextvars.ContextVar("oldp_search_relaxed_text", default=None)

_WORD_RE = re.compile(r"\w[\w\-./§]*", re.UNICODE)
#: Field queries, wildcards, grouping, boosts and exclusions: the caller
#: wrote search syntax on purpose, so its query is not rewritten.
_SYNTAX_RE = re.compile(r"(?:^|\s)[-+!]\w|\w:\S|[*?()\[\]{}^~]|\b(?:OR|NOT)\b")
#: A file number ("VI ZR 123/22", "2 C 63.11"): the caller looks for one
#: decision. Documents that merely contain "VI" and "ZR" are no answer.
_FILE_NUMBER_RE = re.compile(r"\d\s?[/.]\s?\d{2,4}\b")


def relaxed_query_text(query: str) -> str | None:
    """The text for a ``"most"`` search of ``query``, or ``None`` if there is none.

    Args:
        query: The search query as the caller gave it.

    Returns:
        The words of the query without stopwords, phrase quotes and the
        ``AND`` keyword. ``None`` if the query uses search syntax (field
        queries, wildcards, ``OR``/``NOT``, exclusions), if it contains a
        file number (a lookup of one decision), or if a relaxed
        search could not find more than the strict one: fewer than
        :data:`MIN_WORDS` words and no quoted phrase.
    """
    prepared = prepare_search_query(query)
    if not prepared or prepared.count('"') % 2 == 1:
        return None
    has_phrase = bool(re.search(r'"[^"]*\s[^"]*"', prepared))
    unquoted = prepared.replace('"', " ")
    if _SYNTAX_RE.search(unquoted) or _FILE_NUMBER_RE.search(unquoted):
        return None
    words = [word for word in _WORD_RE.findall(unquoted) if word != "AND"]
    if len(words) < 2 or (len(words) < MIN_WORDS and not has_phrase):
        return None
    return " ".join(words)


@contextmanager
def relaxed_text_query(text: str):
    """Run the searches inside the block as relaxed searches for ``text``.

    The ``SearchQuerySet`` evaluated inside must carry the filters only, not
    the text (no ``auto_query``): the backend adds the text itself. A
    queryset is evaluated lazily, so slicing and counting must both happen
    inside the block.

    Args:
        text: Words to search for, from :func:`relaxed_query_text`.
    """
    token = _relaxed_text.set(text)
    try:
        yield
    finally:
        _relaxed_text.reset(token)


def current_relaxed_text() -> str | None:
    """The text of the relaxed search in progress, or ``None``."""
    return _relaxed_text.get()


def relaxed_text_clause(content_field: str, text: str) -> dict:
    """Elasticsearch query for most of the words of ``text`` in the document."""
    return {
        "match": {
            content_field: {
                "query": text,
                "operator": "or",
                "minimum_should_match": MINIMUM_SHOULD_MATCH,
            }
        }
    }


def invalid_match_mode_error(match_mode) -> dict | None:
    """Tool error for an unknown ``match_mode``, or ``None`` if it is valid."""
    if match_mode in MATCH_MODES:
        return None
    return {
        "error": (
            f"Invalid match_mode '{match_mode}'. Use one of: {', '.join(MATCH_MODES)}."
        ),
    }


def text_for_match_mode(match_mode: str, query: str) -> str | None:
    """The relaxed text to search for, or ``None`` for a strict search.

    Args:
        match_mode: ``"all"`` or ``"most"``, as the caller asked.
        query: The search query as the caller gave it.

    Returns:
        The words for :func:`relaxed_text_query` if the caller asked for
        ``"most"`` and the query can be relaxed, else ``None``.
    """
    return relaxed_query_text(query) if match_mode == MATCH_MOST else None


def match_mode_meta(match_mode: str, relaxed_text: str | None) -> dict:
    """Response fields that say how the query was matched.

    ``match_mode`` is the mode that was applied. If the caller asked for
    ``"most"`` and the query could not be relaxed, a note says why.
    """
    if relaxed_text:
        return {"match_mode": MATCH_MOST}
    meta = {"match_mode": MATCH_ALL}
    if match_mode == MATCH_MOST:
        meta["match_mode_note"] = NOT_APPLIED_NOTE
    return meta


def zero_hit_hint(match_mode: str, query: str) -> str:
    """Hint for a strict search without a hit, empty if ``"most"`` cannot help."""
    if match_mode == MATCH_ALL and relaxed_query_text(query):
        return " " + ZERO_HIT_HINT
    return ""
