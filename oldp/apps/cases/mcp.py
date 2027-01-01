"""MCP tools for case search, filtering, retrieval, and statistics."""

import datetime
import logging

from django.conf import settings
from django.db.models import Count, Q
from django.db.models.functions import TruncMonth, TruncYear

from oldp.apps.cases.file_numbers import file_number_q, file_number_variants
from oldp.apps.cases.models import Case
from oldp.apps.courts.mcp import JURISDICTION_ALIASES, resolve_jurisdiction
from oldp.apps.courts.models import Court, State
from oldp.apps.mcp.monitoring import log_tool_call
from oldp.apps.mcp.server import MCPToolset
from oldp.apps.mcp.utils import (
    clamp_limit,
    html_to_text,
    is_snippet_request,
    text_snippet,
    with_limit_meta,
)
from oldp.utils.log_privacy import describe_exception
from oldp.utils.statement_timeout import is_statement_timeout, statement_timeout

logger = logging.getLogger("oldp.mcp.tools")

# Returned (and logged) when a client still passes the removed ``full_text``
# argument of get_case. The argument is accepted and ignored so existing
# clients keep working; drop it after the deprecation period.
FULL_TEXT_DEPRECATION_WARNING = (
    "The 'full_text' parameter of get_case is deprecated and ignored: content "
    "is no longer truncated and is always returned in full. Omit 'full_text'; "
    "use 'offset'/'length' to read the plain text in snippets instead."
)

# Some upstream extractors mis-parse dates and produce case records
# whose `date` is years in the future (e.g. 2026 / 2027 / 2029 entries
# appearing in a 2024 deploy). Filter those out at the MCP boundary so
# consumers never see polluted aggregates, ordered lists, or "newest"
# results. A small grace period accommodates embargoed publications.
MAX_FUTURE_DAYS = 14


def _future_date_cutoff():
    return datetime.date.today() + datetime.timedelta(days=MAX_FUTURE_DAYS)


def _norm_court(code):
    """Normalize the placeholder "unknown" court code to ``None``.

    ~2% of cases have an unresolved court whose code is the literal string
    "unknown" (ingestion artefact, audit A4). Returning ``None`` instead
    lets API/MCP consumers branch on a real null rather than mistaking
    "unknown" for an actual court. The ingestion-side fix now resolves the
    court from the ECLI before defaulting to "unknown" (see CourtResolver /
    the assign_court step), and the existing rows were backfilled; this guard
    still stops any residual placeholder from leaking into search results.
    """
    return None if (code or "").strip().lower() == "unknown" else code


# Accepted values for search_cases(sort=...).
SEARCH_SORTS = ("relevance", "date", "most_cited")


def _match_quality(score, max_score):
    """Bin an ES relevance score into ``high`` / ``medium`` / ``low``.

    Relative to the top hit's score (``max_score``) so it's meaningful
    per-query — ES scores aren't comparable across queries. Lets an agent
    see where relevance drops off and decide whether to trust a hit or keep
    digging (search-improvements.md B6). Returns ``None`` when there is no
    usable score (e.g. results are sorted by date/citations, not relevance).
    """
    if not score or not max_score or max_score <= 0:
        return None
    ratio = score / max_score
    if ratio >= 0.66:
        return "high"
    if ratio >= 0.33:
        return "medium"
    return "low"


def case_file_numbers(case_ids) -> dict:
    """Map case ids to file numbers (Aktenzeichen) in one query.

    The search index has no file number field; search results look it up
    here so they carry the same identifier as the database-backed tools.
    """
    case_ids = list(case_ids)
    if not case_ids:
        return {}
    return dict(Case.objects.filter(id__in=case_ids).values_list("id", "file_number"))


def exclude_future_dated_cases(qs, date_field="date"):
    """Drop cases whose date is more than MAX_FUTURE_DAYS in the future.

    The single-case retrieval tool (`get_case`) deliberately does NOT
    use this — if a user asks for a specific id they should see what's
    in the database. Use this for listings, aggregates, and citation
    walks where the bogus rows just pollute results.

    This is the **ORM** variant (Django ``QuerySet``). For a Haystack
    ``SearchQuerySet`` on the keyword-search path use
    :func:`narrow_exclude_future_dated_cases` instead — a scoring
    ``.filter`` there corrupts the exact-match boost (see that function).
    """
    return qs.filter(**{f"{date_field}__lte": _future_date_cutoff()})


def narrow_exclude_future_dated_cases(sqs, date_field="date"):
    """Exclude future-dated cases from a ``SearchQuerySet`` via a
    FILTER-context narrow (ES ``bool.filter``), not a scoring ``.filter``.

    On the keyword-search path the date cutoff MUST be a ``.narrow`` and not
    ``sqs.filter(date__lte=…)``: Haystack serialises a ``.filter`` into the
    main scoring query string (``(<query>) AND date:[* TO …]``), and the
    custom ``SearchBackend`` feeds that whole string into the
    ``exact_matches`` ``match_phrase`` boost. The trailing ``AND date:…``
    then stops the boost matching a doc's stored handle — so a file-number /
    ECLI lookup no longer ranks the case that *has* that number (the case
    body rarely repeats its own Aktenzeichen, so the boost is the only thing
    that surfaces it). Mirrors the ``.narrow`` clamps in
    :func:`oldp.apps.search.utils.narrow_to_model`.

    The narrow string mirrors Haystack's own ``date__lte`` serialization
    (``date:[* TO "<cutoff>T00:00:00"]``) so the filtering semantics are
    identical; it just lives in filter context instead of the scoring query.
    """
    cutoff = _future_date_cutoff().isoformat()
    return sqs.narrow('%s:[* TO "%sT00:00:00"]' % (date_field, cutoff))


class CaseTools(MCPToolset):
    """Tools for searching, filtering, and retrieving court cases."""

    @log_tool_call
    def search_cases(
        self,
        query: str,
        court_code: str = "",
        start_date: str = "",
        end_date: str = "",
        decision_type: str = "",
        cited_law_book: str = "",
        cited_law_section: str = "",
        cited_case_id: int = 0,
        sort: str = "relevance",
        limit: int = 10,
        match_mode: str = "all",
    ) -> dict:
        """Full-text search for German court cases via Elasticsearch.

        Returns matching cases (with ``file_number``) and highlighted
        snippets. Does NOT return full case text - use get_case to retrieve
        complete content.

        Every word of the query must occur in a case, so a few precise terms
        work better than a long list (see ``match_mode``).

        The citation filters compose with ``query`` so you can answer
        "cases citing § 823 BGB that mention 'Mietrecht'" in one call —
        pass ``query="Mietrecht"`` together with ``cited_law_book="bgb"``
        and ``cited_law_section="823"``. For "give me ALL citing cases"
        without keyword refinement, prefer the dedicated
        ``get_cases_for_law`` / ``get_citing_cases`` tools.
        ``cited_case_id`` is mutually exclusive with the law citation
        filter — if both are supplied, the law filter wins.

        Args:
            query: Search query text (supports Lucene syntax).
            court_code: Filter by court code (e.g. "BGH", "BVerfG").
            start_date: Filter cases from this date (YYYY-MM-DD).
            end_date: Filter cases up to this date (YYYY-MM-DD).
            decision_type: Filter by decision type (e.g. "Urteil", "Beschluss").
            cited_law_book: Restrict to cases citing a law from this
                book slug (e.g. "bgb"). Requires ``cited_law_section``.
            cited_law_section: Restrict to cases citing this law section
                slug, as in the ``slug`` of get_law_section (e.g. "823" for
                § 823 BGB, "art-14" for Art. 14 GG). Requires
                ``cited_law_book``.
            cited_case_id: Restrict to cases citing the case with this id.
            sort: Result order — "relevance" (default), "date" (newest
                first), or "most_cited" (most-cited first, for finding
                landmark precedent). The response echoes the applied
                ``sort``; any other value returns an error. Each result
                carries ``citing_cases_count`` so you can see how often it
                is cited. With relevance sort each result also carries
                ``match_quality`` ("high"/"medium"/"low" relative to the
                top hit) so you can tell where relevance drops off; it is
                left out for "date" and "most_cited", where the score is
                not the ranking signal.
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
        if sort not in SEARCH_SORTS:
            return {
                "error": (
                    f"Invalid sort '{sort}'. Use one of: {', '.join(SEARCH_SORTS)}."
                ),
            }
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
            from oldp.apps.search.utils import (
                apply_citation_filter,
                narrow_to_model,
                prepare_search_query,
            )

            def build_sqs(with_text):
                """The search with all filters; ``with_text`` adds the query text."""
                builder = SearchQueryBuilder()
                builder.filter_models([Case])
                builder.filter_review_status("accepted")
                builder.apply_highlight()
                builder.apply_date_range(start_date, end_date)
                sqs = builder.build()
                if with_text:
                    sqs = sqs.auto_query(prepare_search_query(query))

                # Constrain to the Case index. The custom SearchBackend silently
                # drops the .models() filter applied via filter_models above, so
                # without this guard a query that also matches Law text (e.g.
                # "Schadensersatz") would leak Law results. Filter-context narrow
                # (not .filter) also stops the navigational match_phrase boost from
                # surfacing a Law doc in this Case-only search — see
                # narrow_to_model. Mirrors SearchSchemaFilter used by the REST API.
                sqs = narrow_to_model(sqs, "Case")

                # Hide cases with bogus future dates. Applied as a filter-context
                # narrow (NOT a scoring .filter) so it does not pollute the
                # exact_matches boost / break file-number ranking — see
                # narrow_exclude_future_dated_cases.
                sqs = narrow_exclude_future_dated_cases(sqs)

                if court_code:
                    sqs = sqs.filter(court_exact=court_code)
                if decision_type:
                    sqs = sqs.filter(decision_type_exact=decision_type)

                # Citation filter (law section OR case id). The clamp on
                # ``facet_model_name_exact="Case"`` applied inside the helper
                # is redundant here (we applied it above) but harmless.
                sqs = apply_citation_filter(
                    sqs,
                    {
                        "cited_law_book": cited_law_book,
                        "cited_law_section": cited_law_section,
                        "cited_case": str(cited_case_id) if cited_case_id else "",
                    },
                )

                # Optional ordering. Default leaves ES relevance scoring.
                if sort == "date":
                    sqs = sqs.order_by("-date")
                elif sort == "most_cited":
                    sqs = sqs.order_by("-citing_cases_count")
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
            if not sliced:
                return with_limit_meta(
                    {
                        "results": [],
                        "total": 0,
                        "sort": sort,
                        **match_mode_meta(match_mode, relaxed_text),
                        "message": (
                            f"No cases found for query '{query}'. "
                            "Try different search terms or broader filters."
                            + zero_hit_hint(match_mode, query)
                        ),
                    },
                    requested=requested_limit,
                    applied=limit,
                    was_clamped=limit_was_clamped,
                    maximum=50,
                )

            # Relevance-score binning is only meaningful when results are
            # ordered by score (the default); for date/most_cited the score
            # is not the ranking signal, so we omit match_quality.
            max_score = getattr(sliced[0], "score", None)

            results = []
            for result in sliced:
                snippets = []
                if hasattr(result, "highlighted") and result.highlighted:
                    snippets = result.highlighted[:3]
                elif hasattr(result, "text") and result.text:
                    snippets = [result.text[:200]]

                item = {
                    # result.pk is a string in Elasticsearch hits; cast
                    # to int so downstream MCP/REST consumers can feed
                    # this id straight back into get_case(case_id=…) /
                    # get_case_references(case_id=…), which both
                    # declare int. The Django Case PK is the source of
                    # truth — the ES string is just transport.
                    "id": int(result.pk),
                    "slug": getattr(result, "slug", ""),
                    "date": str(getattr(result, "date", "")),
                    "court": _norm_court(getattr(result, "court", "")),
                    "court_jurisdiction": getattr(result, "court_jurisdiction", ""),
                    "court_level_of_appeal": getattr(
                        result, "court_level_of_appeal", ""
                    ),
                    "decision_type": getattr(result, "decision_type", ""),
                    "citing_cases_count": int(
                        getattr(result, "citing_cases_count", 0) or 0
                    ),
                    "snippets": snippets,
                }
                if sort == "relevance":
                    item["match_quality"] = _match_quality(
                        getattr(result, "score", None), max_score
                    )
                results.append(item)

            file_numbers = case_file_numbers(item["id"] for item in results)
            for item in results:
                item["file_number"] = file_numbers.get(item["id"])

            if total is None:
                total = sqs.count()
            response = {
                "total": total,
                "sort": sort,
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
                "mcp_tool_search_failed tool=search_cases error=%s",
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
                    "Search is temporarily unavailable. Use filter_cases "
                    "for structured queries instead."
                ),
                "retryable": False,
            }

    @log_tool_call
    def get_similar_cases(self, case_id: int, limit: int = 10) -> dict:
        """Find court cases textually similar to a given case.

        Seeds an Elasticsearch "more like this" query with the full text of
        the given case and returns the most similar OTHER cases, ranked by
        similarity. Useful for comparative research: once you have one
        on-point decision, surface neighbouring case law without crafting a
        keyword query. For keyword- or citation-scoped neighbours instead,
        use search_cases.

        Args:
            case_id: The database ID of the seed case.
            limit: Maximum results (default 10, max 50). Values above 50 are
                clamped; the response then includes ``limit_clamped: true``
                and the original ``requested_limit``.
        """
        requested_limit = limit
        limit, limit_was_clamped = clamp_limit(limit, maximum=50)

        case = (
            Case.objects.filter(id=case_id, review_status="accepted")
            .select_related("court")
            .first()
        )
        if not case:
            return {"error": f"Case with ID {case_id} not found."}

        from haystack import connections

        from oldp.apps.references.services import serialize_case_summary
        from oldp.apps.search.utils import (
            is_search_backend_error,
            is_search_backend_timeout,
        )

        backend = connections["default"].get_backend()
        # The index holds only accepted cases (CaseIndex.index_queryset), so
        # no review_status filter is needed here; we restrict to the Case
        # content type, drop future-dated pollution, and exclude the seed.
        body = {
            "query": {
                "bool": {
                    "must": {
                        "more_like_this": {
                            "fields": ["text"],
                            "like": [
                                {
                                    "_index": backend.index_name,
                                    "_id": f"cases.case.{case_id}",
                                }
                            ],
                            "min_term_freq": 1,
                            "min_doc_freq": 2,
                            "max_query_terms": 25,
                        }
                    },
                    "filter": [
                        {"term": {"django_ct": "cases.case"}},
                        {"range": {"date": {"lte": _future_date_cutoff().isoformat()}}},
                    ],
                    "must_not": [{"term": {"django_id": str(case_id)}}],
                }
            },
            "size": limit,
            "_source": ["django_id"],
        }

        try:
            res = backend.conn.search(index=backend.index_name, body=body)
        except Exception as exc:
            logger.warning(
                "mcp_tool_search_failed tool=get_similar_cases error=%s",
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
            if is_search_backend_error(exc):
                return {
                    "error": (
                        "Search is temporarily unavailable. Use get_case to "
                        "retrieve a specific decision instead."
                    ),
                    "retryable": False,
                }
            raise

        ordered_ids = [int(h["_source"]["django_id"]) for h in res["hits"]["hits"]]
        by_id = {
            c.id: c
            for c in Case.objects.filter(
                id__in=ordered_ids, review_status="accepted"
            ).select_related("court")
        }
        # Preserve ES relevance order; drop any id missing from the DB.
        results = [serialize_case_summary(by_id[i]) for i in ordered_ids if i in by_id]

        return with_limit_meta(
            {
                "seed_case_id": case_id,
                "seed_file_number": case.file_number,
                "results": results,
            },
            requested=requested_limit,
            applied=limit,
            was_clamped=limit_was_clamped,
            maximum=50,
        )

    @log_tool_call
    def filter_cases(
        self,
        court_id: int = 0,
        court_slug: str = "",
        date_after: str = "",
        date_before: str = "",
        file_number: str = "",
        ecli: str = "",
        decision_type: str = "",
        limit: int = 20,
        offset: int = 0,
    ) -> dict:
        """Structured filtering of court cases using the database.

        Unlike search_cases (which uses full-text search), this tool filters
        cases using exact database fields. Returns case metadata without
        full content, newest first, with ``total`` and ``has_more``. If an
        exact count takes too long, ``total`` is a lower bound and
        ``total_is_lower_bound`` is true. A filter combination too broad to
        answer in time (e.g. a rare ``decision_type`` without court or date
        filter) returns an ``error`` with a ``hint`` to narrow it.

        Args:
            court_id: Filter by court database ID.
            court_slug: Filter by court slug (e.g. "bgh").
            date_after: Cases from this date onward (YYYY-MM-DD).
            date_before: Cases up to this date (YYYY-MM-DD).
            file_number: Exact file number (Aktenzeichen). Also found under
                its usual other spellings: the year after a dot or a slash
                ("2 C 63.11" / "2 C 63/11") and with the court in front
                ("BGH X ZR 107/16"; the court is not used as a filter, pass
                ``court_slug`` for that).
            ecli: Exact ECLI identifier.
            decision_type: Decision type (e.g. "Urteil", "Beschluss").
            limit: Maximum results (default 20, max 50). Values above 50
                are clamped; the response then includes
                ``limit_clamped: true`` and the original ``requested_limit``.
            offset: Skip first N results for pagination (default 0).
        """
        requested_limit = limit
        limit, limit_was_clamped = clamp_limit(limit, maximum=50)
        offset = max(0, offset)

        # No ``select_related("court")``: with the JOIN, MariaDB plans an
        # unfiltered call court-first and sorts every accepted case in a
        # temporary table (75s on a 425k-case table with a cold buffer
        # pool). Without it the page is read in date order from the
        # ``date`` index and stops after one page. The courts of the page
        # come in one extra ``id IN (...)`` query.
        qs = (
            exclude_future_dated_cases(Case.objects.filter(review_status="accepted"))
            .only("id", "slug", "file_number", "date", "type", "ecli", "court")
            .prefetch_related("court")
        )

        if court_id:
            qs = qs.filter(court_id=court_id)
        if court_slug:
            qs = qs.filter(court__slug=court_slug)
        if date_after:
            try:
                qs = qs.filter(date__gte=datetime.date.fromisoformat(date_after))
            except ValueError:
                return {
                    "error": f"Invalid date_after format: '{date_after}'. Use YYYY-MM-DD."
                }
        if date_before:
            try:
                qs = qs.filter(date__lte=datetime.date.fromisoformat(date_before))
            except ValueError:
                return {
                    "error": f"Invalid date_before format: '{date_before}'. Use YYYY-MM-DD."
                }
        if file_number:
            qs = qs.filter(file_number_q(file_number_variants(file_number)))
        if ecli:
            qs = qs.filter(ecli=ecli)
        if decision_type:
            qs = qs.filter(type__icontains=decision_type)

        qs = qs.order_by("-date")
        timeout = settings.MCP_DB_STATEMENT_TIMEOUT

        # Fetch one extra row so we can detect "has more" without issuing a
        # second COUNT(*) scan when the result set happens to fit in a single
        # page. A full COUNT(*) only runs on boundary slices.
        #
        # Both queries run under a statement time limit. Some filters cannot
        # use an index (``decision_type`` is a substring match), so a rare
        # value without court or date filter walks the whole table. MariaDB
        # then aborts the query and the caller gets a hint, instead of the
        # worker being killed and the client seeing a gateway timeout.
        try:
            with statement_timeout(timeout):
                sliced = list(qs[offset : offset + limit + 1])
        except Exception as exc:
            if not is_statement_timeout(exc):
                raise
            logger.warning(
                "mcp_tool_query_timeout tool=filter_cases part=page timeout=%s",
                timeout,
            )
            return {
                "error": "This filter combination is too broad to answer in time.",
                "retryable": False,
                "hint": (
                    "Add court_id or court_slug, or a date range "
                    "(date_after / date_before), especially together with "
                    "decision_type. For topics use search_cases instead."
                ),
            }
        has_more = len(sliced) > limit
        page = sliced[:limit]

        if not page:
            return with_limit_meta(
                {
                    "results": [],
                    "total": 0,
                    "message": (
                        "No cases found matching your filters. "
                        "Try broadening your search criteria."
                    ),
                },
                requested=requested_limit,
                applied=limit,
                was_clamped=limit_was_clamped,
                maximum=50,
            )

        total_is_lower_bound = False
        if has_more:
            # More pages remain; caller may want to know total for pagination UI.
            try:
                with statement_timeout(timeout):
                    total = qs.count()
            except Exception as exc:
                if not is_statement_timeout(exc):
                    raise
                logger.warning(
                    "mcp_tool_query_timeout tool=filter_cases part=count timeout=%s",
                    timeout,
                )
                # The page is fine; only the exact total is too expensive.
                total = offset + len(sliced)
                total_is_lower_bound = True
        else:
            total = offset + len(page)

        results = []
        for case in page:
            results.append(
                {
                    "id": case.id,
                    "slug": case.slug,
                    "file_number": case.file_number,
                    "date": str(case.date) if case.date else None,
                    "court_name": case.court.name if case.court else None,
                    "court_slug": case.court.slug if case.court else None,
                    "type": case.type,
                    "ecli": case.ecli,
                }
            )

        response = {
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": has_more,
            "results": results,
        }
        if total_is_lower_bound:
            response["total_is_lower_bound"] = True
            response["message"] = (
                "Counting all matches took too long, so 'total' is a lower "
                "bound. More results exist: page with offset, or narrow the "
                "filters for an exact count."
            )
        return with_limit_meta(
            response,
            requested=requested_limit,
            applied=limit,
            was_clamped=limit_was_clamped,
            maximum=50,
        )

    @log_tool_call
    def get_case(
        self,
        case_id: int = 0,
        slug: str = "",
        offset: int = 0,
        length: int = 0,
        full_text: bool | None = None,
    ) -> dict:
        """Retrieve a court case by ID or slug.

        By default returns the case metadata and the complete, untruncated
        ``content`` as plain text (HTML tags removed, entities decoded,
        whitespace normalized; one line per paragraph, Randnummern as line
        prefix). To read a long decision piece by piece, request a snippet
        with ``offset`` and/or ``length``; both count characters of that
        plain text. In snippet mode ``content`` is omitted and a ``snippet``
        object is returned:
        ``text``, ``offset``, ``length``, ``total_length``, ``has_more`` and
        ``next_offset``. Pass ``next_offset`` as ``offset`` to continue
        reading until ``has_more`` is false.

        Args:
            case_id: Case database ID.
            slug: Case URL slug.
            offset: Start position in plain-text characters (default 0).
            length: Number of plain-text characters to return. 0 (default)
                means "until the end". Leave both at 0 for the full content.
            full_text: Deprecated and ignored (content is never truncated).
                Passing it adds a ``deprecation_warnings`` entry to the
                response.
        """
        deprecation_warnings = []
        if full_text is not None:
            logger.warning("get_case called with deprecated full_text=%s", full_text)
            deprecation_warnings.append(FULL_TEXT_DEPRECATION_WARNING)

        qs = Case.objects.filter(review_status="accepted").select_related(
            "court", "court__state"
        )

        case = None
        if case_id:
            case = qs.filter(id=case_id).first()
        elif slug:
            case = qs.filter(slug=slug).first()

        if not case:
            return {
                "error": "Case not found. Provide a valid case_id or slug.",
            }

        text = html_to_text(case.content)
        snippet = None
        if is_snippet_request(offset, length):
            snippet = text_snippet(text, offset=offset, length=length)
            if "error" in snippet:
                if deprecation_warnings:
                    snippet["deprecation_warnings"] = deprecation_warnings
                return snippet

        result = {
            "id": case.id,
            "slug": case.slug,
            "file_number": case.file_number,
            "date": str(case.date) if case.date else None,
            "type": case.type,
            "ecli": case.ecli,
            "court": {
                "id": case.court.id if case.court else None,
                "name": case.court.name if case.court else None,
                "slug": case.court.slug if case.court else None,
                "state": (
                    case.court.state.name if case.court and case.court.state else None
                ),
            },
            # How often this decision is cited by other cases — an at-a-glance
            # influence/landmark indicator (denormalized, see
            # update_citing_counts). Approximate between recompute runs.
            "citing_cases_count": case.citing_cases_count,
        }
        if snippet is not None:
            result["snippet"] = snippet
        else:
            result["content"] = text
            # Deprecated: kept (always false) for clients written against the
            # former truncating get_case. Remove together with ``full_text``.
            result["content_truncated"] = False
        if deprecation_warnings:
            result["deprecation_warnings"] = deprecation_warnings
        return result

    @log_tool_call
    def get_case_statistics(
        self,
        court_id: int = 0,
        state: str = "",
        jurisdiction: str = "",
        date_after: str = "",
        date_before: str = "",
        group_by: str = "month",
    ) -> dict:
        """Get aggregated case statistics.

        Returns case counts grouped by time period, optionally filtered
        by court, state, or jurisdiction.

        Without ``date_after`` only the **last 12 months** are counted.
        For counts over a longer period ("per year since 2018"), pass
        ``date_after`` (e.g. "2018-01-01") together with ``group_by="year"``.
        The response's ``date_range`` shows the period that was counted.

        Args:
            court_id: Filter by court ID.
            state: Filter by state name or slug.
            jurisdiction: Filter by jurisdiction. Accepts the English
                shortcuts ("ordinary", "labor", …) or the stored German
                values ("Ordentliche Gerichtsbarkeit", …).
            date_after: Count cases from this date (YYYY-MM-DD, default:
                365 days ago).
            date_before: Count cases up to this date (YYYY-MM-DD, default: today).
            group_by: Time grouping: "month" (default) or "year".

        Returns an ``{"error": ...}`` payload (instead of silently zero
        results) when an unknown court_id, state, jurisdiction, group_by,
        or malformed date is supplied — the previous behavior swallowed
        bad inputs as ``total: 0`` and was the dangerous failure mode
        called out in the MCP audit.
        """
        if group_by not in ("month", "year"):
            return {"error": (f"Invalid group_by '{group_by}'. Use 'month' or 'year'.")}

        if (
            court_id
            and not Court.objects.filter(id=court_id, review_status="accepted").exists()
        ):
            return {"error": f"Court with ID {court_id} not found."}

        if (
            state
            and not State.objects.filter(
                Q(name__icontains=state) | Q(slug__iexact=state)
            ).exists()
        ):
            return {
                "error": (
                    f"State '{state}' not found. Use list_courts to discover "
                    "available states."
                )
            }

        if jurisdiction:
            resolved_jurisdiction = resolve_jurisdiction(jurisdiction)
            known_jurisdictions = set(JURISDICTION_ALIASES.values())
            if resolved_jurisdiction not in known_jurisdictions:
                return {
                    "error": (
                        f"Unknown jurisdiction '{jurisdiction}'. "
                        f"Accepted English shortcuts: "
                        f"{sorted(JURISDICTION_ALIASES.keys())}; "
                        f"or German values: {sorted(known_jurisdictions)}."
                    )
                }

        qs = exclude_future_dated_cases(
            Case.objects.filter(review_status="accepted", date__isnull=False)
        )

        if court_id:
            qs = qs.filter(court_id=court_id)
        if state:
            qs = qs.filter(
                Q(court__state__name__icontains=state)
                | Q(court__state__slug__iexact=state)
            )
        if jurisdiction:
            qs = qs.filter(court__jurisdiction__icontains=resolved_jurisdiction)

        # Default date range: last year
        today = datetime.date.today()
        if date_after:
            try:
                after = datetime.date.fromisoformat(date_after)
            except ValueError:
                return {
                    "error": (
                        f"Invalid date_after format: '{date_after}'. Use YYYY-MM-DD."
                    )
                }
        else:
            after = today - datetime.timedelta(days=365)
        qs = qs.filter(date__gte=after)

        before = None
        if date_before:
            try:
                before = datetime.date.fromisoformat(date_before)
                qs = qs.filter(date__lte=before)
            except ValueError:
                return {
                    "error": (
                        f"Invalid date_before format: '{date_before}'. Use YYYY-MM-DD."
                    )
                }

        # Compute the time-series aggregation once and derive the total from
        # its buckets (avoiding a separate COUNT(*) scan on the same filtered
        # rows). The top-courts aggregation stays a separate query because
        # its GROUP BY is on a different dimension.
        trunc_fn = TruncYear if group_by == "year" else TruncMonth
        date_format = "%Y" if group_by == "year" else "%Y-%m"

        buckets = list(
            qs.annotate(period=trunc_fn("date"))
            .values("period")
            .annotate(count=Count("id"))
            .order_by("period")
        )

        total = sum(b["count"] for b in buckets)
        time_series = [
            {"date": b["period"].strftime(date_format), "count": b["count"]}
            for b in buckets
        ]

        top_courts = (
            qs.values("court__name", "court__slug")
            .annotate(count=Count("id"))
            .order_by("-count")[:10]
        )
        courts_breakdown = [
            {
                "court_name": c["court__name"],
                "court_slug": c["court__slug"],
                "count": c["count"],
            }
            for c in top_courts
        ]

        result = {
            "total": total,
            "group_by": group_by,
            "date_range": {
                "after": after.isoformat(),
                "before": before.isoformat() if before else None,
                "after_is_default": not date_after,
            },
            "time_series": time_series,
            "top_courts": courts_breakdown,
        }
        if not date_after:
            result["note"] = (
                "Only the last 12 months were counted because date_after was "
                "not given. Pass date_after (e.g. '2018-01-01') for a longer "
                "period."
            )
        return result
