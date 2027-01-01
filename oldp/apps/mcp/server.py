"""The MCP server behind ``/mcp``: the MCP SDK served from a Django view.

The SDK speaks ASGI, this project runs under WSGI. :class:`DjangoMCP` turns
one Django request into one ASGI call to the SDK's Streamable HTTP transport
and the answer back into a Django response. The transport runs stateless and
answers with JSON, so a request needs no session and no open stream.

Tools are declared as :class:`MCPToolset` subclasses in the ``mcp`` module of
an app. Every public method becomes a tool; while it runs, ``self.request``
is the Django request (user, auth, headers).
"""

import contextvars
import inspect
import logging
from types import SimpleNamespace

from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings
from django.db.models import QuerySet
from django.http import HttpResponse
from django.utils.module_loading import autodiscover_modules
from mcp.server.mcpserver import MCPServer
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

logger = logging.getLogger(__name__)

#: The Django request that the current MCP message came in with.
django_request_ctx = contextvars.ContextVar("django_request")


def _asgi_scope(request, body: bytes) -> dict:
    """ASGI HTTP scope for the Django ``request`` with the given ``body``."""
    headers = [
        (key.lower().encode("latin-1"), value.encode("latin-1"))
        for key, value in request.headers.items()
        if key.lower() != "content-length"
    ]
    headers.append((b"content-length", str(len(body)).encode("latin-1")))
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": request.method,
        "headers": headers,
        "path": request.path,
        "raw_path": request.get_full_path().encode("utf-8"),
        "query_string": request.META.get("QUERY_STRING", "").encode("latin-1"),
        "scheme": "https" if request.is_secure() else "http",
        "client": (request.META.get("REMOTE_ADDR"), 0),
        "server": (request.get_host(), int(request.get_port())),
    }


async def _call_transport(request, body: bytes, manager) -> HttpResponse:
    """Hand one request to the SDK transport and collect its answer."""
    django_request_ctx.set(request)
    status = {}
    response_headers = []
    response_body = bytearray()
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            # The whole body went out in one message. A second call means the
            # transport waits for the client to go away, which it never does
            # here: the answer is collected, not streamed.
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            status["code"] = message["status"]
            response_headers.extend(message.get("headers", []))
        elif message["type"] == "http.response.body":
            response_body.extend(message.get("body", b""))

    async with manager.run():
        await manager.handle_request(_asgi_scope(request, body), receive, send)

    response = HttpResponse(bytes(response_body), status=status.get("code", 500))
    for key, value in response_headers:
        name = key.decode("latin-1")
        if name.lower() != "content-length":
            response[name] = value.decode("latin-1")
    return response


def _request_body(request) -> bytes:
    """Raw body of a DRF or Django request."""
    return getattr(request, "_request", request).body


class DjangoMCP(MCPServer):
    """An MCP server whose requests arrive through a Django view."""

    def __init__(self, name=None, instructions=None, **_ignored):
        from oldp import __version__

        # log_level=None: logging is configured by Django, not by the SDK.
        # subscriptions=False: nothing is pushed, every answer is one response.
        super().__init__(
            name=name or "oldp",
            instructions=instructions,
            version=__version__,
            log_level=None,
            subscriptions=False,
        )

        if getattr(settings, "DJANGO_MCP_GET_SERVER_INSTRUCTIONS_TOOL", True):

            async def get_server_instructions() -> str:
                """Return MCP server instructions (if any). Always call first."""
                return self._lowlevel_server.instructions or ""

            self._tool_manager.add_tool(
                get_server_instructions, structured_output=False
            )

    def _new_session_manager(self) -> StreamableHTTPSessionManager:
        # One manager per request: it owns a task group that lives as long as
        # the request, and the SDK allows run() only once per instance.
        return StreamableHTTPSessionManager(
            app=self._lowlevel_server,
            json_response=True,
            stateless=True,
        )

    def handle_django_request(self, request) -> HttpResponse:
        """Answer the MCP message in ``request``."""
        return async_to_sync(_call_transport)(
            request, _request_body(request), self._new_session_manager()
        )

    def register_mcptoolset(self, toolset) -> list:
        """Register every public method of ``toolset`` as a tool."""
        return toolset._add_tools_to(self._tool_manager)


global_mcp_server = DjangoMCP(
    **(getattr(settings, "DJANGO_MCP_GLOBAL_SERVER_CONFIG", None) or {})
)


class ToolsetMeta(type):
    """Keeps a registry of all :class:`MCPToolset` subclasses."""

    registry: dict = {}

    def __init__(cls, name, bases, namespace):
        super().__init__(name, bases, namespace)
        if bases:
            ToolsetMeta.registry[f"{cls.__module__}.{cls.__qualname__}"] = cls


def _toolset_caller(toolset_class, method_name):
    """Tool function that runs ``method_name`` on a fresh toolset instance."""

    def call_sync(request, kwargs):
        instance = toolset_class(request=request)
        try:
            result = getattr(instance, method_name)(**kwargs)
        except Exception:
            logger.exception("Error in MCP tool %s", method_name)
            raise
        return list(result) if isinstance(result, QuerySet) else result

    async def call(**kwargs):
        request = django_request_ctx.get(SimpleNamespace())
        return await sync_to_async(call_sync)(request, kwargs)

    return call


class MCPToolset(metaclass=ToolsetMeta):
    """Base class of a group of tools.

    Every method whose name does not start with ``_`` is published as a tool.
    Name, description and input schema come from the method's name, docstring
    and signature.
    """

    #: The server to register on. ``None``: the global server behind ``/mcp``.
    mcp_server: DjangoMCP | None = None

    def __init__(self, context=None, request=None):
        self.context = context
        self.request = request

    def _add_tools_to(self, tool_manager) -> list:
        tools = []
        for name, method in inspect.getmembers(self, predicate=inspect.ismethod):
            if name.startswith("_"):
                continue
            # The async wrapper only gives the SDK the signature to build the
            # schema from; calls go through a fresh instance per request.
            tool = tool_manager.add_tool(sync_to_async(method))
            tool.fn = _toolset_caller(type(self), name)
            tool.context_kwarg = None
            tools.append(tool)
        return tools


def init() -> None:
    """Import the ``mcp`` module of every app and register its toolsets."""
    autodiscover_modules("mcp")
    for toolset_class in ToolsetMeta.registry.values():
        server = toolset_class.mcp_server or global_mcp_server
        server.register_mcptoolset(toolset_class())
