"""Platform-level MCP tools for OLDP.

Provides discovery tools that help AI agents understand what data is
available on the platform before drilling into specific searches.

The ``get_platform_info`` response is cached in the Django cache for
``MCP_PLATFORM_INFO_CACHE_TTL`` seconds (env
``DJANGO_MCP_PLATFORM_INFO_CACHE_TTL``) because it runs seven aggregate
queries and the underlying counts change slowly. After that time the old
response is still served while a background thread builds the new one (see
``oldp.utils.refreshing_cache``), so no request waits for the queries except
the very first one on an empty cache.
"""

import logging

from django.conf import settings

from oldp.apps.cases.models import Case
from oldp.apps.courts.models import Court, State
from oldp.apps.laws.models import Law, LawBook
from oldp.apps.mcp.annotations import platform_name
from oldp.apps.mcp.monitoring import log_tool_call
from oldp.apps.mcp.server import MCPToolset
from oldp.apps.mcp.utils import clamp_limit, with_limit_meta
from oldp.apps.references.models import Reference
from oldp.utils.log_privacy import describe_exception
from oldp.utils.refreshing_cache import get_or_refresh

logger = logging.getLogger("oldp.mcp.tools")

# get_platform_info runs 7+ aggregate queries; the lifetime of the cached
# response is the MCP_PLATFORM_INFO_CACHE_TTL setting.
_PLATFORM_INFO_CACHE_KEY = "mcp:platform_info:v3"


def _without_disabled_tools(tools_by_group: dict) -> dict:
    """Drop the tools this server does not offer (``MCP_DISABLED_TOOLS``).

    Args:
        tools_by_group: Group name to a list of ``"<tool> (<what it does>)"``.

    Returns:
        The same mapping without disabled tools and without groups that
        became empty.
    """
    disabled = set(getattr(settings, "MCP_DISABLED_TOOLS", None) or [])
    if not disabled:
        return tools_by_group
    kept = {
        group: [tool for tool in tools if tool.split(" ", 1)[0] not in disabled]
        for group, tools in tools_by_group.items()
    }
    return {group: tools for group, tools in kept.items() if tools}


class PlatformTools(MCPToolset):
    """Platform-level discovery tools for OLDP."""

    @log_tool_call
    def get_platform_info(self) -> dict:
        """Get the platform's coverage summary.

        Returns an overview of the data available on this platform,
        including counts of cases, laws, courts, and references.
        Call this first to understand what data you can search and retrieve.
        """
        return get_or_refresh(
            _PLATFORM_INFO_CACHE_KEY,
            settings.MCP_PLATFORM_INFO_CACHE_TTL,
            self._build_platform_info,
        )

    @log_tool_call
    def whoami(self) -> dict:
        """Show who you are connected as and your remaining request budget.

        Call this before a long task to check how many requests are left,
        or to learn how to get a larger budget. Every HTTP request to the
        MCP server counts against the budget, including this call; once
        nothing is left, requests (this one too) are rejected with HTTP 429
        until the window frees up. Returns:

        - ``authenticated``: whether the connection is signed in.
        - ``user``: ``username`` and ``profile_complete``, or null.
        - ``auth_method``: ``oauth``, ``api_token``, ``legacy_token`` or
          ``session``; null when anonymous.
        - ``rate_limit``: ``tier`` (``anonymous``, ``registered``,
          ``enriched`` or ``custom``), ``bucket`` (``shared`` when all
          anonymous users of this connector share one budget, ``ip`` or
          ``user``), ``limit`` per ``window_seconds``, ``used``,
          ``remaining``, and ``retry_after_seconds`` once nothing is left.
          Signed-in users share one budget between MCP and the REST API.
        - ``upgrade``: how to get a larger budget (``action``, ``url``,
          ``limit``, ``message``), or null. Pass the ``message`` and
          ``url`` on to the user when the budget is too small for the task.
        """
        from oldp.api.whoami import describe_caller
        from oldp.apps.mcp.throttles import MCP_THROTTLE_CLASSES

        return describe_caller(
            self.request, [throttle() for throttle in MCP_THROTTLE_CLASSES]
        )

    @log_tool_call
    def search_legal(self, query: str, limit: int = 5) -> dict:
        """Search BOTH legislation and court cases in one call.

        Returns the most relevant law sections AND court decisions for the
        query, **grouped by type**. Use this when a legal question may be
        answered by statute or by case law and you don't yet know which —
        e.g. "ortsübliche Vergleichsmiete" surfaces § 558 BGB *and* BGH
        decisions together. For type-specific control (citation filters,
        court/date filters), use ``search_cases`` / ``search_laws``.

        Matching is on the words of the text: a law section is found only
        if it contains the query terms. Colloquial terms that the statute
        doesn't use (e.g. "Eigenbedarf"; § 573 BGB says "die Räume als
        Wohnung für sich ... benötigt") find case law but not that section.
        Then search with the statute's wording, or read the cases' cited
        sections via ``get_case_references``.

        Results are grouped rather than merged into one ranked list on
        purpose: court decisions are long and out-score short statute
        texts on relevance, so a naive merged ranking returns only cases
        and buries the on-point law.

        Args:
            query: Search query text (supports Lucene syntax and "phrases").
            limit: Max results per type (default 5, max 25). Values above 25
                are clamped; the response then includes ``limit_clamped:
                true`` and the original ``requested_limit``.
        """
        requested_limit = limit
        limit, limit_was_clamped = clamp_limit(limit, maximum=25)

        from oldp.apps.cases.mcp import (
            _norm_court,
            case_file_numbers,
            narrow_exclude_future_dated_cases,
        )
        from oldp.apps.search.api import SearchQueryBuilder
        from oldp.apps.search.utils import (
            is_search_backend_error,
            is_search_backend_timeout,
            narrow_to_model,
            prepare_search_query,
        )

        normalized = prepare_search_query(query)

        def _snippets(result):
            if getattr(result, "highlighted", None):
                return list(result.highlighted[:3])
            text = getattr(result, "text", "") or ""
            return [text[:200]] if text else []

        def _search(facet):
            builder = SearchQueryBuilder()
            builder.filter_review_status("accepted")
            builder.apply_highlight()
            # The custom SearchBackend drops .models(); the facet clamp is
            # what actually isolates each index (see search_cases/laws).
            # narrow_to_model applies it in filter context so a navigational
            # lookup ("bgb 123") still ranks the on-point law #1.
            sqs = narrow_to_model(builder.build().auto_query(normalized), facet)
            # Hide ingestion-artefact future-dated cases (matches
            # search_cases). Laws have no date field, so only the Case facet.
            # Filter-context narrow (not a scoring .filter) so the exact_matches
            # boost / file-number ranking is preserved — see
            # narrow_exclude_future_dated_cases.
            if facet == "Case":
                sqs = narrow_exclude_future_dated_cases(sqs)
            return list(sqs[:limit]), sqs

        try:
            law_hits, law_sqs = _search("Law")
            case_hits, case_sqs = _search("Case")
        except Exception as exc:
            logger.warning(
                "mcp_tool_search_failed tool=search_legal error=%s",
                describe_exception(exc),
            )
            if is_search_backend_timeout(exc):
                return {
                    "error": (
                        "Search timed out while warming caches. "
                        "Retry the same query in a few seconds."
                    ),
                    "retryable": True,
                }
            if is_search_backend_error(exc):
                return {
                    "error": (
                        "Search is temporarily unavailable. "
                        "Try search_cases / search_laws individually."
                    ),
                    "retryable": False,
                }
            raise

        laws = [
            {
                "type": "law",
                "id": int(r.pk),
                "title": getattr(r, "title", ""),
                "book_code": getattr(r, "book_code", ""),
                "slug": getattr(r, "slug", ""),
                "snippets": _snippets(r),
            }
            for r in law_hits
        ]
        cases = [
            {
                "type": "case",
                "id": int(r.pk),
                "title": getattr(r, "title", ""),
                "slug": getattr(r, "slug", ""),
                "date": str(getattr(r, "date", "")),
                "court": _norm_court(getattr(r, "court", "")),
                "decision_type": getattr(r, "decision_type", ""),
                "snippets": _snippets(r),
            }
            for r in case_hits
        ]
        file_numbers = case_file_numbers(case["id"] for case in cases)
        for case in cases:
            case["file_number"] = file_numbers.get(case["id"])

        result = {
            "query": query,
            "laws": laws,
            "cases": cases,
            "total_laws": law_sqs.count() if laws else 0,
            "total_cases": case_sqs.count() if cases else 0,
        }
        if not laws and not cases:
            result["message"] = (
                f"No laws or cases found for query '{query}'. "
                "Try different or broader search terms."
            )
        return with_limit_meta(
            result,
            requested=requested_limit,
            applied=limit,
            was_clamped=limit_was_clamped,
            maximum=25,
        )

    @staticmethod
    def _build_platform_info() -> dict:
        """Run the aggregate queries that back ``get_platform_info``.

        Extracted into its own method so it can be tested in isolation and
        so ``get_platform_info`` stays a thin cache wrapper.
        """
        from oldp.apps.cases.mcp import exclude_future_dated_cases

        accepted_cases = Case.objects.filter(review_status="accepted")
        accepted_courts = Court.objects.filter(review_status="accepted")
        latest_books = LawBook.objects.filter(latest=True, review_status="accepted")
        accepted_laws = Law.objects.filter(book__latest=True, review_status="accepted")

        # Exclude future-dated rows from the reported date range so the
        # advertised `latest` doesn't show 2029 entries from broken
        # ingestion.
        date_range = exclude_future_dated_cases(
            accepted_cases.filter(date__isnull=False)
        ).order_by("date")
        earliest = date_range.values_list("date", flat=True).first()
        latest = date_range.values_list("date", flat=True).last()

        states = list(
            State.objects.filter(court__review_status="accepted")
            .distinct()
            .values_list("name", flat=True)
        )

        return {
            "platform": platform_name(),
            "description": (
                "German legal data including court decisions and legislation "
                "with cross-references. All data is public open data."
            ),
            "website": getattr(settings, "SITE_URL", "https://de.openlegaldata.io"),
            "data_coverage": {
                "total_cases": accepted_cases.count(),
                "total_courts": accepted_courts.count(),
                "total_law_books": latest_books.count(),
                "total_law_sections": accepted_laws.count(),
                "total_references": Reference.objects.count(),
                "case_date_range": {
                    "earliest": str(earliest) if earliest else None,
                    "latest": str(latest) if latest else None,
                },
                "states": states,
            },
            "available_tools": _without_disabled_tools(
                {
                    "discovery": [
                        "get_platform_info",
                        "list_courts",
                        "list_law_books",
                    ],
                    "search": [
                        "search_legal (laws + cases together, grouped by type)",
                        "search_cases (full-text via Elasticsearch)",
                        "search_laws (full-text via Elasticsearch)",
                        "filter_cases (structured ORM filtering)",
                        "get_similar_cases (cases similar to a given case)",
                    ],
                    "retrieval": [
                        "get_case (full case text; offset/length for plain-text snippets)",
                        "get_law_section (law text by book code + section; offset/length for snippets)",
                        "get_court (detailed court info)",
                    ],
                    "cross_references": [
                        "validate_citation (check Aktenzeichen, ECLI, or law ref)",
                        "get_case_references (what does a case cite?)",
                        "get_citing_cases (what cases cite a given case?)",
                        "get_cases_for_law (cases interpreting a statute section)",
                    ],
                    "statistics": [
                        "get_case_statistics (aggregated counts by court/year)",
                    ],
                    "account": [
                        "whoami (your identity, rate-limit tier and remaining budget)",
                    ],
                    "feedback": [
                        "submit_feedback (feature requests, bug reports, data issues; signed-in users only)",
                    ],
                }
            ),
            "disclaimer": (
                "This data is provided for informational purposes only and is "
                "not a substitute for professional legal advice. References are "
                "automatically extracted and may be incomplete."
            ),
        }
