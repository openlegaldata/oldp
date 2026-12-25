from django.conf import settings
from drf_yasg import openapi
from drf_yasg.generators import OpenAPISchemaGenerator
from drf_yasg.views import get_schema_view
from rest_framework.exceptions import NotFound
from rest_framework.pagination import LimitOffsetPagination, PageNumberPagination
from rest_framework.permissions import DjangoModelPermissionsOrAnonReadOnly

from oldp.utils.cached_count_paginator import (
    CachedCountPaginator,
    cached_queryset_count,
)


def api_info() -> openapi.Info:
    """Return title, description and contact of the API documentation.

    They name the site: ``SITE_TITLE``, ``SITE_EMAIL`` and ``API_TERMS_URL``
    (``SITE_URL`` where that is empty).
    """
    title = settings.SITE_TITLE
    url = getattr(settings, "API_TERMS_URL", "") or settings.SITE_URL
    return openapi.Info(
        title=f"{title} API",
        default_version="v1",
        description=f"With the {title} API you can access various data from the legal domain, e.g. law text or "
        "case files. The data may be used for semantic analysis or to create statistics. "
        f"For more information visit our website. {url}",
        terms_of_service=url,
        contact=openapi.Contact(email=settings.SITE_EMAIL),
        license=openapi.License(name="MIT License"),
    )


class SchemaGenerator(OpenAPISchemaGenerator):
    """Schema generator that reads the API's title from the settings.

    drf-yasg hands the ``info`` given to ``get_schema_view`` to the
    generator of every request; this one asks :func:`api_info` instead.
    """

    def __init__(self, info, *args, **kwargs):
        super().__init__(api_info(), *args, **kwargs)


# Kept for code that imports it; the schema views use ``api_info()``.
API_INFO = api_info()

schema_view = get_schema_view(
    API_INFO,
    validators=["flex", "ssv"],
    public=True,
    generator_class=SchemaGenerator,
    permission_classes=(DjangoModelPermissionsOrAnonReadOnly,),
)


def max_page_size() -> int:
    """Largest page size a request may ask for (``API_MAX_PAGE_SIZE``)."""
    return int(getattr(settings, "API_MAX_PAGE_SIZE", 1000))


def _reject_deep_offset(request, max_offset):
    offset = request.query_params.get("offset")
    if offset is None:
        return
    try:
        offset = int(offset)
    except (TypeError, ValueError):
        return
    if offset > max_offset:
        raise NotFound(
            f"Offset {offset} exceeds maximum of {max_offset}. "
            f"For bulk access use {settings.BULK_EXPORT_URL}"
        )


class SmallResultsSetPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    django_paginator_class = CachedCountPaginator

    @property
    def max_page_size(self):
        return max_page_size()

    def paginate_queryset(self, queryset, request, view=None):
        _reject_deep_offset(request, settings.PAGINATE_UNTIL * self.max_page_size)
        page_number = request.query_params.get(self.page_query_param, 1)
        try:
            page_number = int(page_number)
        except (TypeError, ValueError):
            page_number = 1
        if page_number > settings.PAGINATE_UNTIL:
            raise NotFound(
                f"Page {page_number} exceeds maximum of {settings.PAGINATE_UNTIL}. "
                f"For bulk access use {settings.BULK_EXPORT_URL}"
            )
        return super().paginate_queryset(queryset, request, view)


class CappedLimitOffsetPagination(LimitOffsetPagination):
    default_limit = 50

    @property
    def max_limit(self):
        return max_page_size()

    def paginate_queryset(self, queryset, request, view=None):
        _reject_deep_offset(request, settings.PAGINATE_UNTIL * self.max_limit)
        return super().paginate_queryset(queryset, request, view)

    def get_count(self, queryset):
        """Cache the pagination ``COUNT(*)``.

        ``SmallResultsSetPagination`` gets this for free via
        ``django_paginator_class = CachedCountPaginator``, but
        ``LimitOffsetPagination`` never builds a Django ``Paginator`` — it
        calls ``queryset.count()`` here directly, so the cache was bypassed on
        every endpoint using the *default* pagination class (references, laws,
        courts...). The prod slow log showed the cost: a bare
        ``SELECT COUNT(*) FROM references_reference`` examining 18.6M rows at
        ~3.3s a call.
        """
        return cached_queryset_count(queryset)
