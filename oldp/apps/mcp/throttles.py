"""MCP-specific rate throttle classes.

Provides throttling for anonymous and authenticated MCP requests. Anonymous
requests from trusted connector services (``MCP_TRUSTED_ANON_CIDRS``, e.g.
the outbound ranges of Claude or ChatGPT) share a single bucket, because all
anonymous users of such a connector arrive from the same few addresses.
Authenticated requests share the per-user REST API budget (see
``MCPUserThrottle``).

Connection setup (``CONNECTION_SETUP_METHODS``: ``initialize``, ``ping``,
``tools/list``, ...) runs no tool and reads no legal data, and some clients
send a ``ping`` every few seconds. It does not use up the budget for tool
calls: in the shared bucket it is not counted at all, so new users can always
connect; per IP and per user it has a bucket of its own (``MCP_SETUP_RATE``),
so that a client stuck in a loop still meets a limit.

Throttle hits are logged at ``warning`` level under ``oldp.mcp.throttle``
so operators can alert on abuse.
"""

import functools
import ipaddress
import json
import logging

from django.conf import settings
from rest_framework.throttling import BaseThrottle, SimpleRateThrottle

from oldp.api.throttling import TokenUserRateThrottle
from oldp.utils.log_privacy import caller_for_log

logger = logging.getLogger("oldp.mcp.throttle")

# JSON-RPC methods that clients send to connect and to list what the server
# offers. They run no tool and read no legal data. Every notification
# (``notifications/...``) belongs to this group as well.
CONNECTION_SETUP_METHODS = frozenset(
    {
        "initialize",
        "server/discover",
        "ping",
        "tools/list",
        "resources/list",
        "resources/templates/list",
        "prompts/list",
    }
)


def is_connection_setup_request(request) -> bool:
    """Return True if ``request`` carries only MCP connection setup messages.

    A batch qualifies only if all its messages do, so that a tool call cannot
    be hidden behind an ``initialize``. Everything that is not recognised (a
    body that is not JSON, an unknown method, an empty batch) returns False.
    """
    if request.method != "POST":
        return False
    try:
        message = json.loads(request.body)
    except Exception:  # not JSON, or the body stream is already consumed
        return False
    messages = message if isinstance(message, list) else [message]
    return bool(messages) and all(_is_setup_message(item) for item in messages)


def _is_setup_message(message) -> bool:
    """Return True if a single JSON-RPC message belongs to connection setup."""
    method = message.get("method") if isinstance(message, dict) else None
    return isinstance(method, str) and (
        method in CONNECTION_SETUP_METHODS or method.startswith("notifications/")
    )


def setup_rate() -> str:
    """The rate of the connection-setup buckets (``MCP_SETUP_RATE``)."""
    return getattr(settings, "MCP_SETUP_RATE", "5000/hour")


def setup_cache_key(owner: str) -> str:
    """Cache key of a connection-setup bucket; ``owner`` is ``ip_...`` or ``user_...``."""
    return f"throttle_mcp_setup_{owner}"


def allow_from_bucket(throttle, key: str, rate: str) -> bool:
    """Check and count one request against the bucket ``key`` with ``rate``.

    The sliding-window check of ``SimpleRateThrottle.allow_request``, for a
    bucket other than the one ``get_cache_key`` returns. ``get_cache_key``
    keeps naming the caller's main bucket, which ``whoami`` reports.
    """
    throttle.rate = rate
    throttle.num_requests, throttle.duration = throttle.parse_rate(rate)
    throttle.key = key
    throttle.history = throttle.cache.get(key, [])
    throttle.now = throttle.timer()
    while throttle.history and throttle.history[-1] <= throttle.now - throttle.duration:
        throttle.history.pop()
    if len(throttle.history) >= throttle.num_requests:
        return throttle.throttle_failure()
    return throttle.throttle_success()


def trusted_anon_cidrs() -> tuple[str, ...]:
    """The configured ``MCP_TRUSTED_ANON_CIDRS`` as a hashable tuple.

    No range is built in: without the setting no address is trusted.
    """
    return tuple(getattr(settings, "MCP_TRUSTED_ANON_CIDRS", None) or ())


@functools.lru_cache(maxsize=32)
def _parse_cidrs(cidrs: tuple[str, ...]) -> tuple:
    """Parse CIDR strings into networks; entries that do not parse are skipped.

    The settings reject malformed entries at startup, so skipping only
    matters for values injected later (tests, ``override_settings``).
    """
    networks = []
    for cidr in cidrs:
        try:
            networks.append(ipaddress.ip_network(cidr.strip(), strict=False))
        except (ValueError, AttributeError):
            logger.warning("mcp_trusted_cidr_invalid cidr=%r", cidr)
    return tuple(networks)


@functools.lru_cache(maxsize=10_000)
def _ip_in_cidrs(ip_str: str, cidrs: tuple[str, ...]) -> bool:
    """Return True if ``ip_str`` lies in one of ``cidrs``.

    The result is memoised so we avoid re-parsing the same IP on every
    request. Bad input (``None``, unparseable strings) is memoised as
    ``False`` rather than raising.
    """
    if not ip_str:
        return False
    try:
        ip = ipaddress.ip_address(ip_str)
    except (ValueError, TypeError):
        return False
    return any(
        ip.version == network.version and ip in network
        for network in _parse_cidrs(cidrs)
    )


def is_trusted_anon_ip(ip_str: str) -> bool:
    """Return True if ``ip_str`` belongs to a trusted connector service.

    Trusted ranges come from the ``MCP_TRUSTED_ANON_CIDRS`` setting, which
    is empty by default.
    """
    return _ip_in_cidrs(ip_str, trusted_anon_cidrs())


def is_trusted_anon_request(request) -> bool:
    """Return True if ``request`` comes from a trusted connector service.

    Uses the same client address as the throttles (DRF's ``get_ident``), so
    the search exemption and the shared bucket always agree on who is trusted.
    """
    return is_trusted_anon_ip(BaseThrottle().get_ident(request))


class MCPAnonThrottle(SimpleRateThrottle):
    """Throttle for anonymous MCP requests.

    IPs of trusted connector services (``MCP_TRUSTED_ANON_CIDRS``) share a
    single bucket: all anonymous users of e.g. the Claude connector come from
    the same IP pool. Other anonymous clients get per-IP buckets.

    The two kinds of bucket have their own rate: ``MCP_TRUSTED_ANON_RATE``
    for the shared bucket and ``MCP_ANON_RATE`` for each per-IP bucket.

    Connection setup (:func:`is_connection_setup_request`) neither counts
    against the shared bucket nor is rejected when it is used up. Otherwise
    the traffic of all other users decides whether someone can connect at
    all. For other addresses it counts against a setup bucket per IP
    (``MCP_SETUP_RATE``) instead of the budget for tool calls.
    """

    scope = "mcp_anon"
    shared_cache_key = "throttle_mcp_trusted_anon"

    def get_cache_key(self, request, view):
        if request.user and request.user.is_authenticated:
            return None  # Authenticated users handled by MCPUserThrottle
        ident = self.get_ident(request)
        if is_trusted_anon_ip(ident):
            return self.shared_cache_key
        return self.cache_format % {"scope": self.scope, "ident": ident}

    def describe_bucket(self, key):
        """Return ``"shared"`` for the trusted-connector pool, else ``"ip"``."""
        if key and key.startswith(setup_cache_key("")):
            return "setup"
        return "shared" if key == self.shared_cache_key else "ip"

    def get_rate(self):
        """Return the per-IP rate (``MCP_ANON_RATE``)."""
        return getattr(settings, "MCP_ANON_RATE", "500/hour")

    def get_shared_rate(self):
        """Return the rate of the shared trusted-connector bucket."""
        return getattr(settings, "MCP_TRUSTED_ANON_RATE", "500/hour")

    def rate_for_key(self, key):
        """Return the rate that applies to the bucket ``key``."""
        return (
            self.get_shared_rate() if key == self.shared_cache_key else self.get_rate()
        )

    def allow_request(self, request, view):
        """Apply the rate of the caller's bucket, then check the budget.

        The rate depends on the request (shared or per-IP bucket), so it is
        resolved here instead of once in ``__init__``.
        """
        key = self.get_cache_key(request, view)
        if key is None:
            return True
        if is_connection_setup_request(request):
            if key == self.shared_cache_key:
                return True
            return allow_from_bucket(
                self, setup_cache_key(f"ip_{self.get_ident(request)}"), setup_rate()
            )
        self.rate = self.rate_for_key(key)
        self.num_requests, self.duration = self.parse_rate(self.rate)
        return super().allow_request(request, view)

    def throttle_failure(self):
        """Log rate-limit hits so operators can alert on sustained abuse."""
        logger.warning(
            "mcp_throttle_hit scope=%s rate=%s bucket=%s",
            self.scope,
            self.rate,
            caller_for_log(self.describe_bucket(getattr(self, "key", None))),
        )
        return super().throttle_failure()


class MCPUserThrottle(TokenUserRateThrottle):
    """Per-user throttle for authenticated MCP requests.

    Authenticated MCP calls share one budget with the REST API: the same
    per-user cache bucket and the same rate resolution (per-token override,
    enriched tier, default ``user`` rate) as ``TokenUserRateThrottle``. A
    request to either surface consumes the same quota, and the account
    dashboard shows the combined consumption.

    Requests are counted under the surface ``mcp``.

    Connection setup (:func:`is_connection_setup_request`) counts against a
    setup bucket per user (``MCP_SETUP_RATE``) instead, and is not counted
    for the usage report or a monthly quota. A client that pings every few
    seconds would otherwise use up the user's whole budget and lock them out
    of the REST API as well. An account whose rate is 0 stays blocked for
    everything, and so does a member of a suspended team.
    """

    def surface_of(self, request, view):
        """Return ``"mcp"``, or ``None`` for connection setup."""
        return None if is_connection_setup_request(request) else "mcp"

    def allow_request(self, request, view):
        """Send connection setup to the user's setup bucket, the rest on."""
        if (
            request.user
            and request.user.is_authenticated
            and is_connection_setup_request(request)
        ):
            self.refuse_suspended(request)
            rate, _tier = self.resolve_rate(request)
            if rate is None or self.parse_rate(rate)[0]:
                return allow_from_bucket(
                    self, setup_cache_key(f"user_{request.user.pk}"), setup_rate()
                )
        return super().allow_request(request, view)

    def throttle_failure(self):
        """Log rate-limit hits with the applied rate and throttle key."""
        logger.warning(
            "mcp_throttle_hit scope=%s rate=%s key=%s",
            self.scope,
            getattr(self, "rate", None) or self.get_rate(),
            caller_for_log(getattr(self, "key", None)),
        )
        return super().throttle_failure()


# Throttles guarding the MCP endpoint, in the order they run. Also used by the
# whoami tool to report the budget that applies to the caller.
MCP_THROTTLE_CLASSES = [MCPAnonThrottle, MCPUserThrottle]
