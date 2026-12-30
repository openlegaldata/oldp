"""Human-readable titles and behaviour hints for the OLDP MCP tools.

MCP clients show the tool ``title`` instead of its machine name, and use
the ``ToolAnnotations`` hints (``readOnlyHint``, ``destructiveHint``, ...)
to decide whether a call needs user confirmation. Directories such as the
Claude connector directory require both on every tool.

django-mcp-server registers toolset methods without either, so
:func:`apply_tool_annotations` sets them on the registered tools once all
toolsets are loaded (see :meth:`oldp.apps.mcp.apps.MCPConfig.ready`).

Almost every OLDP tool only reads from the platform's own database and
search index, so tools get :data:`READ_ONLY_HINTS` unless
:data:`TOOL_HINTS` overrides them (e.g. ``submit_feedback``, which sends
an email). When adding a tool, add its title to :data:`TOOL_TITLES` (and
to :data:`TOOL_HINTS` if it is not read-only); the test suite fails for
any registered tool without a title.

Each tool also declares which sign-in it accepts in
``_meta["securitySchemes"]`` (OpenAI Apps SDK). ChatGPT reads it to decide
whether a tool may be called anonymously and when to offer its account
linking: every tool works anonymously and signing in only raises the rate
limit (:data:`OPTIONAL_SIGN_IN`), except the tools in
:data:`SIGN_IN_REQUIRED_TOOLS` (:data:`REQUIRED_SIGN_IN`).
"""

import logging

from mcp.types import ToolAnnotations

logger = logging.getLogger(__name__)

#: Hints shared by all OLDP tools: they never modify data, repeated calls
#: with the same arguments have no additional effect, and they only touch
#: OLDP's own (closed) data set rather than the open web.
READ_ONLY_HINTS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

#: Tool name -> human-readable title shown by MCP clients.
TOOL_TITLES = {
    # Platform / discovery (oldp.apps.mcp.mcp)
    "get_platform_info": "Get platform coverage",
    "whoami": "Show connection and rate limit",
    "search_legal": "Search laws and court decisions",
    # Built-in tool registered by django-mcp-server
    "get_server_instructions": "Get server instructions",
    # Courts (oldp.apps.courts.mcp)
    "list_courts": "List courts",
    "get_court": "Get court details",
    # Laws (oldp.apps.laws.mcp)
    "list_law_books": "List law books",
    "get_law_section": "Get law section",
    "search_laws": "Search laws",
    # Cases (oldp.apps.cases.mcp)
    "search_cases": "Search court decisions",
    "get_similar_cases": "Find similar court decisions",
    "filter_cases": "Filter court decisions",
    "get_case": "Get court decision",
    "get_case_statistics": "Get court decision statistics",
    # References (oldp.apps.references.mcp)
    "validate_citation": "Validate legal citation",
    "get_case_references": "Get references in a decision",
    "get_citing_cases": "Find decisions citing a decision",
    "get_cases_for_law": "Find decisions citing a law",
    # Feedback (oldp.apps.contact.mcp)
    "submit_feedback": "Send feedback to OLDP",
}

#: Tool name -> hints for tools that are not read-only.
TOOL_HINTS = {
    # Sends an email to the OLDP team; repeated calls send repeated emails.
    "submit_feedback": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
}

#: Tools that only signed-in callers may use. Calling one without credentials
#: is answered with an OAuth challenge (see
#: ``oldp.apps.mcp.views.OLDPMCPView.check_permissions``), so a client that
#: signs in only "when the server asks" offers the sign-in instead of showing
#: an error.
SIGN_IN_REQUIRED_TOOLS = frozenset({"submit_feedback"})

#: Tools that query Elasticsearch. With the ``MCP_SEARCH_REQUIRE_AUTH``
#: setting on, anonymous callers outside ``MCP_TRUSTED_ANON_CIDRS`` are asked
#: to sign in before using them (see
#: ``oldp.apps.mcp.views.sign_in_required_tools``). **When adding a tool that
#: reads from the search index, add it here.** The tools keep the
#: :data:`OPTIONAL_SIGN_IN` ``securitySchemes``: whether a caller must sign in
#: depends on the deployment and on where the request comes from, and a
#: client learns it from the sign-in challenge.
SEARCH_TOOLS = frozenset(
    {
        "search_legal",
        "search_cases",
        "search_laws",
        "get_similar_cases",
        "get_citing_cases",
        "get_cases_for_law",
    }
)

#: OAuth scope that MCP connectors request (``scopes_supported`` in the
#: OAuth discovery metadata).
OAUTH_SCOPES = ["read"]

#: ``securitySchemes`` of tools that work anonymously; signing in only
#: raises the rate limit.
OPTIONAL_SIGN_IN = [
    {"type": "noauth"},
    {"type": "oauth2", "scopes": OAUTH_SCOPES},
]

#: ``securitySchemes`` of the tools in :data:`SIGN_IN_REQUIRED_TOOLS`.
REQUIRED_SIGN_IN = [{"type": "oauth2", "scopes": OAUTH_SCOPES}]


def security_schemes(tool_name: str) -> list[dict]:
    """``_meta["securitySchemes"]`` value for the tool ``tool_name``."""
    if tool_name in SIGN_IN_REQUIRED_TOOLS:
        return REQUIRED_SIGN_IN
    return OPTIONAL_SIGN_IN


def remove_disabled_tools(server=None) -> list[str]:
    """Take the tools named in ``MCP_DISABLED_TOOLS`` off the server.

    A removed tool is neither listed by ``tools/list`` nor callable. A
    replica uses this for ``submit_feedback``.

    Args:
        server: The ``DjangoMCP`` server to change. Defaults to
            django-mcp-server's global server, which serves ``/mcp``.

    Returns:
        Names of the tools that were removed. A name that matches no
        registered tool is logged and skipped, so a typo does not go
        unnoticed.
    """
    from django.conf import settings

    if server is None:
        from mcp_server.djangomcp import global_mcp_server

        server = global_mcp_server

    manager = server._tool_manager
    removed = []
    for name in getattr(settings, "MCP_DISABLED_TOOLS", None) or []:
        if manager.get_tool(name) is None:
            logger.warning("MCP_DISABLED_TOOLS names an unknown tool: %r", name)
            continue
        manager.remove_tool(name)
        removed.append(name)
    return removed


def platform_name() -> str:
    """Return the name the MCP server gives the platform.

    ``MCP_PLATFORM_NAME``, or the site title where that is empty (as on a
    replica, which runs under its own name).
    """
    from django.conf import settings

    return getattr(settings, "MCP_PLATFORM_NAME", "") or settings.SITE_TITLE


def server_name() -> str:
    """Return the server name of the MCP handshake (``serverInfo.name``).

    ``MCP_SERVER_NAME``, or a name made from the site title where that is
    empty: lower case, words joined by hyphens.
    """
    from django.conf import settings
    from django.utils.text import slugify

    return (
        getattr(settings, "MCP_SERVER_NAME", "")
        or slugify(settings.SITE_TITLE)
        or "mcp-server"
    )


def apply_server_identity(server=None) -> str:
    """Give the MCP server the configured name and instructions.

    django-mcp-server creates its global server from
    ``DJANGO_MCP_GLOBAL_SERVER_CONFIG`` when it is imported. This sets the
    name from :func:`server_name` and takes the instructions from the
    settings as they are now.

    Args:
        server: The ``DjangoMCP`` server to change. Defaults to
            django-mcp-server's global server, which serves ``/mcp``.

    Returns:
        The name that was set.
    """
    from django.conf import settings

    if server is None:
        from mcp_server.djangomcp import global_mcp_server

        server = global_mcp_server

    name = server_name()
    server._mcp_server.name = name
    config = getattr(settings, "DJANGO_MCP_GLOBAL_SERVER_CONFIG", None) or {}
    if "instructions" in config:
        server._mcp_server.instructions = config["instructions"]
    return name


def apply_tool_annotations(server=None) -> list[str]:
    """Set ``title``, ``annotations`` and ``securitySchemes`` on all tools.

    Args:
        server: The ``DjangoMCP`` server whose tools to annotate. Defaults
            to django-mcp-server's global server, which serves ``/mcp``.

    Returns:
        Names of registered tools that have no entry in
        :data:`TOOL_TITLES`. They still get hints but no title; a
        warning is logged for each.
    """
    if server is None:
        from mcp_server.djangomcp import global_mcp_server

        server = global_mcp_server

    untitled = []
    for tool in server._tool_manager.list_tools():
        title = TOOL_TITLES.get(tool.name)
        if title is None:
            untitled.append(tool.name)
            logger.warning("MCP tool %r has no title in TOOL_TITLES", tool.name)
        tool.title = title
        hints = TOOL_HINTS.get(tool.name, READ_ONLY_HINTS)
        tool.annotations = ToolAnnotations(title=title, **hints)
        tool.meta = {
            **(tool.meta or {}),
            "securitySchemes": security_schemes(tool.name),
        }
    return untitled
