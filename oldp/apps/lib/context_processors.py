from django.conf import settings
from django.urls import NoReverseMatch, reverse

from oldp.apps.lib.apps import DEBUG_CONTENT
from oldp.utils.version import get_version

_api_info_url = None
_app_version = None


def _legal_pages():
    """Footer links of the replica layout (imported late: app loading order)."""
    from oldp.apps.pages.renderer import legal_pages

    return legal_pages()


def _theme():
    """Theme variables of the replica layout (imported late, as above)."""
    from oldp.apps.lib.theme import theme_context

    return theme_context()


def global_context_processor(request):
    """Global template variables"""
    global _api_info_url, _app_version
    if _api_info_url is None:
        try:
            _api_info_url = reverse("flatpages", kwargs={"url": "/api/"})
        except NoReverseMatch:  # a deployment without the website's pages
            _api_info_url = ""
    if _app_version is None:
        _app_version = get_version()

    return {
        "title": None,  # replace with views or use title from templates
        # The frame around every page; base.html extends it.
        "base_layout_template": settings.BASE_LAYOUT_TEMPLATE,
        # The bare frame of the error pages and the OAuth consent page.
        "micro_layout_template": settings.MICRO_LAYOUT_TEMPLATE,
        "replica_mode": settings.REPLICA_MODE,
        "replica_legal_pages": _legal_pages() if settings.REPLICA_MODE else (),
        "site_title": settings.SITE_TITLE,
        "site_email": settings.SITE_EMAIL,
        "site_url": settings.SITE_URL.rstrip("/"),
        # Logo, favicon and stylesheets of the replica layout.
        **(_theme() if settings.REPLICA_MODE else {}),
        "site_domain": None,
        "site_icon": settings.SITE_ICON,
        "site_twitter_url": settings.SITE_TWITTER_URL,
        "site_github_url": settings.SITE_GITHUB_URL,
        "site_blog_url": settings.SITE_BLOG_URL,
        "site_linkedin_url": settings.SITE_LINKEDIN_URL,
        "site_discord_url": settings.SITE_DISCORD_URL,
        "site_api_docs_url": settings.SITE_API_DOCS_URL,
        "site_mcp_docs_url": settings.SITE_MCP_DOCS_URL,
        "matomo_url": settings.MATOMO_URL,
        "matomo_site_id": settings.MATOMO_SITE_ID,
        "canonical": "",
        "nav": "",
        "searchQuery": "",
        "api_info_url": _api_info_url,
        "debug": settings.DEBUG,
        "debug_content": DEBUG_CONTENT,
        "app_version": _app_version,
    }
