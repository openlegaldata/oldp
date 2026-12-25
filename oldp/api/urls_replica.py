"""API routes of a replica: the read endpoints of ``oldp.api.urls`` only.

Every view is registered through ``oldp.api.replica`` and so needs a signed-in
user and a safe HTTP method. The one exception is ``version/``, which
reports the running build and the data's age to monitors and deploy scripts
and shows nothing about content or callers.

Not routed here: ``users``, ``me/`` and its sub-resources, ``token-auth/``,
the annotation endpoints, and with them every create, update and delete
operation. Route names are the same as on the full site, because
serializers and messages reverse them.
"""

from django.conf import settings
from django.urls import include, re_path
from drf_yasg.views import get_schema_view

from oldp.api import API_INFO, SchemaGenerator
from oldp.api.replica import ReplicaRouter, read_only
from oldp.api.version import VersionView
from oldp.api.views import CityViewSet, CountryViewSet, CourtViewSet, StateViewSet
from oldp.apps.accounts.api_views import WhoAmIView
from oldp.apps.accounts.permissions import ReplicaReadOnly
from oldp.apps.cases.api_views import CaseSearchViewSet, CaseViewSet
from oldp.apps.cases.stats_api_views import CaseStatsViewSet
from oldp.apps.laws.api_views import LawBookViewSet, LawSearchViewSet, LawViewSet
from oldp.apps.references.api_views import CitationViewSet, ReferenceViewSet
from oldp.utils.cache_per_user import cache_per_role

router = ReplicaRouter()
router.APIRootView.__doc__ = (
    "REST API. Provides access to cases, laws, courts, and related legal data."
)

# Search views (must be declared before model views)
router.register(r"laws/search", LawSearchViewSet, basename="law-search")
router.register(r"cases/search", CaseSearchViewSet, basename="case-search")
router.register(r"cases/stats", CaseStatsViewSet, basename="case-stats")

# Model views
router.register(r"laws", LawViewSet)
router.register(r"law_books", LawBookViewSet)
router.register(r"cases", CaseViewSet)
router.register(r"courts", CourtViewSet)
router.register(r"cities", CityViewSet)
router.register(r"states", StateViewSet)
router.register(r"countries", CountryViewSet)
router.register(r"references", ReferenceViewSet, basename="reference")
router.register(r"citations", CitationViewSet, basename="citation")


class ReplicaSchemaGenerator(SchemaGenerator):
    """Documents the REST API, not the other endpoints of the server.

    The MCP endpoint and OAuth client registration are DRF views too; they
    are described by their own protocols and are left out of the schema.
    """

    def get_endpoints(self, request):
        """Return the endpoints below ``/api/``."""
        endpoints = super().get_endpoints(request)
        return {
            path: endpoint
            for path, endpoint in endpoints.items()
            if path.startswith("/api/")
        }


# The schema lists the replica's routes only, and only to signed-in users.
schema_view = get_schema_view(
    API_INFO,
    validators=["flex", "ssv"],
    public=True,
    generator_class=ReplicaSchemaGenerator,
    urlconf="oldp.urls_replica",
    permission_classes=(ReplicaReadOnly,),
)

urlpatterns = [
    re_path(
        r"^schema(?P<format>\.json|\.yaml)$",
        cache_per_role(settings.CACHE_TTL)(schema_view.without_ui(cache_timeout=None)),
        name="schema-json",
    ),
    re_path(
        r"^schema/$",
        cache_per_role(settings.CACHE_TTL)(
            schema_view.with_ui("swagger", cache_timeout=None)
        ),
        name="schema-swagger-ui",
    ),
    re_path(
        r"^docs/$",
        cache_per_role(settings.CACHE_TTL)(
            schema_view.with_ui("redoc", cache_timeout=None)
        ),
        name="schema-redoc",
    ),
    re_path(r"^whoami/$", read_only(WhoAmIView).as_view(), name="api-whoami"),
    # Open on purpose, see the module docstring.
    re_path(r"^version/$", VersionView.as_view(), name="api-version"),
    re_path(r"^", include(router.urls)),
]
