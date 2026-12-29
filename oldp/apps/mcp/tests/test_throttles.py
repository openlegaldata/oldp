"""Unit tests for MCP throttle classes."""

import json

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from rest_framework.test import APIClient

from oldp.api.throttling import TokenUserRateThrottle
from oldp.apps.accounts.models import APIToken
from oldp.apps.mcp.throttles import (
    MCPAnonThrottle,
    MCPUserThrottle,
    is_connection_setup_request,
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

    def _post(self, ip, message):
        """Return whether an anonymous POST of ``message`` from ``ip`` passes."""
        request = self.factory.post(
            "/mcp",
            data=json.dumps(message),
            content_type="application/json",
            REMOTE_ADDR=ip,
        )
        request.user = None
        return MCPAnonThrottle().allow_request(request, None)

    @override_settings(MCP_TRUSTED_ANON_RATE="2/hour")
    def test_setup_does_not_count_against_shared_bucket(self):
        for _ in range(5):
            self.assertTrue(self._post("160.79.104.10", {"method": "initialize"}))
        results = [
            self._post("160.79.104.10", {"method": "tools/call"}) for _ in range(3)
        ]
        self.assertEqual(results, [True, True, False])

    @override_settings(MCP_TRUSTED_ANON_RATE="1/hour")
    def test_setup_passes_when_shared_bucket_is_used_up(self):
        call = {"method": "tools/call"}
        self.assertTrue(self._post("160.79.104.10", call))
        self.assertFalse(self._post("160.79.104.10", call))
        self.assertTrue(self._post("160.79.104.11", {"method": "initialize"}))
        # A tool call in a batch with setup messages is still limited.
        self.assertFalse(self._post("160.79.104.11", [{"method": "initialize"}, call]))

    @override_settings(MCP_ANON_RATE="2/hour")
    def test_setup_does_not_use_up_the_per_ip_budget(self):
        """A client that pings all the time can still call tools."""
        for method in ("ping", "initialize", "tools/list", "ping", "ping"):
            self.assertTrue(self._post("8.8.8.8", {"method": method}))
        results = [self._post("8.8.8.8", {"method": "tools/call"}) for _ in range(3)]
        self.assertEqual(results, [True, True, False])
        # Setup still works when the budget for tool calls is used up.
        self.assertTrue(self._post("8.8.8.8", {"method": "ping"}))

    @override_settings(MCP_SETUP_RATE="3/hour")
    def test_setup_has_its_own_limit_per_ip(self):
        results = [self._post("8.8.8.8", {"method": "ping"}) for _ in range(4)]
        self.assertEqual(results, [True, True, True, False])
        self.assertTrue(self._post("8.8.4.4", {"method": "ping"}))
        # A used-up setup bucket does not block tool calls.
        self.assertTrue(self._post("8.8.8.8", {"method": "tools/call"}))

    @override_settings(MCP_ANON_RATE="1/hour")
    def test_tool_call_in_a_batch_with_setup_counts_as_a_tool_call(self):
        batch = [{"method": "ping"}, {"method": "tools/call"}]
        self.assertEqual(
            [self._post("8.8.8.8", batch) for _ in range(2)], [True, False]
        )

    @override_settings(MCP_SETUP_RATE="1/hour")
    def test_rejected_setup_reports_a_wait_time(self):
        throttle = MCPAnonThrottle()
        request = self.factory.post(
            "/mcp",
            data=json.dumps({"method": "ping"}),
            content_type="application/json",
            REMOTE_ADDR="8.8.8.8",
        )
        request.user = None
        self.assertTrue(throttle.allow_request(request, None))
        self.assertFalse(throttle.allow_request(request, None))
        self.assertGreater(throttle.wait(), 0)
        self.assertEqual(throttle.describe_bucket(throttle.key), "setup")


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "throttle-tests-endpoint",
        }
    },
    MCP_TRUSTED_ANON_CIDRS=["160.79.104.0/21"],
    MCP_TRUSTED_ANON_RATE="1/hour",
)
class ConnectionSetupEndpointTests(TestCase):
    """The exemption of connection setup, end-to-end through /mcp."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.client = APIClient()

    def _post(self, method, params):
        return self.client.post(
            "/mcp",
            data={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            format="json",
            HTTP_ACCEPT="application/json, text/event-stream",
            REMOTE_ADDR="160.79.104.10",
        )

    def test_connect_while_shared_bucket_is_used_up(self):
        call = ("tools/call", {"name": "whoami", "arguments": {}})
        self.assertEqual(self._post(*call).status_code, 200)
        self.assertEqual(self._post(*call).status_code, 429)

        response = self._post(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("serverInfo", json.loads(response.content)["result"])
        self.assertEqual(self._post("tools/list", {}).status_code, 200)
        self.assertEqual(self._post(*call).status_code, 429)


class ConnectionSetupRequestTests(TestCase):
    """Tests for recognising connection setup messages."""

    def _is_setup(self, body, method="post"):
        request = getattr(RequestFactory(), method)(
            "/mcp", data=body, content_type="application/json"
        )
        return is_connection_setup_request(request)

    def test_setup_methods(self):
        for method in (
            "initialize",
            "server/discover",
            "ping",
            "tools/list",
            "resources/list",
            "resources/templates/list",
            "prompts/list",
            "notifications/initialized",
        ):
            with self.subTest(method=method):
                self.assertTrue(self._is_setup(json.dumps({"method": method})))

    def test_other_methods(self):
        for method in ("tools/call", "resources/read", "prompts/get", "x", None, 1, []):
            with self.subTest(method=method):
                self.assertFalse(self._is_setup(json.dumps({"method": method})))

    def test_batches(self):
        setup = {"method": "initialize"}
        self.assertTrue(self._is_setup(json.dumps([setup, {"method": "ping"}])))
        self.assertFalse(self._is_setup(json.dumps([setup, {"method": "tools/call"}])))
        self.assertFalse(self._is_setup("[]"))

    def test_unrecognised_bodies(self):
        for body in ("", "not json", "null", "1", '"initialize"', "[null]", "{}"):
            with self.subTest(body=body):
                self.assertFalse(self._is_setup(body))

    def test_only_post(self):
        body = json.dumps({"method": "initialize"})
        self.assertFalse(self._is_setup(body, method="delete"))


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

    def _post_as(self, user, method, auth=None):
        request = self.factory.post(
            "/mcp",
            data=json.dumps({"method": method}),
            content_type="application/json",
        )
        request.user = user
        request.auth = auth
        return MCPUserThrottle().allow_request(request, None)

    @override_settings(REST_FRAMEWORK={"DEFAULT_THROTTLE_RATES": {"user": "2/hour"}})
    def test_setup_does_not_use_up_the_user_budget(self):
        user = User.objects.create_user(username="mcp-ping-user")
        for _ in range(5):
            self.assertTrue(self._post_as(user, "ping"))
        results = [self._post_as(user, "tools/call") for _ in range(3)]
        self.assertEqual(results, [True, True, False])
        self.assertTrue(self._post_as(user, "ping"))

    @override_settings(MCP_SETUP_RATE="2/hour")
    def test_setup_has_its_own_limit_per_user(self):
        user = User.objects.create_user(username="mcp-ping-loop-user")
        other = User.objects.create_user(username="mcp-other-user")
        results = [self._post_as(user, "ping") for _ in range(3)]
        self.assertEqual(results, [True, True, False])
        self.assertTrue(self._post_as(other, "ping"))
        self.assertTrue(self._post_as(user, "tools/call"))

    def test_account_with_rate_zero_is_blocked_for_setup_too(self):
        user = User.objects.create_user(username="mcp-zero-user")
        token = APIToken.objects.create(user=user, name="zero", rate_limit=0)
        self.assertFalse(self._post_as(user, "ping", auth=token))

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
