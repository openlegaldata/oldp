"""URL configuration of a replica (``ReplicaSettings``, docs/replica.md).

A replica serves a copy of the public data to signed-in users, first of all
through the REST API and MCP. This is the list of what it routes; a route
that is not here does not exist on a replica. Routed:

- ``api/``: the read endpoints (``oldp.api.urls_replica``), each wrapped so
  that it needs a signed-in user and a safe method;
- ``mcp`` and the OAuth endpoints that MCP clients use to sign in;
- login, logout and the password pages (accounts are created by command, so
  there is no signup);
- the pages on which a user lists, creates and revokes API tokens;
- ``pages/<slug>/``: the legal pages of the replica's operator.

Not routed: the Django admin, signup and social login, profile and
newsletter pages, the contact form, annotations, the citation pages,
sitemaps and media files. The content pages (cases, laws, courts, search)
are not routed yet either; docs/replica.md, "Content pages", says what
adding them takes.

Pages that only show something are limited to GET and HEAD here, so that
the routes taking a POST are exactly those listed in the test below.

Every route added here must be covered by
``oldp.api.tests.test_replica_routes``, which walks this URLconf and fails
for a route that answers an anonymous or a writing request without being on
its list of exceptions.
"""

from allauth.account import views as allauth_views
from django.http import HttpResponse
from django.urls import include, path, re_path
from django.views.decorators.http import require_safe
from django.views.generic import RedirectView
from oauth2_provider import views as oauth_views

from oldp.apps.accounts import views as account_views
from oldp.apps.lib.theme import theme_css_view
from oldp.apps.mcp.oauth_views import (
    DynamicClientRegistrationView,
    oauth_authorization_server_view,
    oauth_protected_resource_view,
)
from oldp.apps.mcp.views import OLDPMCPView
from oldp.apps.pages.views import page_view

# Error pages use the replica layout through MICRO_LAYOUT_TEMPLATE.
handler500 = "oldp.apps.homepage.views.error500_view"
handler404 = "oldp.apps.homepage.views.error404_view"
handler403 = "oldp.apps.homepage.views.error_permission_denied_view"
handler400 = "oldp.apps.homepage.views.error_bad_request_view"


@require_safe
def robots_txt(request):
    """Keep crawlers out: nothing here is meant to be indexed."""
    return HttpResponse("User-agent: *\nDisallow: /\n", content_type="text/plain")


account_patterns = [
    path("login/", allauth_views.login, name="account_login"),
    path("logout/", allauth_views.logout, name="account_logout"),
    path("inactive/", allauth_views.account_inactive, name="account_inactive"),
    path(
        "password/change/",
        allauth_views.password_change,
        name="account_change_password",
    ),
    path("password/set/", allauth_views.password_set, name="account_set_password"),
    path(
        "password/reset/",
        allauth_views.password_reset,
        name="account_reset_password",
    ),
    path(
        "password/reset/done/",
        allauth_views.password_reset_done,
        name="account_reset_password_done",
    ),
    re_path(
        r"^password/reset/key/(?P<uidb36>[0-9A-Za-z]+)-(?P<key>.+)/$",
        allauth_views.password_reset_from_key,
        name="account_reset_password_from_key",
    ),
    path(
        "password/reset/key/done/",
        allauth_views.password_reset_from_key_done,
        name="account_reset_password_from_key_done",
    ),
    # API tokens (the multi-token pages; the legacy single token is not offered)
    path(
        "api/tokens/",
        require_safe(account_views.api_tokens_list_view),
        name="account_api_tokens",
    ),
    path(
        "api/tokens/create/",
        account_views.api_token_create_view,
        name="account_api_token_create",
    ),
    path(
        "api/tokens/<int:token_id>/revoke/",
        account_views.api_token_revoke_view,
        name="account_api_token_revoke",
    ),
]

# What an MCP client needs to sign a user in: the OAuth endpoints, the
# discovery documents and client registration. The OAuth toolkit's pages for
# managing applications and tokens, its device flow and OpenID Connect are
# left out.
oauth_patterns = (
    [
        path(
            "authorize/",
            oauth_views.AuthorizationView.as_view(),
            name="authorize",
        ),
        path("token/", oauth_views.TokenView.as_view(), name="token"),
        path(
            "revoke_token/",
            oauth_views.RevokeTokenView.as_view(),
            name="revoke-token",
        ),
    ],
    "oauth2_provider",
)

well_known_patterns = [
    path(
        ".well-known/oauth-protected-resource",
        oauth_protected_resource_view,
        name="oauth_protected_resource",
    ),
    path(
        ".well-known/oauth-authorization-server",
        oauth_authorization_server_view,
        name="oauth_authorization_server",
    ),
    path(
        "mcp/.well-known/oauth-protected-resource",
        oauth_protected_resource_view,
        name="mcp_oauth_protected_resource",
    ),
    path(
        "mcp/.well-known/oauth-authorization-server",
        oauth_authorization_server_view,
        name="mcp_oauth_authorization_server",
    ),
    path(
        ".well-known/oauth-protected-resource/mcp",
        oauth_protected_resource_view,
        name="oauth_protected_resource_rfc9728",
    ),
    path(
        ".well-known/oauth-authorization-server/mcp",
        oauth_authorization_server_view,
        name="oauth_authorization_server_rfc9728",
    ),
]

urlpatterns = [
    path("api/", include("oldp.api.urls_replica")),
    path("mcp", OLDPMCPView.as_view(), name="mcp_endpoint"),
    path("oauth/", include(oauth_patterns, namespace="oauth2_provider")),
    path(
        "oauth/register/",
        DynamicClientRegistrationView.as_view(),
        name="oauth_dcr",
    ),
    *well_known_patterns,
    path("accounts/", include(account_patterns)),
    re_path(
        r"^pages/(?P<slug>[\w-]+)/$", require_safe(page_view), name="markdown_page"
    ),
    path("robots.txt", robots_txt, name="robots_txt"),
    # The colours of the layout (THEME_* settings) as a stylesheet.
    path("theme.css", theme_css_view, name="theme_css"),
    # The start page of a signed-in user is the token page; everybody else
    # is sent to the login page by that page.
    path(
        "",
        RedirectView.as_view(
            pattern_name="account_api_tokens",
            permanent=False,
            http_method_names=["get", "head"],
        ),
        name="replica_home",
    ),
]
