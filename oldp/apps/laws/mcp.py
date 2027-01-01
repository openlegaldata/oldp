"""MCP tools for law book discovery, law section retrieval, and search."""

import logging
import re

from django.db.models import Case, Count, IntegerField, Q, Value, When

from oldp.apps.laws.book_codes import (
    find_books,
    normalize_book_code,
    strip_year,
)
from oldp.apps.laws.models import Law, LawBook
from oldp.apps.mcp.monitoring import log_tool_call
from oldp.apps.mcp.server import MCPToolset
from oldp.apps.mcp.utils import (
    clamp_limit,
    html_to_text,
    is_snippet_request,
    text_snippet,
    with_limit_meta,
)
from oldp.apps.references.services.citation_lookup import section_variants
from oldp.utils.log_privacy import describe_exception

logger = logging.getLogger("oldp.mcp.tools")


def _stored_book_codes(book_code: str) -> list[str]:
    """Return the stored spellings of an accepted book code, any case.

    Book codes are mixed-case ("BranntwMonG", "AufenthG") and the search
    index keeps them as stored, so a case-insensitive user argument has to
    be mapped to the stored spelling before it can filter search results.

    Args:
        book_code: Book code as given by the caller, in any case.

    Returns:
        The distinct stored codes that match case-insensitively (usually
        one), or an empty list when no accepted book has that code.
    """
    return sorted(
        set(
            LawBook.objects.filter(
                code__iexact=book_code.strip(), review_status="accepted"
            ).values_list("code", flat=True)
        )
    )


def _book_not_found(book_code: str) -> dict:
    """Error for an unknown book code, with ``suggestions`` when close codes exist."""
    from oldp.apps.laws.suggestions import suggest_book_codes

    error = {
        "error": f"Law book '{book_code}' not found. Use list_law_books to see available books.",
    }
    suggestions = suggest_book_codes(book_code)
    # "EEG 2023" names the current EEG, which is stored as "EEG 2014": a book
    # with the same code and another year is the most likely one meant.
    base = strip_year(normalize_book_code(book_code))
    if base != normalize_book_code(book_code):
        same_law = [book.code for book in find_books(base)]
        suggestions = same_law + [c for c in suggestions if c not in same_law]
        suggestions = suggestions[: max(5, len(same_law))]
    if suggestions:
        error["suggestions"] = suggestions
    return error


def _find_section(book: LawBook, section: str) -> Law | None:
    """Return the accepted law in ``book`` whose section matches ``section``.

    Only exact (case-insensitive) matches against the spellings from
    :func:`section_variants` count, preferring the earliest variant. A
    substring match would return a wrong section, e.g. "§ 1823" for "823".
    """
    variants = section_variants(section)
    if not variants:
        return None
    query = Q()
    for variant in variants:
        query |= Q(section__iexact=variant)
    candidates = (
        Law.objects.filter(book=book, review_status="accepted")
        .filter(query)
        .select_related("book")
        .order_by("order", "pk")
    )
    rank = {variant.lower(): i for i, variant in enumerate(variants)}
    return min(
        candidates,
        key=lambda law: rank.get(law.section.lower(), len(rank)),
        default=None,
    )


def _section_not_found(book: LawBook, section: str, also_tried=()) -> dict:
    """Not-found error that shows how this book labels its sections.

    Args:
        book: The best-matching book.
        section: Section as given by the caller.
        also_tried: Other books of the same code that lack the section too.
    """
    examples = list(
        Law.objects.filter(book=book, review_status="accepted")
        .order_by("order", "pk")
        .values_list("section", flat=True)[:3]
    )
    hint = (
        f"Pass the bare number (e.g. '20') or use search_laws with "
        f"book_code='{book.code}' to find the section by keyword."
    )
    if examples:
        labels = ", ".join(f"'{label}'" for label in examples)
        hint = f"{book.code} labels its sections like {labels}. {hint}"
    error = {
        "error": f"Law section not found for book='{book.code}', section='{section}'.",
        "hint": hint,
    }
    if also_tried:
        error["also_tried"] = [other.code for other in also_tried]
    return error


# ``list_law_books`` match quality, best first (index = match_rank).
MATCH_LABELS = ["code", "code_prefix", "code_part", "title_word", "title_part"]


class LawTools(MCPToolset):
    """Tools for browsing law books, searching laws, and retrieving law text."""

    @log_tool_call
    def list_law_books(
        self,
        latest_only: bool = True,
        search: str = "",
        limit: int = 50,
    ) -> dict:
        """List available German law books (e.g. BGB, StGB, GG).

        Returns law books with their codes, titles, and section counts.
        Use this to discover what legislation is available before searching
        for specific law sections.

        Args:
            latest_only: Only show latest revisions (default True).
            search: Search book codes and titles. Best matches come first
                (exact code, code prefix, code part, whole word in the
                title, part of a title word); ``match`` on each result says
                which. If ``search`` is exactly a book code, titles that only
                contain it inside a longer word (e.g. "BGBl." for "BGB")
                are left out.
            limit: Maximum results (default 50, max 200). Values above 200
                are clamped; the response then includes
                ``limit_clamped: true`` and the original ``requested_limit``.
        """
        requested_limit = limit
        limit, limit_was_clamped = clamp_limit(limit, maximum=200)
        qs = LawBook.objects.filter(review_status="accepted")

        if latest_only:
            qs = qs.filter(latest=True)
        order = ["-section_count"]
        if search:
            # Apply the OR filter in a single .filter() call so SQL produces
            # one WHERE (code ILIKE %s OR title ILIKE %s) instead of the
            # previous form which chained queryset | queryset and sometimes
            # re-joined the base relation.
            qs = qs.filter(Q(code__icontains=search) | Q(title__icontains=search))
            title_word = r"\b" + re.escape(search) + r"\b"
            qs = qs.annotate(
                match_rank=Case(
                    When(code__iexact=search, then=Value(0)),
                    When(code__istartswith=search, then=Value(1)),
                    When(code__icontains=search, then=Value(2)),
                    When(title__iregex=title_word, then=Value(3)),
                    default=Value(4),
                    output_field=IntegerField(),
                )
            )
            # A search for an exact code ("BGB") otherwise also lists every
            # book whose title cites the Bundesgesetzblatt ("BGBl. I S. ...").
            if qs.filter(match_rank=0).exists():
                qs = qs.filter(match_rank__lt=4)
            order = ["match_rank", "-section_count"]

        # Count the matching books using the un-annotated queryset to avoid
        # a GROUP BY over the (potentially large) Law table. The annotated
        # queryset is only used for the limited result slice.
        total = qs.count()

        # Count only accepted Law rows so the section_count matches what
        # get_law_section / search_laws will actually return (they both
        # filter on review_status="accepted"). Without this filter the
        # section_count would advertise pending / rejected rows that
        # callers cannot retrieve.
        annotated = qs.annotate(
            section_count=Count("law", filter=Q(law__review_status="accepted"))
        ).order_by(*order)

        results = []
        for book in annotated[:limit]:
            item = {
                "id": book.id,
                "code": book.code,
                "title": book.title,
                "slug": book.slug,
                "revision_date": str(book.revision_date),
                "latest": book.latest,
                "section_count": book.section_count,
            }
            if search:
                item["match"] = MATCH_LABELS[book.match_rank]
            results.append(item)

        if not results:
            return with_limit_meta(
                {
                    "results": [],
                    "total": 0,
                    "message": "No law books found. Try broadening your search.",
                },
                requested=requested_limit,
                applied=limit,
                was_clamped=limit_was_clamped,
                maximum=200,
            )

        return with_limit_meta(
            {"total": total, "results": results},
            requested=requested_limit,
            applied=limit,
            was_clamped=limit_was_clamped,
            maximum=200,
        )

    @log_tool_call
    def get_law_section(
        self,
        book_code: str = "",
        section: str = "",
        law_id: int = 0,
        offset: int = 0,
        length: int = 0,
    ) -> dict:
        """Get the full text of a specific law section.

        Retrieve law text by book code and section number, or by law ID.
        For example, get_law_section(book_code="BGB", section="823") returns
        the text of section 823 of the German Civil Code.

        By default the complete, untruncated ``content`` is returned as plain
        text (HTML tags removed, entities decoded, whitespace normalized; one
        line per paragraph or list item). Set ``offset`` and/or ``length`` to
        get a ``snippet`` of that plain text instead (see get_case for the
        snippet fields and pagination via ``next_offset``).

        Args:
            book_code: Law book code (e.g. "BGB", "StGB", "GG"). The common
                abbreviation works even if the book is stored under another
                code ("AO", "SGB V", "BauGB"); the response names the stored
                one.
            section: Section identifier. Accepts bare numbers ("823",
                "20", "16a") or prefixed forms ("§ 823", "§823",
                "Art. 14", "Art 14", "Artikel 1"). The prefix spelling
                does not have to match the book: "Art. 20", "Artikel 20"
                and "20" all find Art 20 GG. Only exact sections match,
                never a longer number that contains the input. The
                ``section`` field on the response is whatever the DB
                stores, which differs by book convention: BGB / StGB /
                ZPO etc. store ``§ N`` (e.g. ``"§ 823"``), article-based
                books store e.g. ``"Art 1"`` (GG) or ``"Art. 6"``
                (DSGVO).
            law_id: Direct law database ID (alternative to book_code+section).
            offset: Start position in plain-text characters (default 0).
            length: Number of plain-text characters to return. 0 (default)
                means "until the end". Leave both at 0 for the full content.
        """
        law = None

        if law_id:
            law = (
                Law.objects.filter(id=law_id, review_status="accepted")
                .select_related("book")
                .first()
            )
        elif book_code and section:
            # A law that was replaced as a whole is stored as two books
            # ("SGB 9" until 2017, "SGB 9 2018" since). The best match comes
            # first; the next one is tried if it lacks the section.
            books = list(find_books(book_code))
            if not books:
                return _book_not_found(book_code)
            for book in books:
                law = _find_section(book, section)
                if law:
                    break
            else:
                return _section_not_found(books[0], section, books[1:])
        else:
            return {
                "error": "Provide either law_id, or both book_code and section.",
            }

        if not law:
            return {
                "error": f"Law section not found for book='{book_code}', section='{section}'.",
            }

        text = html_to_text(law.content)
        snippet = None
        if is_snippet_request(offset, length):
            snippet = text_snippet(text, offset=offset, length=length)
            if "error" in snippet:
                return snippet

        result = {
            "id": law.id,
            "book_code": law.book.code,
            "book_title": law.book.title,
            "section": law.section,
            "title": law.title,
            "slug": law.slug,
            "amtabk": law.amtabk or "",
            "kurzue": law.kurzue or "",
        }
        if snippet is not None:
            result["snippet"] = snippet
        else:
            result["content"] = text
        return result

    @log_tool_call
    def search_laws(
        self,
        query: str,
        book_code: str = "",
        limit: int = 10,
        match_mode: str = "all",
    ) -> dict:
        """Full-text search across law sections via Elasticsearch.

        Returns matching law sections with highlighted snippets. Does NOT
        return full text - use get_law_section to retrieve the complete
        content of a specific section.

        Every word of the query must occur in a section (see ``match_mode``).

        Args:
            query: Search query text (supports Lucene syntax).
            book_code: Optional filter by law book code, any case (e.g.
                "BGB", "BranntwMonG"). An unknown code returns an error
                with ``suggestions`` instead of an empty result.
            limit: Maximum results (default 10, max 50). Values above 50 are
                clamped; the response then includes ``limit_clamped: true``
                and the original ``requested_limit``.
            match_mode: "all" (default): every word and every quoted phrase
                must occur. "most": the words are searched singly and most
                of them must occur (2 of 3, 3 of 5, 7 of 10); quotes are
                ignored and filters stay required. Use it for a long
                keyword list that found nothing. It needs at least three
                words and is not applied to queries with search syntax or a
                file number. The response echoes the applied ``match_mode``.
        """
        from oldp.apps.search.relaxed import invalid_match_mode_error

        if error := invalid_match_mode_error(match_mode):
            return error
        requested_limit = limit
        limit, limit_was_clamped = clamp_limit(limit, maximum=50)

        try:
            from oldp.apps.search.api import SearchQueryBuilder
            from oldp.apps.search.relaxed import (
                match_mode_meta,
                relaxed_text_query,
                text_for_match_mode,
                zero_hit_hint,
            )
            from oldp.apps.search.utils import narrow_to_model, prepare_search_query

            stored_codes = []
            if book_code:
                # ``book_code_exact`` is a keyword field holding the code as
                # stored ("BranntwMonG"), so match it with the stored
                # spelling; upper-casing the argument only found
                # all-uppercase codes like "BGB".
                stored_codes = _stored_book_codes(book_code)
                if not stored_codes:
                    return _book_not_found(book_code)

            def build_sqs(with_text):
                """The search with all filters; ``with_text`` adds the query text."""
                builder = SearchQueryBuilder()
                builder.filter_models([Law])
                builder.filter_review_status("accepted")
                builder.apply_highlight()
                sqs = builder.build()
                if with_text:
                    sqs = sqs.auto_query(prepare_search_query(query))

                # Constrain to the Law index. The custom SearchBackend silently
                # drops the .models() filter applied via filter_models above, so
                # without this guard the query also matches Case documents.
                # Filter-context narrow (not .filter) keeps a navigational lookup
                # ("bgb 123") eligible for the exact-match boost — see
                # narrow_to_model. Mirrors SearchSchemaFilter used by the REST API.
                sqs = narrow_to_model(sqs, "Law")
                if stored_codes:
                    sqs = sqs.filter(book_code_exact__in=stored_codes)
                return sqs

            # One search: strict, or relaxed if the caller asked for "most"
            # and the query allows it. Slice and count inside the block, the
            # queryset is evaluated lazily.
            relaxed_text = text_for_match_mode(match_mode, query)
            total = None
            if relaxed_text:
                sqs = build_sqs(with_text=False)
                with relaxed_text_query(relaxed_text):
                    sliced = list(sqs[:limit])
                    total = sqs.count() if sliced else 0
            else:
                sqs = build_sqs(with_text=True)
                sliced = list(sqs[:limit])
            results = []
            for result in sliced:
                snippets = []
                if hasattr(result, "highlighted") and result.highlighted:
                    snippets = result.highlighted[:3]
                elif hasattr(result, "text") and result.text:
                    snippets = [result.text[:200]]

                results.append(
                    {
                        # result.pk is a string from ES; cast to int so
                        # downstream MCP/REST consumers can pass this id
                        # back into get_law_section(law_id=…) /
                        # get_cases_for_law(law_id=…) without a type
                        # error. Django Law PK is the source of truth.
                        "id": int(result.pk),
                        "title": getattr(result, "title", ""),
                        "book_code": getattr(result, "book_code", ""),
                        "slug": getattr(result, "slug", ""),
                        "snippets": snippets,
                    }
                )

            if not results:
                return with_limit_meta(
                    {
                        "results": [],
                        "total": 0,
                        **match_mode_meta(match_mode, relaxed_text),
                        "message": (
                            f"No laws found for query '{query}'. "
                            "Try different search terms."
                            + zero_hit_hint(match_mode, query)
                        ),
                    },
                    requested=requested_limit,
                    applied=limit,
                    was_clamped=limit_was_clamped,
                    maximum=50,
                )

            # Single ES count round-trip, only if we got results.
            if total is None:
                total = sqs.count()
            response = {
                "total": total,
                **match_mode_meta(match_mode, relaxed_text),
                "results": results,
            }
            return with_limit_meta(
                response,
                requested=requested_limit,
                applied=limit,
                was_clamped=limit_was_clamped,
                maximum=50,
            )

        except Exception as exc:
            from oldp.apps.search.utils import is_search_backend_timeout

            logger.warning(
                "mcp_tool_search_failed tool=search_laws error=%s",
                describe_exception(exc),
            )
            if is_search_backend_timeout(exc):
                return {
                    "error": (
                        "Search timed out while warming caches. "
                        "Retry the same query in a few seconds."
                    ),
                    "retryable": True,
                    "hint": (
                        "First-touch queries on large result sets read "
                        "ES segments from disk; the same query is "
                        "sub-100ms on the next attempt."
                    ),
                }
            return {
                "error": (
                    "Search is temporarily unavailable. Use get_law_section "
                    "with book_code and section to retrieve specific law text."
                ),
                "retryable": False,
            }
