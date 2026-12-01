"""MCP-specific rate throttle classes.

Provides throttling for anonymous and authenticated MCP requests. Anonymous
requests from trusted connector services (``MCP_TRUSTED_ANON_CIDRS``, by
default Anthropic's infrastructure IPs) share a single bucket, because all
anonymous users of such a connector arrive from the same few addresses.
Authenticated requests share the per-user REST API budget (see
``MCPUserThrottle``).

Throttle hits are logged at ``warning`` level under ``oldp.mcp.throttle``
so operators can alert on abuse.
"""

import functools
import ipaddress
import logging

from django.conf import settings
from rest_framework.throttling import BaseThrottle, SimpleRateThrottle

from oldp.api.throttling import TokenUserRateThrottle

logger = logging.getLogger("oldp.mcp.throttle")

# Anthropic's published outbound CIDR for MCP tool calls
# https://docs.anthropic.com/en/api/ip-addresses
# Fallback when the MCP_TRUSTED_ANON_CIDRS setting is missing.
DEFAULT_TRUSTED_ANON_CIDRS = ("160.79.104.0/21",)


def trusted_anon_cidrs() -> tuple[str, ...]:
    """The configured ``MCP_TRUSTED_ANON_CIDRS`` as a hashable tuple."""
    return tuple(
        getattr(settings, "MCP_TRUSTED_ANON_CIDRS", DEFAULT_TRUSTED_ANON_CIDRS)
    )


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

    Trusted ranges come from the ``MCP_TRUSTED_ANON_CIDRS`` setting (by
    default Anthropic's outbound range).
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
    """

    scope = "mcp_anon"
    shared_cache_key = "throttle_mcp_anthropic_anon"

    def get_cache_key(self, request, view):
        if request.user and request.user.is_authenticated:
            return None  # Authenticated users handled by MCPUserThrottle
        ident = self.get_ident(request)
        if is_trusted_anon_ip(ident):
            return self.shared_cache_key
        return self.cache_format % {"scope": self.scope, "ident": ident}

    def describe_bucket(self, key):
        """Return ``"shared"`` for the trusted-connector pool, else ``"ip"``."""
        return "shared" if key == self.shared_cache_key else "ip"

    def get_rate(self):
        return getattr(settings, "MCP_ANTHROPIC_ANON_RATE", "500/hour")

    def throttle_failure(self):
        """Log rate-limit hits so operators can alert on sustained abuse."""
        logger.warning("mcp_throttle_hit scope=%s rate=%s", self.scope, self.get_rate())
        return super().throttle_failure()


class MCPUserThrottle(TokenUserRateThrottle):
    """Per-user throttle for authenticated MCP requests.

    Authenticated MCP calls share one budget with the REST API: the same
    per-user cache bucket and the same rate resolution (per-token override,
    enriched tier, default ``user`` rate) as ``TokenUserRateThrottle``. A
    request to either surface consumes the same quota, and the account
    dashboard shows the combined consumption.
    """

    def throttle_failure(self):
        """Log rate-limit hits with the applied rate and throttle key."""
        logger.warning(
            "mcp_throttle_hit scope=%s rate=%s key=%s",
            self.scope,
            getattr(self, "rate", None) or self.get_rate(),
            getattr(self, "key", None),
        )
        return super().throttle_failure()


# Throttles guarding the MCP endpoint, in the order they run. Also used by the
# whoami tool to report the budget that applies to the caller.
MCP_THROTTLE_CLASSES = [MCPAnonThrottle, MCPUserThrottle]
