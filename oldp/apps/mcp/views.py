"""MCP endpoint view with OAuth2 authentication and MCP-specific throttling."""

import fnmatch
import json
import logging
from urllib.parse import urlparse

from django.conf import settings
from django.http import Http404, HttpResponse, HttpResponseNotAllowed, JsonResponse
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET
from oauth2_provider.contrib.rest_framework import OAuth2Authentication
from rest_framework.authentication import (
    SessionAuthentication,
    get_authorization_header,
)
from rest_framework.exceptions import (
    AuthenticationFailed,
    NotAuthenticated,
    PermissionDenied,
)
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView

from oldp.apps.accounts.authentication import CombinedTokenAuthentication
from oldp.apps.mcp.annotations import (
    OAUTH_SCOPES,
    SEARCH_TOOLS,
    SIGN_IN_REQUIRED_TOOLS,
)
from oldp.apps.mcp.server import global_mcp_server
from oldp.apps.mcp.throttles import MCP_THROTTLE_CLASSES, is_trusted_anon_request
from oldp.utils.log_privacy import query_text_logged

logger = logging.getLogger("oldp.mcp.transport")


def _called_tools(body: bytes) -> set[str]:
    """Names of the tools that a JSON-RPC request body calls (``tools/call``).

    Handles single messages and batches. Anything unparseable yields an
    empty set; the MCP SDK rejects such bodies itself.
    """
    try:
        message = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return set()
    messages = message if isinstance(message, list) else [message]
    names = set()
    for item in messages:
        if not isinstance(item, dict) or item.get("method") != "tools/call":
            continue
        params = item.get("params")
        if isinstance(params, dict) and isinstance(params.get("name"), str):
            names.add(params["name"])
    return names


def _sign_in_message(tools) -> str:
    """Explanation for anonymous callers of the sign-in-only ``tools``."""
    return (
        f"{', '.join(tools)} requires a signed-in connection. Sign in "
        f"with your {_site_short_name()} account (OAuth) or send an API token, "
        "then retry."
    )


def _site_short_name() -> str:
    """Short name of the site in messages: ``SITE_NAME``, else the title."""
    return getattr(settings, "SITE_NAME", "") or settings.SITE_TITLE


def mcp_requires_sign_in() -> bool:
    """True when the deployment closes ``/mcp`` to anonymous clients.

    Controlled by the ``MCP_REQUIRE_AUTH`` setting (off by default).
    """
    return bool(getattr(settings, "MCP_REQUIRE_AUTH", False))


def sign_in_required_tools(request) -> frozenset[str]:
    """Tools that an anonymous ``request`` may not call.

    Always ``SIGN_IN_REQUIRED_TOOLS``. With ``MCP_SEARCH_REQUIRE_AUTH`` on,
    also the Elasticsearch-backed ``SEARCH_TOOLS``, unless the request comes
    from a trusted connector service (``MCP_TRUSTED_ANON_CIDRS``): its
    anonymous users stay capped by their shared rate-limit bucket instead.
    """
    if getattr(settings, "MCP_SEARCH_REQUIRE_AUTH", False) and not (
        is_trusted_anon_request(request)
    ):
        return SIGN_IN_REQUIRED_TOOLS | SEARCH_TOOLS
    return SIGN_IN_REQUIRED_TOOLS


def _chatgpt_sign_in_call(body: bytes, tools=SIGN_IN_REQUIRED_TOOLS) -> dict | None:
    """A ChatGPT ``tools/call`` of a sign-in-only tool, or ``None``.

    ChatGPT sends ``_meta["openai/..."]`` fields (``openai/subject``,
    ``openai/locale``, ...) with every tool call. It shows its account
    linking for a tool error result that carries
    ``_meta["mcp/www_authenticate"]`` rather than for an HTTP 401, so
    such calls get that result (:meth:`OLDPMCPView.post`). The fields only
    select the format of the challenge; they never grant access. Batches
    keep the HTTP 401.

    Args:
        body: The raw request body.
        tools: Names of the tools the caller has to sign in for (see
            :func:`sign_in_required_tools`).

    Returns:
        The JSON-RPC message, if ``body`` is a single ``tools/call`` of a
        tool in ``tools`` with ``openai/`` request meta.
    """
    try:
        message = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(message, dict) or message.get("method") != "tools/call":
        return None
    params = message.get("params")
    if not isinstance(params, dict) or params.get("name") not in tools:
        return None
    meta = params.get("_meta")
    if not isinstance(meta, dict) or not any(
        str(key).startswith("openai/") for key in meta
    ):
        return None
    return message


def protected_resource_metadata_url(request) -> str:
    """Absolute URL of the RFC 9728 metadata document for ``/mcp``."""
    return request.build_absolute_uri(reverse("oauth_protected_resource_rfc9728"))


def _jsonrpc_method(body: bytes) -> str:
    """JSON-RPC method of a request body, for logs (never the params)."""
    try:
        message = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return "<unparseable>"
    if isinstance(message, list):
        return f"<batch of {len(message)}>"
    if not isinstance(message, dict):
        return f"<{type(message).__name__}>"
    if "method" not in message:
        return "<response>" if "result" in message or "error" in message else "<none>"
    return str(message["method"])[:64]


def _reason_code(response) -> str:
    """The machine-readable part of a 4xx answer: an error code, no text."""
    data = getattr(response, "data", None)
    if data is None and not getattr(response, "streaming", False):
        try:
            data = json.loads(response.content)
        except ValueError:
            data = None
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict) and "code" in error:
            return f"jsonrpc_error={str(error['code'])[:16]}"
        if "code" in data:
            return f"code={str(data['code'])[:40]}"
    return "-"


def log_rejected_mcp_request(request, response) -> None:
    """Log why the MCP endpoint answered with a 4xx status.

    Requests are rejected before any tool runs: by DRF (a body that is not
    JSON fails in OAuth2 authentication, which reads ``request.POST``; bad
    credentials; throttling) or by the MCP SDK (a body that is not one
    JSON-RPC message, an unsupported ``MCP-Protocol-Version``). Only the
    response body says why, and no access log keeps it. Logs that reason
    with the JSON-RPC method and the transport headers. Tool arguments are
    not logged; where ``LOG_QUERY_TEXT`` is off, the reason is cut down to
    its error code, because an error text can quote the body.
    """
    try:
        body = request.body
    except Exception:  # body stream already consumed
        body = b""
    if getattr(response, "data", None) is not None:  # DRF error, not rendered yet
        reason = json.dumps(response.data, ensure_ascii=False)[:300]
    elif getattr(response, "streaming", False):
        reason = ""
    else:
        reason = response.content[:300].decode("utf-8", "replace")
    if not query_text_logged():
        # The SDK's validation errors quote the body they could not read,
        # and with it tool arguments. Keep the error code, drop the text.
        reason = _reason_code(response)
    logger.warning(
        "mcp_request_rejected status=%s method=%s protocol_version=%s "
        "content_type=%s accept=%s body_bytes=%s user_agent=%s reason=%s",
        response.status_code,
        _jsonrpc_method(body),
        request.headers.get("MCP-Protocol-Version", "-"),
        request.headers.get("Content-Type", "-"),
        request.headers.get("Accept", "-"),
        len(body),
        request.headers.get("User-Agent", "-")[:80],
        reason,
    )


def _origin_from_url(url: str) -> str:
    """Return the scheme+host origin from a URL or an empty string."""
    parsed = urlparse((url or "").strip())
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}".lower()


def _origin_matches(pattern: str, origin: str) -> bool:
    """Return whether an origin matches an exact or wildcard trusted pattern."""
    pattern = (pattern or "").rstrip("/").lower()
    origin = (origin or "").rstrip("/").lower()
    if not pattern or not origin:
        return False
    if "*" in pattern:
        return fnmatch.fnmatchcase(origin, pattern)
    return origin == pattern


class StrictOAuth2Authentication(OAuth2Authentication):
    """OAuth2 auth that rejects invalid Bearer headers instead of ignoring them."""

    def authenticate(self, request):
        result = super().authenticate(request)
        if result is not None:
            user = result[0]
            # The OAuth toolkit validates the token, not the account behind
            # it: without this check a disabled user's access token keeps
            # working until it expires.
            if user is not None and not user.is_active:
                raise AuthenticationFailed("User inactive or deleted.")
            return result

        auth = get_authorization_header(request).split()
        if auth and auth[0].lower() == b"bearer":
            raise AuthenticationFailed("Invalid bearer token.")
        return None

    def authenticate_header(self, request):
        """Bearer challenge that points MCP clients at the OAuth metadata.

        The MCP authorization spec requires a 401 to carry
        ``resource_metadata`` (RFC 9728) so that the client can find the
        authorization server and start the sign-in.
        """
        header = super().authenticate_header(request)
        return (
            f'{header},resource_metadata="{protected_resource_metadata_url(request)}"'
        )


@method_decorator(csrf_exempt, name="dispatch")
class MCPServerStreamableHttpView(APIView):
    """Streamable HTTP endpoint of :data:`global_mcp_server`."""

    mcp_server = global_mcp_server

    def post(self, request, *args, **kwargs):
        return self.mcp_server.handle_django_request(request)

    def delete(self, request, *args, **kwargs):
        # Stateless: there is no session to end.
        return HttpResponse(status=200, content="Session destroyed")


class OLDPMCPView(MCPServerStreamableHttpView):
    """MCP Streamable HTTP endpoint.

    Supports anonymous access (no authentication required) with rate limiting.
    Authenticated users (via OAuth2 or API token) get higher rate limits.

    **POST-only by design.** The Streamable HTTP transport allows a server to
    expose a GET SSE stream for server-initiated messages; this one does not,
    because every tool here is request/response and nothing is pushed. GET is
    answered with ``405`` and an ``Allow: POST, DELETE, OPTIONS`` header, which
    is the spec-correct way to decline it -- a conforming client falls back to
    POST-only operation. The 405s in the access log (1,142 over a 30-day window
    against 13.3k successful calls) are clients probing for that stream, not
    failures.

    Keep this contract deliberate: adding a GET stream later is a transport
    change, not a routing tweak, because it implies session resumability and
    server-initiated delivery.
    """

    authentication_classes = [
        StrictOAuth2Authentication,
        CombinedTokenAuthentication,
        SessionAuthentication,
    ]
    permission_classes = [AllowAny]
    throttle_classes = MCP_THROTTLE_CLASSES
    http_method_names = ["post", "delete", "options"]

    def dispatch(self, request, *args, **kwargs):
        """Return method errors before DRF content negotiation runs."""
        if request.method == "GET":
            return HttpResponseNotAllowed(["POST", "DELETE"])
        return super().dispatch(request, *args, **kwargs)

    def finalize_response(self, request, response, *args, **kwargs):
        """Log the reason for every 4xx answer (SDK, auth, parse, throttle)."""
        response = super().finalize_response(request, response, *args, **kwargs)
        if 400 <= response.status_code < 500:
            log_rejected_mcp_request(request, response)
        return response

    def check_permissions(self, request):
        """Ask anonymous callers of sign-in-only tools to sign in (HTTP 401).

        With ``MCP_REQUIRE_AUTH`` on, every request without credentials is
        answered that way, whatever it asks for.

        Otherwise the endpoint itself is open to anonymous callers. A ``tools/call``
        for a sign-in-only tool (:func:`sign_in_required_tools`: always
        ``SIGN_IN_REQUIRED_TOOLS``, plus the search tools if the deployment
        restricts them) without credentials raises ``NotAuthenticated``; DRF answers it with HTTP 401 and the
        ``WWW-Authenticate`` challenge of ``StrictOAuth2Authentication``.
        Calls from ChatGPT are let through and answered by :meth:`post`
        with a tool error result instead (see :func:`_chatgpt_sign_in_call`).
        """
        super().check_permissions(request)
        if getattr(request.user, "is_authenticated", False):
            return
        if mcp_requires_sign_in():
            # Closed deployment: no message of an anonymous client is
            # handled, connection setup included. The 401 carries the
            # challenge that starts the client's OAuth flow.
            logger.info("mcp_sign_in_requested tool=* format=401")
            raise NotAuthenticated(
                "This MCP server requires a signed-in connection. Sign in "
                "with your account (OAuth) or send an API token, then retry."
            )
        if request.method != "POST":
            return
        try:
            body = request.body
        except Exception:  # stream already consumed; the tool refuses itself
            return
        required = sign_in_required_tools(request)
        blocked = sorted(_called_tools(body) & required)
        if blocked and _chatgpt_sign_in_call(body, required) is None:
            logger.info("mcp_sign_in_requested tool=%s format=401", ",".join(blocked))
            raise NotAuthenticated(_sign_in_message(blocked))

    def post(self, request, *args, **kwargs):
        """Handle an MCP message; ChatGPT sign-in calls get a challenge result."""
        if (
            not getattr(request.user, "is_authenticated", False)
            and not mcp_requires_sign_in()
        ):
            try:
                message = _chatgpt_sign_in_call(
                    request.body, sign_in_required_tools(request)
                )
            except Exception:  # stream already consumed; the tool refuses itself
                message = None
            if message is not None:
                return self._sign_in_tool_result(request, message)
        return super().post(request, *args, **kwargs)

    @staticmethod
    def _sign_in_tool_result(request, message: dict) -> JsonResponse:
        """Tool error result whose ``mcp/www_authenticate`` starts ChatGPT's sign-in.

        The OpenAI Apps SDK requires ``error`` and ``error_description`` in
        the challenge, next to the ``resource_metadata`` URL that also
        appears in the HTTP 401 challenge.
        """
        tool = message["params"]["name"]
        text = _sign_in_message([tool])
        challenge = (
            f'Bearer resource_metadata="{protected_resource_metadata_url(request)}", '
            f'scope="{" ".join(OAUTH_SCOPES)}", error="insufficient_scope", '
            f'error_description="{tool} requires signing in with an '
            f'{_site_short_name()} account"'
        )
        logger.info("mcp_sign_in_requested tool=%s format=tool_result", tool)
        return JsonResponse(
            {
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "result": {
                    "content": [{"type": "text", "text": text}],
                    "isError": True,
                    "_meta": {"mcp/www_authenticate": [challenge]},
                },
            }
        )

    def initial(self, request, *args, **kwargs):
        """Reject cross-origin browser requests before MCP processing."""
        self._validate_origin(request)
        return super().initial(request, *args, **kwargs)

    def _validate_origin(self, request):
        """Validate the Origin header required by MCP Streamable HTTP."""
        origin = request.headers.get("Origin")
        if not origin:
            return

        normalized_origin = _origin_from_url(origin)
        allowed_origins = {
            _origin_from_url(getattr(settings, "SITE_URL", "")),
        }
        try:
            allowed_origins.add(_origin_from_url(request.build_absolute_uri("/")))
        except Exception:
            pass

        allowed_origins.update(
            _origin_from_url(origin)
            for origin in getattr(settings, "CSRF_TRUSTED_ORIGINS", [])
        )
        allowed_origins.discard("")

        if any(
            _origin_matches(pattern, normalized_origin) for pattern in allowed_origins
        ):
            return

        raise PermissionDenied("Invalid Origin for MCP endpoint.")


@require_GET
def mcp_registry_auth_view(request):
    """Serve the MCP Registry domain-verification record.

    The official MCP Registry (registry.modelcontextprotocol.io) verifies
    ownership of a reverse-DNS namespace by fetching
    ``/.well-known/mcp-registry-auth`` and checking the public key in it
    against the signature from ``mcp-publisher login http``. The record
    comes from the ``MCP_REGISTRY_AUTH`` setting.

    Returns:
        The record as ``text/plain``, or 404 when the setting is empty.
    """
    return _plain_text_setting_response("MCP_REGISTRY_AUTH", trailing_newline=True)


@require_GET
def openai_apps_challenge_view(request):
    """Serve the OpenAI plugin domain-verification token.

    Connecting the MCP server in the OpenAI plugin portal
    (platform.openai.com/plugins) shows a token that OpenAI fetches from
    ``/.well-known/openai-apps-challenge`` to verify the domain. OpenAI
    requires exactly the token, so no trailing newline is added. The token
    comes from the ``MCP_OPENAI_APPS_CHALLENGE`` setting.

    Returns:
        The token as ``text/plain``, or 404 when the setting is empty.
    """
    return _plain_text_setting_response("MCP_OPENAI_APPS_CHALLENGE")


def _plain_text_setting_response(
    setting_name: str, trailing_newline: bool = False
) -> HttpResponse:
    """A setting's value as ``text/plain``; 404 while the setting is empty."""
    value = (getattr(settings, setting_name, "") or "").strip()
    if not value:
        raise Http404(f"{setting_name} is not configured")
    if trailing_newline:
        value += "\n"
    return HttpResponse(value, content_type="text/plain; charset=utf-8")
