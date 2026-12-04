"""``MCP_SEARCH_REQUIRE_AUTH`` and ``MCP_TRUSTED_ANON_CIDRS``.

With the switch on, anonymous callers have to sign in for the
Elasticsearch-backed tools, except callers from a trusted connector range.
"""

import json
import os
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from rest_framework.test import APIClient

from oldp.apps.mcp.annotations import (
    SEARCH_TOOLS,
    SIGN_IN_REQUIRED_TOOLS,
    TOOL_TITLES,
)
from oldp.apps.mcp.throttles import MCPAnonThrottle, is_trusted_anon_ip
from oldp.settings import BaseConfiguration

User = get_user_model()

LOCMEM_CACHE = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "mcp-search-auth-tests",
    }
}
ANTHROPIC_IP = "160.79.104.10"
OTHER_CONNECTOR_IP = "203.0.113.7"  # TEST-NET-3, stands in for another service
PUBLIC_IP = "8.8.8.8"

# Arguments that let each search tool answer without a search index: the
# calls that are let through only need to get past the sign-in check.
TOOL_ARGUMENTS = {
    "search_legal": {"query": "test"},
    "search_cases": {"query": "test"},
    "search_laws": {"query": "test"},
    "get_similar_cases": {"case_id": 999999},
    "get_citing_cases": {"case_id": 999999},
    "get_cases_for_law": {"law_id": 999999},
}


class SearchToolsListTests(TestCase):
    def test_search_tools_are_registered_tools(self):
        self.assertLessEqual(SEARCH_TOOLS, set(TOOL_TITLES))
        self.assertEqual(set(TOOL_ARGUMENTS), SEARCH_TOOLS)

    def test_search_tools_are_not_unconditionally_sign_in_only(self):
        self.assertFalse(SEARCH_TOOLS & SIGN_IN_REQUIRED_TOOLS)


@override_settings(CACHES=LOCMEM_CACHE, MCP_TRUSTED_ANON_CIDRS=["160.79.104.0/21"])
class MCPSearchAuthEndpointTests(TestCase):
    """End-to-end through /mcp."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def tearDown(self):
        cache.clear()

    @staticmethod
    def _payload(name, request_id=1, meta=None):
        params = {"name": name, "arguments": TOOL_ARGUMENTS.get(name, {})}
        if meta:
            params["_meta"] = meta
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": params,
        }

    def _post(self, payload, ip=PUBLIC_IP, **extra):
        return self.client.post(
            "/mcp",
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_ACCEPT="application/json, text/event-stream",
            REMOTE_ADDR=ip,
            **extra,
        )

    def test_search_is_open_to_anonymous_by_default(self):
        response = self._post(self._payload("get_citing_cases"))
        self.assertEqual(response.status_code, 200)

    @override_settings(MCP_SEARCH_REQUIRE_AUTH=True)
    def test_anonymous_gets_401_challenge_for_every_search_tool(self):
        for name in sorted(SEARCH_TOOLS):
            with self.subTest(tool=name):
                response = self._post(self._payload(name))
                self.assertEqual(response.status_code, 401)
                self.assertIn("resource_metadata=", response["WWW-Authenticate"])
                body = response.content.decode()
                self.assertIn(name, body)
                self.assertIn("Sign in", body)

    @override_settings(MCP_SEARCH_REQUIRE_AUTH=True)
    def test_anonymous_batch_with_a_search_call_gets_401(self):
        response = self._post(
            [self._payload("whoami", 1), self._payload("search_cases", 2)]
        )
        self.assertEqual(response.status_code, 401)

    @override_settings(MCP_SEARCH_REQUIRE_AUTH=True)
    def test_anonymous_chatgpt_call_gets_tool_result_challenge(self):
        payload = self._payload("search_cases", 7, meta={"openai/subject": "anon-1"})
        response = self._post(payload)
        self.assertEqual(response.status_code, 200)
        result = response.json()["result"]
        self.assertTrue(result["isError"])
        self.assertIn("search_cases", result["content"][0]["text"])
        [challenge] = result["_meta"]["mcp/www_authenticate"]
        self.assertIn("resource_metadata=", challenge)

    @override_settings(MCP_SEARCH_REQUIRE_AUTH=True)
    def test_other_tools_stay_open_to_anonymous(self):
        for name in ("whoami", "get_platform_info", "validate_citation"):
            with self.subTest(tool=name):
                payload = self._payload(name)
                if name == "validate_citation":
                    payload["params"]["arguments"] = {"citation": "§ 1 XYZ"}
                self.assertEqual(self._post(payload).status_code, 200)

    @override_settings(MCP_SEARCH_REQUIRE_AUTH=True)
    def test_tools_list_stays_open_to_anonymous(self):
        response = self._post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(response.status_code, 200)

    @override_settings(MCP_SEARCH_REQUIRE_AUTH=True)
    def test_trusted_range_may_search_anonymously(self):
        response = self._post(self._payload("get_citing_cases"), ip=ANTHROPIC_IP)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("mcp/www_authenticate", response.content.decode())

    @override_settings(MCP_SEARCH_REQUIRE_AUTH=True)
    def test_trusted_range_chatgpt_style_call_is_not_challenged(self):
        payload = self._payload("get_citing_cases", meta={"openai/subject": "a"})
        response = self._post(payload, ip=ANTHROPIC_IP)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("mcp/www_authenticate", response.content.decode())

    @override_settings(
        MCP_SEARCH_REQUIRE_AUTH=True,
        MCP_TRUSTED_ANON_CIDRS=["160.79.104.0/21", "203.0.113.0/24"],
    )
    def test_added_range_is_trusted_too(self):
        for ip in (ANTHROPIC_IP, OTHER_CONNECTOR_IP):
            with self.subTest(ip=ip):
                response = self._post(self._payload("get_citing_cases"), ip=ip)
                self.assertEqual(response.status_code, 200)
        self.assertEqual(self._post(self._payload("get_citing_cases")).status_code, 401)

    @override_settings(MCP_SEARCH_REQUIRE_AUTH=True)
    def test_trusted_range_behind_a_proxy_needs_num_proxies(self):
        """A proxy appends the client to X-Forwarded-For ("client, client")."""
        proxied = {
            "ip": "172.18.0.5",
            "HTTP_X_FORWARDED_FOR": f"{ANTHROPIC_IP}, {ANTHROPIC_IP}",
        }
        payload = self._payload("get_citing_cases")
        self.assertEqual(self._post(payload, **proxied).status_code, 401)
        with override_settings(REST_FRAMEWORK={"NUM_PROXIES": 1}):
            self.assertEqual(self._post(payload, **proxied).status_code, 200)

    @override_settings(MCP_SEARCH_REQUIRE_AUTH=True, REST_FRAMEWORK={"NUM_PROXIES": 1})
    def test_forged_forwarded_header_does_not_grant_the_exemption(self):
        """The client-sent part of the header is ignored with NUM_PROXIES."""
        response = self._post(
            self._payload("get_citing_cases"),
            ip="172.18.0.5",
            HTTP_X_FORWARDED_FOR=f"{ANTHROPIC_IP}, {PUBLIC_IP}",
        )
        self.assertEqual(response.status_code, 401)

    @override_settings(MCP_SEARCH_REQUIRE_AUTH=True, MCP_TRUSTED_ANON_CIDRS=[])
    def test_no_trusted_range_means_everyone_signs_in(self):
        response = self._post(self._payload("get_citing_cases"), ip=ANTHROPIC_IP)
        self.assertEqual(response.status_code, 401)

    @override_settings(MCP_SEARCH_REQUIRE_AUTH=True)
    def test_signed_in_user_may_search_from_anywhere(self):
        user = User.objects.create_user("mcpsearcher", "m@example.org", "pw")
        self.client.force_authenticate(user=user)
        response = self._post(self._payload("get_citing_cases"))
        self.assertEqual(response.status_code, 200)

    @override_settings(MCP_SEARCH_REQUIRE_AUTH=True)
    def test_rest_search_is_not_affected_by_the_mcp_switch(self):
        """The two switches are independent."""
        response = self.client.get("/api/cases/search/?text=test")
        self.assertNotEqual(response.status_code, 401)

    @override_settings(API_SEARCH_REQUIRE_AUTH=True)
    def test_mcp_search_is_not_affected_by_the_rest_switch(self):
        response = self._post(self._payload("get_citing_cases"))
        self.assertEqual(response.status_code, 200)


class TrustedRangeTests(TestCase):
    def test_no_range_is_trusted_by_default(self):
        self.assertEqual(settings.MCP_TRUSTED_ANON_CIDRS, [])
        self.assertFalse(is_trusted_anon_ip(ANTHROPIC_IP))
        self.assertFalse(is_trusted_anon_ip(OTHER_CONNECTOR_IP))

    @override_settings(MCP_TRUSTED_ANON_CIDRS=["203.0.113.0/24", "2001:db8::/32"])
    def test_only_configured_ranges_are_trusted(self):
        self.assertTrue(is_trusted_anon_ip(OTHER_CONNECTOR_IP))
        self.assertTrue(is_trusted_anon_ip("2001:db8::1"))
        self.assertFalse(is_trusted_anon_ip(ANTHROPIC_IP))

    @override_settings(MCP_TRUSTED_ANON_CIDRS=["not-a-range", "203.0.113.0/24"])
    def test_unparseable_entry_is_skipped(self):
        self.assertTrue(is_trusted_anon_ip(OTHER_CONNECTOR_IP))
        self.assertFalse(is_trusted_anon_ip(PUBLIC_IP))

    @override_settings(MCP_TRUSTED_ANON_CIDRS=["203.0.113.0/24"])
    def test_configured_range_uses_the_shared_bucket(self):
        throttle = MCPAnonThrottle()
        request = RequestFactory().post("/mcp", REMOTE_ADDR=OTHER_CONNECTOR_IP)
        request.user = None
        self.assertEqual(
            throttle.get_cache_key(request, None), throttle.shared_cache_key
        )
        request = RequestFactory().post("/mcp", REMOTE_ADDR=ANTHROPIC_IP)
        request.user = None
        self.assertIn(ANTHROPIC_IP, throttle.get_cache_key(request, None))


def _configured(env):
    """Set up a fresh configuration class under ``env``."""
    names = ("DJANGO_MCP_TRUSTED_ANON_CIDRS", "DJANGO_MCP_SEARCH_REQUIRE_AUTH")
    clean = {k: v for k, v in os.environ.items() if k not in names}
    with mock.patch.dict(os.environ, {**clean, **env}, clear=True):

        class Config(BaseConfiguration):
            _DYNAMIC_SETTINGS_APPLIED = False

        Config.setup()
    return Config


class MCPSearchSettingsTests(TestCase):
    def test_defaults(self):
        config = _configured({})
        self.assertEqual(config.MCP_TRUSTED_ANON_CIDRS, [])
        self.assertIs(config.MCP_SEARCH_REQUIRE_AUTH, False)

    def test_env_vars(self):
        config = _configured(
            {
                "DJANGO_MCP_TRUSTED_ANON_CIDRS": "160.79.104.0/21, 203.0.113.0/24",
                "DJANGO_MCP_SEARCH_REQUIRE_AUTH": "True",
            }
        )
        self.assertEqual(
            config.MCP_TRUSTED_ANON_CIDRS, ["160.79.104.0/21", "203.0.113.0/24"]
        )
        self.assertIs(config.MCP_SEARCH_REQUIRE_AUTH, True)

    def test_empty_value_trusts_no_range(self):
        config = _configured({"DJANGO_MCP_TRUSTED_ANON_CIDRS": ""})
        self.assertEqual(config.MCP_TRUSTED_ANON_CIDRS, [])

    def test_malformed_range_is_rejected_at_startup(self):
        with self.assertRaises(ValueError):
            _configured({"DJANGO_MCP_TRUSTED_ANON_CIDRS": "160.79.104.0/21,nope"})
