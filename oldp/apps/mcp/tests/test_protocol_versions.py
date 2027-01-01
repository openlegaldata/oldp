"""The MCP endpoint speaks both eras of the protocol.

Up to 2025-11-25 a client opens with ``initialize``. From 2026-07-28 every
request stands alone: it names the protocol version in a header and in
``params._meta``, and a client may ask ``server/discover`` first.
"""

import json

from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from oldp import __version__

MODERN = "2026-07-28"
LEGACY_VERSIONS = ["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"]


class ModernProtocolTests(TestCase):
    """Requests in protocol version 2026-07-28 (no handshake)."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def _request(self, method, params=None, headers=None):
        params = dict(params or {})
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": MODERN,
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
        }
        extra = {
            "HTTP_ACCEPT": "application/json, text/event-stream",
            "HTTP_MCP_PROTOCOL_VERSION": MODERN,
            "HTTP_MCP_METHOD": method,
        }
        extra.update(headers or {})
        return self.client.post(
            "/mcp",
            data=json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
            ),
            content_type="application/json",
            **extra,
        )

    def test_discover_describes_the_server(self):
        response = self._request("server/discover")
        self.assertEqual(response.status_code, 200, response.content)
        result = response.json()["result"]
        self.assertIn(MODERN, result["supportedVersions"])
        self.assertIn("get_platform_info", result["instructions"])
        self.assertIn("tools", result["capabilities"])
        # Nothing is pushed: no subscriptions, no list-changed notifications.
        self.assertFalse(result["capabilities"]["tools"]["listChanged"])
        self.assertFalse(result["capabilities"]["resources"]["subscribe"])

    def test_tools_list_without_handshake(self):
        response = self._request("tools/list")
        self.assertEqual(response.status_code, 200, response.content)
        names = {tool["name"] for tool in response.json()["result"]["tools"]}
        self.assertIn("search_cases", names)
        self.assertIn("whoami", names)

    def test_tool_call_without_handshake(self):
        response = self._request(
            "tools/call",
            {"name": "whoami", "arguments": {}},
            headers={"HTTP_MCP_NAME": "whoami"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        result = response.json()["result"]
        self.assertFalse(result["isError"])
        payload = json.loads(result["content"][0]["text"])
        self.assertFalse(payload["authenticated"])
        server_info = result["_meta"]["io.modelcontextprotocol/serverInfo"]
        self.assertEqual(server_info["version"], __version__)

    def test_tool_call_needs_the_name_header(self):
        """The spec wants the tool name in the ``Mcp-Name`` header as well."""
        with self.assertLogs("oldp.mcp.transport", level="WARNING"):
            response = self._request("tools/call", {"name": "whoami", "arguments": {}})
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.json())

    def test_unknown_method_is_a_jsonrpc_error(self):
        with self.assertLogs("oldp.mcp.transport", level="WARNING"):
            response = self._request("initialize")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], -32601)


class LegacyProtocolTests(TestCase):
    """Clients that open with ``initialize`` keep working."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def _initialize(self, version):
        return self.client.post(
            "/mcp",
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": version,
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                }
            ),
            content_type="application/json",
            HTTP_ACCEPT="application/json, text/event-stream",
        )

    def test_initialize_negotiates_every_handshake_version(self):
        for version in LEGACY_VERSIONS:
            with self.subTest(version=version):
                response = self._initialize(version)
                self.assertEqual(response.status_code, 200, response.content)
                result = response.json()["result"]
                self.assertEqual(result["protocolVersion"], version)
                self.assertEqual(result["serverInfo"]["version"], __version__)

    def test_initialize_with_the_modern_version_falls_back(self):
        """A handshake cannot select 2026-07-28; the server offers its newest one."""
        response = self._initialize(MODERN)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json()["result"]["protocolVersion"], LEGACY_VERSIONS[-1]
        )
