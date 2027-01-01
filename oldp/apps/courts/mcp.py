"""MCP tools for court discovery and retrieval."""

from django.conf import settings
from django.db.models import Count, Q

from oldp.apps.courts.models import Court
from oldp.apps.mcp.monitoring import log_tool_call
from oldp.apps.mcp.server import MCPToolset
from oldp.apps.mcp.utils import clamp_limit, with_limit_meta
from oldp.utils.refreshing_cache import get_or_refresh

# Conditional aggregate that mirrors the explicit accepted-only filter
# used by get_court(). list_courts() previously counted *all* related
# cases (review_status="accepted" or otherwise), which drifted from the
# accepted-only count get_court() reports for the same row — same court
# returned different totals from the two tools.
_ACCEPTED_CASE_COUNT = Count("case", filter=Q(case__review_status="accepted"))

_COURT_CASE_COUNTS_CACHE_KEY = "mcp:court_case_counts:v1"


def _build_court_case_counts() -> dict:
    """Accepted cases per court id, in one grouped query."""
    from oldp.apps.cases.models import Case

    return dict(
        Case.objects.filter(review_status="accepted")
        .values("court_id")
        .annotate(n=Count("id"))
        .values_list("court_id", "n")
    )


def court_case_counts() -> dict:
    """Accepted cases per court id, cached.

    ``list_courts`` sorts by this number. Counting the cases of every court
    inside the request took up to 7 s for a call without filters. The counts
    change only with ingestion, so they are kept for
    ``MCP_PLATFORM_INFO_CACHE_TTL`` seconds and then replaced in the
    background (see :mod:`oldp.utils.refreshing_cache`).
    """
    return get_or_refresh(
        _COURT_CASE_COUNTS_CACHE_KEY,
        settings.MCP_PLATFORM_INFO_CACHE_TTL,
        _build_court_case_counts,
    )


# English → German aliases for the `jurisdiction` and `level_of_appeal`
# Court fields. The DB stores German values exclusively, but the docstrings
# of the MCP tools advertise short English names ("labor", "federal", …)
# because they are easier for non-German-speaking LLM clients. Resolving
# the alias before the DB query lets either form work.
#
# Note: there is no "Patentgerichtsbarkeit" entry — the Bundespatentgericht
# is constitutionally part of the Ordentliche Gerichtsbarkeit (§ 96 Abs. 1
# GG, §§ 65 ff. PatG), so a separate alias would point at a category that
# doesn't exist in the DB. To find patent-court cases, query
# ``court_type="BPatG"`` or filter on ``court_slug="bpatg"`` directly.
JURISDICTION_ALIASES = {
    "ordinary": "Ordentliche Gerichtsbarkeit",
    "administrative": "Verwaltungsgerichtsbarkeit",
    "labor": "Arbeitsgerichtsbarkeit",
    "social": "Sozialgerichtsbarkeit",
    "fiscal": "Finanzgerichtsbarkeit",
    "constitutional": "Verfassungsgerichtsbarkeit",
}

LEVEL_OF_APPEAL_ALIASES = {
    "local": "Amtsgericht",
    "regional": "Landgericht",
    "high": "Oberlandesgericht",
    "federal": "Bundesgericht",
}


def resolve_jurisdiction(value):
    """Translate an English alias to the stored German jurisdiction.

    Returns the input unchanged when it is not a known alias, so callers
    can pass either the English shortcut or the German DB value verbatim.
    """
    if not value:
        return value
    return JURISDICTION_ALIASES.get(value.strip().lower(), value)


def resolve_level_of_appeal(value):
    """Translate an English alias to the stored German level_of_appeal."""
    if not value:
        return value
    return LEVEL_OF_APPEAL_ALIASES.get(value.strip().lower(), value)


class CourtTools(MCPToolset):
    """Tools for browsing and retrieving court information."""

    @log_tool_call
    def list_courts(
        self,
        court_type: str = "",
        state: str = "",
        jurisdiction: str = "",
        level_of_appeal: str = "",
        search: str = "",
        limit: int = 50,
    ) -> dict:
        """Browse and filter German courts.

        Returns a list of courts matching the given filters, the courts with
        the most decisions first. Use this to discover which courts are
        available before searching for cases. ``case_count`` is a cached
        number and can lag behind ``get_court`` by a few hours.

        Args:
            court_type: Filter by court type code (e.g. "AG", "LG", "OLG",
                "BGH", "VG", "OVG", "BVerwG", "ArbG", "LAG", "BAG").
            state: Filter by state name or slug (e.g. "Berlin", "bayern").
            jurisdiction: Filter by jurisdiction. Accepts the English
                shortcuts "ordinary", "administrative", "labor", "social",
                "fiscal", "constitutional" or the stored German values
                ("Arbeitsgerichtsbarkeit", …). The Bundespatentgericht
                (BPatG) belongs to ``ordinary``; there is no separate
                patent-jurisdiction category — filter on
                ``court_type="BPatG"`` if you specifically want patent
                cases.
            level_of_appeal: Filter by court level. Accepts the English
                shortcuts "local", "regional", "high", "federal" or the
                stored German values ("Amtsgericht", …).
            search: Search court names and aliases.
            limit: Maximum results to return (default 50, max 100). Values
                above 100 are clamped; the response then includes
                ``limit_clamped: true`` and the original ``requested_limit``.
        """
        requested_limit = limit
        limit, limit_was_clamped = clamp_limit(limit, maximum=100)
        qs = Court.objects.filter(review_status="accepted").select_related(
            "state", "city"
        )

        if court_type:
            qs = qs.filter(court_type__iexact=court_type)
        if state:
            qs = qs.filter(
                Q(state__name__icontains=state) | Q(state__slug__iexact=state)
            )
        if jurisdiction:
            qs = qs.filter(jurisdiction__icontains=resolve_jurisdiction(jurisdiction))
        if level_of_appeal:
            qs = qs.filter(
                level_of_appeal__icontains=resolve_level_of_appeal(level_of_appeal)
            )
        if search:
            qs = qs.filter(Q(name__icontains=search) | Q(aliases__icontains=search))

        # Sort by the cached number of cases per court. Annotating the count
        # in the query made MariaDB count the cases of every matching court
        # before it could sort (up to 7 s without filters); the court table
        # itself is small, so it is read whole and sorted here.
        counts = court_case_counts()
        courts = sorted(
            qs.only(
                "id",
                "name",
                "slug",
                "code",
                "court_type",
                "jurisdiction",
                "level_of_appeal",
                "state__name",
                "city__name",
            ),
            key=lambda court: (-counts.get(court.id, 0), court.name, court.id),
        )
        total = len(courts)

        results = []
        for court in courts[:limit]:
            results.append(
                {
                    "id": court.id,
                    "name": court.name,
                    "slug": court.slug,
                    "code": court.code,
                    "court_type": court.court_type,
                    "state": court.state.name if court.state else None,
                    "city": court.city.name if court.city else None,
                    "jurisdiction": court.jurisdiction,
                    "level_of_appeal": court.level_of_appeal,
                    "case_count": counts.get(court.id, 0),
                }
            )

        if not results:
            return with_limit_meta(
                {
                    "results": [],
                    "total": 0,
                    "message": "No courts found matching your filters. Try broadening your search.",
                },
                requested=requested_limit,
                applied=limit,
                was_clamped=limit_was_clamped,
                maximum=100,
            )

        return with_limit_meta(
            {"total": total, "results": results},
            requested=requested_limit,
            applied=limit,
            was_clamped=limit_was_clamped,
            maximum=100,
        )

    @log_tool_call
    def get_court(
        self,
        court_id: int = 0,
        slug: str = "",
        code: str = "",
    ) -> dict:
        """Get detailed information about a specific court.

        Look up a court by ID, slug, or code. Returns full details including
        address, contact information, and case count.

        Args:
            court_id: Court database ID.
            slug: Court slug (e.g. "ag-charlottenburg").
            code: Court ECLI code (e.g. "AGBECH" for the Amtsgericht
                Charlottenburg, "BGH").
        """
        qs = Court.objects.filter(review_status="accepted").select_related(
            "state", "city"
        )

        court = None
        if court_id:
            court = qs.filter(id=court_id).first()
        elif slug:
            court = qs.filter(slug=slug).first()
        elif code:
            court = qs.filter(code=code).first()

        if not court:
            error = {
                "error": "Court not found. Provide a valid court_id, slug, or code.",
            }
            # Offer did_you_mean hints for a mistyped/guessed code or slug.
            if code:
                from oldp.apps.courts.suggestions import suggest_court_codes

                suggestions = suggest_court_codes(code)
                if suggestions:
                    error["suggestions"] = suggestions
            elif slug:
                from oldp.apps.courts.suggestions import suggest_court_slugs

                suggestions = suggest_court_slugs(slug)
                if suggestions:
                    error["suggestions"] = suggestions
            return error

        case_count = court.case_set.filter(review_status="accepted").count()

        return {
            "id": court.id,
            "name": court.name,
            "slug": court.slug,
            "code": court.code,
            "court_type": court.court_type,
            "state": court.state.name if court.state else None,
            "city": court.city.name if court.city else None,
            "jurisdiction": court.jurisdiction,
            "level_of_appeal": court.level_of_appeal,
            "description": court.description or "",
            "homepage": court.homepage or "",
            "street_address": court.street_address or "",
            "postal_code": court.postal_code or "",
            "address_locality": court.address_locality or "",
            "telephone": court.telephone or "",
            "fax_number": court.fax_number or "",
            "email": court.email or "",
            "case_count": case_count,
        }
