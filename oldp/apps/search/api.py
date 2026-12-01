"""Search API components for DRF.

Provides integration between Django REST Framework and django-haystack:
- SearchQueryBuilder: Shared query construction for web and API search
- SearchResultSerializer: Serializer for search results with snippet support
- SearchViewMixin: Mixin for views that query the search backend
- SearchFilter: Filter backend for search queries
"""

import datetime
import logging
import re

from django.conf import settings
from haystack.query import SearchQuerySet
from django.urls import reverse
from rest_framework import serializers
from rest_framework.exceptions import NotAuthenticated, ValidationError
from rest_framework.filters import BaseFilterBackend
from rest_framework.permissions import BasePermission

from oldp.apps.search.exceptions import (
    SearchBackendTimeout,
    SearchBackendUnavailable,
)
from oldp.apps.search.utils import (
    apply_citation_filter,
    is_search_backend_error,
    is_search_backend_timeout,
    prepare_search_query,
)

logger = logging.getLogger(__name__)


class SearchQueryBuilder:
    """Builds a SearchQuerySet with shared logic for both web and API paths.

    Consolidates highlighting, date range filtering, and review_status filtering
    that were previously duplicated between CustomSearchView and SearchViewMixin.
    """

    def __init__(self, queryset=None):
        # Explicit None check: EmptySearchQuerySet has __len__() == 0 and is
        # falsy, so a truthiness fallback would silently swap in a fresh
        # SearchQuerySet and drop any .narrow()/filter clauses already on it.
        self.queryset = SearchQuerySet() if queryset is None else queryset

    def filter_models(self, models):
        """Filter by model classes."""
        if models:
            self.queryset = self.queryset.models(*models)
        return self

    def filter_review_status(self, status="accepted"):
        """Filter by review_status as a non-scoring narrow.

        Applied via ``.narrow`` (→ ``bool.filter``) rather than ``.filter``
        so the status clause stays OUT of the main scoring query string.
        Keeping it out is what lets short navigational lookups still reach
        the exact-match boost (see :func:`narrow_to_model`); the filtering
        effect is identical.
        """
        self.queryset = self.queryset.narrow('review_status:"%s"' % status)
        return self

    def apply_highlight(self):
        """Enable ES highlighting on the queryset."""
        max_snippets = getattr(settings, "SEARCH_MAX_SNIPPETS", 3)
        snippet_size = getattr(settings, "SEARCH_SNIPPET_SIZE", 200)
        self.queryset = self.queryset.highlight(
            number_of_fragments=max_snippets,
            fragment_size=snippet_size,
        )
        return self

    def apply_date_range(self, start_date_str, end_date_str):
        """Apply date range filtering from string parameters.

        Args:
            start_date_str: Date string in YYYY-MM-DD format, or empty/None.
            end_date_str: Date string in YYYY-MM-DD format, or empty/None.
        """
        if start_date_str:
            try:
                parsed = datetime.datetime.strptime(start_date_str, "%Y-%m-%d")
                self.queryset = self.queryset.filter(date__gte=parsed)
            except ValueError:
                logger.error("Invalid start_date: %s", start_date_str)
        if end_date_str:
            try:
                parsed = datetime.datetime.strptime(end_date_str, "%Y-%m-%d")
                self.queryset = self.queryset.filter(date__lte=parsed)
            except ValueError:
                logger.error("Invalid end_date: %s", end_date_str)
        return self

    def build(self):
        """Return the constructed SearchQuerySet."""
        return self.queryset


def _strip_highlight_tags(fragment):
    """Strip <em> and </em> tags from an ES highlight fragment."""
    return re.sub(r"</?em>", "", fragment)


def _build_snippets(instance):
    """Build snippet dicts from a SearchResult's highlighted fragments.

    Each snippet contains:
        - text: The highlighted fragment (with <em> tags)
        - offset: Character position in the original text (-1 if not found)
        - length: Length of the plain-text fragment (without tags)

    Falls back to a truncated text snippet when no highlighting is available.
    """
    snippet_size = getattr(settings, "SEARCH_SNIPPET_SIZE", 200)
    full_text = getattr(instance, "text", "") or ""

    if hasattr(instance, "highlighted") and instance.highlighted:
        snippets = []
        for fragment in instance.highlighted:
            plain = _strip_highlight_tags(fragment)
            offset = full_text.find(plain) if full_text else -1
            snippets.append(
                {
                    "text": fragment,
                    "offset": offset,
                    "length": len(plain),
                }
            )
        return snippets

    # Fallback: truncated text
    truncated = full_text[:snippet_size]
    if len(full_text) > snippet_size:
        truncated += "..."
    return [{"text": truncated, "offset": 0, "length": len(truncated)}]


class SearchResultSerializer(serializers.Serializer):
    """Serializer for search results.

    By default returns snippets instead of full text. Use ?return_text=1
    to include the full text field as well.

    Configure via Meta class:
        - index_classes: List of SearchIndex classes
        - fields: List of field names to include in output
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        meta = getattr(self, "Meta", None)
        fields = getattr(meta, "fields", [])

        # Dynamically add fields from Meta.fields
        for field_name in fields:
            if field_name not in self.fields:
                self.fields[field_name] = serializers.CharField(
                    read_only=True, allow_null=True
                )

    def _should_return_text(self):
        """Check if full text was requested via return_text query param."""
        request = self.context.get("request")
        if request:
            return request.query_params.get("return_text", "") in ("1", "true")
        return False

    def to_representation(self, instance):
        """Convert SearchResult to dict.

        Replaces 'text' field with 'snippets' list by default.
        If return_text=1, includes both 'text' and 'snippets'.

        SerializerMethodField is honoured (its bound method runs against
        the SearchResult instance) so subclasses can transform fields —
        notably ``id`` from haystack's "laws.law.123" identifier string
        down to the bare integer Django PK. The naive
        ``getattr(instance, field_name)`` path used previously skipped
        DRF's field-resolution logic and returned the raw haystack
        identifier instead of whatever the method computed. Other
        explicitly-declared field types fall back to
        ``Field.to_representation`` after pulling the value via
        ``get_attribute``.
        """
        result = {}
        return_text = self._should_return_text()

        for field_name, field in self.fields.items():
            if field_name == "text":
                if return_text:
                    result["text"] = getattr(instance, "text", None)
                continue
            if isinstance(field, serializers.SerializerMethodField):
                method = getattr(self, field.method_name or f"get_{field_name}")
                result[field_name] = method(instance)
                continue
            # The auto-added CharField path (see __init__) plus anything
            # a subclass declares as a plain Field. We bypass
            # ``field.get_attribute`` because SearchResult attribute
            # access is dotted (no dict / nested traversal), and use
            # ``field.to_representation`` to honour the field's own
            # coercion (e.g. IntegerField casting).
            value = getattr(instance, field_name, None)
            result[field_name] = (
                field.to_representation(value) if value is not None else None
            )

        result["snippets"] = _build_snippets(instance)
        return result


class SearchFilter(BaseFilterBackend):
    """Filter backend that performs full-text search.

    Reads the ``text`` query parameter (required) and the optional
    citation-graph filters ``cited_law_book`` + ``cited_law_section``
    (paired) or ``cited_case``. Citation filters are silently ignored
    when the view's ``search_models`` does not include ``Case``,
    because ``cited_laws`` / ``cited_cases`` are not populated on the
    Law index. Date-range filtering happens upstream in
    :class:`SearchViewMixin.get_queryset`.
    """

    def get_schema_operation_parameters(self, view):
        return [
            {
                "name": "start_date",
                "required": False,
                "in": "query",
                "description": "Filter results from this date (YYYY-MM-DD).",
                "schema": {"type": "string", "format": "date"},
            },
            {
                "name": "end_date",
                "required": False,
                "in": "query",
                "description": "Filter results up to this date (YYYY-MM-DD).",
                "schema": {"type": "string", "format": "date"},
            },
            {
                "name": "return_text",
                "required": False,
                "in": "query",
                "description": "Set to 1 to include full text in addition to snippets.",
                "schema": {"type": "string", "enum": ["0", "1"]},
            },
            {
                "name": "order_by",
                "required": False,
                "in": "query",
                "description": (
                    "Result order: 'relevance' (default), 'date' (newest "
                    "first), or 'most_cited' (most-cited cases first)."
                ),
                "schema": {
                    "type": "string",
                    "enum": ["relevance", "date", "most_cited"],
                },
            },
            {
                "name": "cited_law_book",
                "required": False,
                "in": "query",
                "description": (
                    "Restrict results to cases citing a law from this book "
                    "(slug, e.g. ``bgb``). Combine with ``cited_law_section``. "
                    "Cases-only; ignored for law search."
                ),
                "schema": {"type": "string"},
            },
            {
                "name": "cited_law_section",
                "required": False,
                "in": "query",
                "description": (
                    "Restrict results to cases citing this law section "
                    "(slug, e.g. ``823``). Requires ``cited_law_book``."
                ),
                "schema": {"type": "string"},
            },
            {
                "name": "cited_case",
                "required": False,
                "in": "query",
                "description": (
                    "Restrict results to cases citing the case with this "
                    "numeric id. Mutually exclusive with "
                    "``cited_law_book``/``cited_law_section``."
                ),
                "schema": {"type": "integer"},
            },
        ]

    def filter_queryset(self, request, queryset, view):
        """Filter queryset based on search text parameter.

        Args:
            request: The HTTP request.
            queryset: A SearchQuerySet to filter.
            view: The view being filtered.

        Returns:
            Filtered SearchQuerySet.
        """
        text = request.query_params.get("text", "").strip()

        if not text:
            raise ValidationError(
                {"text": "The 'text' query parameter is required for search."}
            )

        queryset = queryset.auto_query(prepare_search_query(text))

        # Apply model filter from view
        search_models = getattr(view, "search_models", [])
        if search_models:
            queryset = queryset.models(*search_models)

        # Citation filter only applies when the endpoint searches Cases —
        # ``cited_laws`` / ``cited_cases`` are not populated on the Law
        # index, so a citation filter on /api/laws/search/ would silently
        # zero out the results. Ignore citation params there instead.
        from oldp.apps.cases.models import Case

        if Case in search_models or not search_models:
            queryset = apply_citation_filter(queryset, request.query_params)

        # Optional ordering (parity with the web UI / MCP). Default
        # "relevance" leaves ES scoring. "most_cited" only carries a value
        # on cases; law docs lack the field and sort last — harmless.
        order_by = (request.query_params.get("order_by") or "").strip().lower()
        if order_by == "date":
            queryset = queryset.order_by("-date")
        elif order_by == "most_cited":
            queryset = queryset.order_by("-citing_cases_count")

        return queryset


def search_requires_login(request=None) -> bool:
    """True when the search API is restricted to signed-in users.

    Controlled by the ``API_SEARCH_REQUIRE_AUTH`` setting (off by default).
    Takes an unused ``request`` so it can serve as the ``bypass`` callable of
    ``cache_page_for_anonymous``.
    """
    return bool(getattr(settings, "API_SEARCH_REQUIRE_AUTH", False))


class SearchAccessPermission(BasePermission):
    """Lets everyone search, or only signed-in users if the deployment says so.

    With ``API_SEARCH_REQUIRE_AUTH`` off (the default) every request passes.
    With it on, a request without credentials is rejected with a message that
    says how to sign in. The exception is raised here rather than returning
    ``False`` because DRF drops a permission's ``message`` for unauthenticated
    requests and answers with its generic "credentials were not provided".
    """

    code = "search_authentication_required"

    def has_permission(self, request, view):
        if not search_requires_login():
            return True
        if request.user and request.user.is_authenticated:
            return True
        raise NotAuthenticated(detail=self._message(), code=self.code)

    @staticmethod
    def _message() -> str:
        site = (getattr(settings, "SITE_URL", "") or "").rstrip("/")
        return (
            "The search API is only available to signed-in users. Create a "
            f"free account at {site}{reverse('account_signup')}, create an API "
            f"token at {site}{reverse('account_api')} and send it with your "
            'request in the header "Authorization: Token <your token>".'
        )


class SearchViewMixin:
    """Mixin for views that query the search backend.

    Provides get_queryset() that returns SearchQuerySet with highlighting
    and date range filtering via shared SearchQueryBuilder.
    Configure via:
        - search_models: List of model classes to search
    """

    search_models = []

    def list(self, request, *args, **kwargs):
        try:
            return super().list(request, *args, **kwargs)
        except Exception as exc:
            # Distinguish timeouts (retryable: warm-cache miss) from
            # true backend outages so REST callers can decide whether
            # to retry the same query vs. surface a hard failure.
            if is_search_backend_timeout(exc):
                raise SearchBackendTimeout() from exc
            if is_search_backend_error(exc):
                raise SearchBackendUnavailable() from exc
            raise

    def get_queryset(self):
        """Return a SearchQuerySet with highlighting and date range support."""
        builder = SearchQueryBuilder()
        builder.filter_models(self.search_models)
        builder.filter_review_status("accepted")
        builder.apply_highlight()

        # Apply date range from request params if available
        request = getattr(self, "request", None)
        if request:
            builder.apply_date_range(
                request.query_params.get("start_date", ""),
                request.query_params.get("end_date", ""),
            )

        return builder.build()
