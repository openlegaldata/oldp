"""Unit tests for MCP throttle classes."""

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings

from oldp.api.throttling import TokenUserRateThrottle
from oldp.apps.accounts.models import APIToken
from oldp.apps.mcp.throttles import (
    MCPAnonThrottle,
    MCPUserThrottle,
    is_trusted_anon_ip,
)

User = get_user_model()


@override_settings(MCP_TRUSTED_ANON_CIDRS=["160.79.104.0/21"])
class TrustedIPDetectionTests(TestCase):
    """Tests for detecting addresses in the trusted connector ranges."""

    def test_no_range_is_trusted_by_default(self):
        with self.settings(MCP_TRUSTED_ANON_CIDRS=[]):
            self.assertFalse(is_trusted_anon_ip("160.79.104.1"))

    def test_anthropic_ip_in_range(self):
        self.assertTrue(is_trusted_anon_ip("160.79.104.1"))

    def test_anthropic_ip_at_boundary(self):
        self.assertTrue(is_trusted_anon_ip("160.79.104.0"))
        self.assertTrue(is_trusted_anon_ip("160.79.111.255"))

    def test_non_anthropic_ip(self):
        self.assertFalse(is_trusted_anon_ip("8.8.8.8"))
        self.assertFalse(is_trusted_anon_ip("192.168.1.1"))

    def test_invalid_ip(self):
        self.assertFalse(is_trusted_anon_ip("not-an-ip"))
        self.assertFalse(is_trusted_anon_ip(""))
        self.assertFalse(is_trusted_anon_ip(None))


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "throttle-tests",
        }
    },
    MCP_TRUSTED_ANON_CIDRS=["160.79.104.0/21"],
)
class MCPAnonThrottleTests(TestCase):
    """Tests for anonymous MCP request throttling."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.factory = RequestFactory()
        self.throttle = MCPAnonThrottle()

    def test_returns_none_for_authenticated_user(self):
        request = self.factory.get("/mcp")
        request.user = User(pk=1, username="test")
        request.META["REMOTE_ADDR"] = "1.2.3.4"
        key = self.throttle.get_cache_key(request, None)
        self.assertIsNone(key)

    def test_shared_bucket_for_anthropic_ip(self):
        request = self.factory.get("/mcp")
        request.user = None
        request.META["REMOTE_ADDR"] = "160.79.104.10"
        key = self.throttle.get_cache_key(request, None)
        self.assertEqual(key, "throttle_mcp_trusted_anon")

    def test_per_ip_bucket_for_regular_ip(self):
        request = self.factory.get("/mcp")
        request.user = None
        request.META["REMOTE_ADDR"] = "8.8.8.8"
        key = self.throttle.get_cache_key(request, None)
        self.assertIn("8.8.8.8", key)

    def test_get_rate_default(self):
        self.assertEqual(self.throttle.get_rate(), "500/hour")

    @override_settings(MCP_ANON_RATE="100/hour", MCP_TRUSTED_ANON_RATE="900/hour")
    def test_rates_from_settings(self):
        self.assertEqual(self.throttle.get_rate(), "100/hour")
        self.assertEqual(self.throttle.get_shared_rate(), "900/hour")
        self.assertEqual(
            self.throttle.rate_for_key(MCPAnonThrottle.shared_cache_key), "900/hour"
        )
        self.assertEqual(
            self.throttle.rate_for_key("throttle_mcp_anon_8.8.8.8"), "100/hour"
        )

    def _allowed(self, ip, calls):
        """Return the results of ``calls`` anonymous requests from ``ip``."""
        results = []
        for _ in range(calls):
            request = self.factory.get("/mcp", REMOTE_ADDR=ip)
            request.user = None
            results.append(MCPAnonThrottle().allow_request(request, None))
        return results

    @override_settings(MCP_ANON_RATE="2/hour", MCP_TRUSTED_ANON_RATE="4/hour")
    def test_per_ip_and_shared_bucket_use_their_own_rate(self):
        self.assertEqual(self._allowed("8.8.8.8", 3), [True, True, False])
        # Another address has its own per-IP budget.
        self.assertEqual(self._allowed("8.8.4.4", 1), [True])
        # Trusted addresses share one bucket with the shared rate.
        self.assertEqual(self._allowed("160.79.104.10", 3), [True] * 3)
        self.assertEqual(self._allowed("160.79.104.11", 2), [True, False])

    @override_settings(MCP_ANON_RATE="4/hour", MCP_TRUSTED_ANON_RATE="2/hour")
    def test_shared_rate_can_be_lower_than_per_ip_rate(self):
        self.assertEqual(self._allowed("160.79.104.10", 3), [True, True, False])
        self.assertEqual(self._allowed("8.8.8.8", 4), [True] * 4)


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "throttle-tests-user",
        }
    }
)
class MCPUserThrottleTests(TestCase):
    """Tests for authenticated MCP user throttling."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.factory = RequestFactory()
        self.throttle = MCPUserThrottle()

    def test_returns_none_for_anonymous(self):
        request = self.factory.get("/mcp")
        request.user = None
        key = self.throttle.get_cache_key(request, None)
        self.assertIsNone(key)

    def test_per_user_bucket(self):
        request = self.factory.get("/mcp")
        request.user = User(pk=42, username="testuser")
        key = self.throttle.get_cache_key(request, None)
        self.assertIn("42", key)

    def test_get_rate_uses_rest_api_user_rate(self):
        from rest_framework.settings import api_settings

        self.assertEqual(
            self.throttle.get_rate(), api_settings.DEFAULT_THROTTLE_RATES["user"]
        )

    @override_settings(REST_FRAMEWORK={"DEFAULT_THROTTLE_RATES": {"user": "7/hour"}})
    def test_get_rate_follows_rest_api_setting(self):
        self.assertEqual(self.throttle.get_rate(), "7/hour")

    def test_shares_bucket_with_rest_api_throttle(self):
        request = self.factory.get("/mcp")
        request.user = User(pk=42, username="testuser")
        self.assertEqual(
            self.throttle.get_cache_key(request, None),
            TokenUserRateThrottle().get_cache_key(request, None),
        )

    @override_settings(REST_FRAMEWORK={"DEFAULT_THROTTLE_RATES": {"user": "2/hour"}})
    def test_rest_api_requests_consume_mcp_budget(self):
        user = User.objects.create_user(username="mcp-shared-budget-user")
        request = self.factory.get("/mcp")
        request.user = user
        request.auth = None
        request.META["REMOTE_ADDR"] = "1.2.3.4"

        self.assertTrue(TokenUserRateThrottle().allow_request(request, None))
        self.assertTrue(TokenUserRateThrottle().allow_request(request, None))
        self.assertFalse(self.throttle.allow_request(request, None))

    def test_custom_api_token_rate_limit_overrides_default(self):
        user = User.objects.create_user(username="mcp-rate-user")
        token = APIToken.objects.create(user=user, name="Limited token", rate_limit=2)
        request = self.factory.get("/mcp")
        request.user = user
        request.auth = token
        request.META["REMOTE_ADDR"] = "1.2.3.4"

        self.assertTrue(self.throttle.allow_request(request, None))
        self.assertTrue(self.throttle.allow_request(request, None))
        self.assertFalse(self.throttle.allow_request(request, None))
        self.assertEqual(self.throttle.rate, "2/hour")

    def test_custom_api_token_rate_limit_zero_blocks_all(self):
        user = User.objects.create_user(username="mcp-zero-rate-user")
        token = APIToken.objects.create(user=user, name="Blocked token", rate_limit=0)
        request = self.factory.get("/mcp")
        request.user = user
        request.auth = token
        request.META["REMOTE_ADDR"] = "1.2.3.4"

        self.assertFalse(self.throttle.allow_request(request, None))
        self.assertEqual(self.throttle.rate, "0/hour")

    @override_settings(REST_FRAMEWORK={"DEFAULT_THROTTLE_RATES": {"user": "3/hour"}})
    def test_api_token_without_custom_rate_uses_user_default(self):
        user = User.objects.create_user(username="mcp-default-rate-user")
        token = APIToken.objects.create(user=user, name="Default token")
        request = self.factory.get("/mcp")
        request.user = user
        request.auth = token
        request.META["REMOTE_ADDR"] = "1.2.3.4"

        self.assertTrue(self.throttle.allow_request(request, None))
        self.assertTrue(self.throttle.allow_request(request, None))
        self.assertTrue(self.throttle.allow_request(request, None))
        self.assertFalse(self.throttle.allow_request(request, None))
        self.assertEqual(self.throttle.rate, "3/hour")

    @override_settings(REST_FRAMEWORK={"DEFAULT_THROTTLE_RATES": {"user": "2/hour"}})
    def test_non_api_token_auth_uses_user_default(self):
        user = User.objects.create_user(username="mcp-oauth-rate-user")
        request = self.factory.get("/mcp")
        request.user = user
        request.auth = object()
        request.META["REMOTE_ADDR"] = "1.2.3.4"

        self.assertTrue(self.throttle.allow_request(request, None))
        self.assertTrue(self.throttle.allow_request(request, None))
        self.assertFalse(self.throttle.allow_request(request, None))
        self.assertEqual(self.throttle.rate, "2/hour")
