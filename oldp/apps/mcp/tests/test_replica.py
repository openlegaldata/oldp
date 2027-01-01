"""MCP on a replica: signed-in clients only, and no feedback tool.

``MCP_REQUIRE_AUTH`` closes ``/mcp`` to every request without credentials,
connection setup included. ``MCP_DISABLED_TOOLS`` takes a tool off the
server. See docs/replica.md.
"""

import json
from datetime import timedelta
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from mcp.server.mcpserver.tools import ToolManager
from oauth2_provider.models import AccessToken, get_application_model
from rest_framework.test import APIClient

from oldp.apps.accounts.models import APIToken
from oldp.apps.mcp.annotations import remove_disabled_tools
from oldp.apps.mcp.mcp import _without_disabled_tools
from oldp.utils.replica_testing import replica_overrides

User = get_user_model()
Application = get_application_model()

INITIALIZE = {
    "protocolVersion": "2024-11-05",
    "capabilities": {},
    "clientInfo": {"name": "replica-test", "version": "1.0"},
}


class MCPTestMixin:
    """Send JSON-RPC messages to ``/mcp``."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def _mcp(self, method, params=None, **extra):
        payload = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            payload["params"] = params
        return self.client.post(
            "/mcp",
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_ACCEPT="application/json, text/event-stream",
            **extra,
        )

    def _oauth_token(self, user, token="replica-oauth-token"):
        app = Application.objects.create(
            name="MCP client",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://client.example/callback",
        )
        return AccessToken.objects.create(
            user=user,
            application=app,
            token=token,
            expires=timezone.now() + timedelta(hours=1),
            scope="read",
        )


@override_settings(**replica_overrides())
class ReplicaMCPAccessTests(MCPTestMixin, TestCase):
    fixtures = [
        "locations/countries.json",
        "locations/states.json",
        "locations/cities.json",
        "courts/courts.json",
    ]

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            "reader", "reader@example.com", "pass-word-1"
        )

    def test_anonymous_gets_401_for_every_message(self):
        messages = (
            ("initialize", INITIALIZE),
            ("tools/list", {}),
            ("tools/call", {"name": "get_platform_info", "arguments": {}}),
            ("tools/call", {"name": "whoami", "arguments": {}}),
            ("ping", None),
        )
        for method, params in messages:
            with self.subTest(method=method, params=params):
                response = self._mcp(method, params)

                self.assertEqual(response.status_code, 401)
                self.assertIn(
                    'resource_metadata="http://testserver/.well-known/'
                    'oauth-protected-resource/mcp"',
                    response["WWW-Authenticate"],
                )
                self.assertNotIn("result", response.content.decode())

    def test_anonymous_chatgpt_call_gets_401_not_a_tool_result(self):
        # With anonymous access open, ChatGPT gets the sign-in challenge as a
        # 200 tool result. A closed server answers every client with 401.
        response = self._mcp(
            "tools/call",
            {
                "name": "search_cases",
                "arguments": {"query": "test"},
                "_meta": {"openai/subject": "anon-1"},
            },
        )

        self.assertEqual(response.status_code, 401)

    def test_401_message_does_not_offer_a_free_account(self):
        body = self._mcp("initialize", INITIALIZE).content.decode()

        self.assertIn("requires a signed-in connection", body)
        self.assertNotIn("free account", body)
        self.assertNotIn("signup", body)

    def test_api_token_signs_in(self):
        token = APIToken.objects.create(user=self.user, name="mcp")

        response = self._mcp(
            "initialize", INITIALIZE, HTTP_AUTHORIZATION=f"Token {token.key}"
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("result", response.json())

    def test_signed_in_user_can_call_a_tool(self):
        token = self._oauth_token(self.user)

        response = self._mcp(
            "tools/call",
            {"name": "list_courts", "arguments": {"limit": 2}},
            HTTP_AUTHORIZATION=f"Bearer {token.token}",
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["result"].get("isError"))

    def test_oauth_token_without_a_user_is_no_sign_in(self):
        # What a client_credentials grant would produce.
        token = self._oauth_token(None, token="token-of-nobody")

        response = self._mcp(
            "initialize", INITIALIZE, HTTP_AUTHORIZATION=f"Bearer {token.token}"
        )

        self.assertEqual(response.status_code, 401)

    def test_userless_oauth_token_cannot_read_the_api(self):
        token = self._oauth_token(None, token="token-of-nobody")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")

        self.assertEqual(self.client.get("/api/cases/").status_code, 401)

    def test_disabled_user_is_refused(self):
        token = self._oauth_token(self.user)
        self.user.is_active = False
        self.user.save()

        response = self._mcp(
            "initialize", INITIALIZE, HTTP_AUTHORIZATION=f"Bearer {token.token}"
        )

        self.assertEqual(response.status_code, 401)

    def test_get_is_not_allowed(self):
        self.assertEqual(self.client.get("/mcp").status_code, 405)


class InactiveUserOAuthTests(MCPTestMixin, TestCase):
    """Not only on a replica: an OAuth token is worth what its user is."""

    def test_inactive_user_token_is_rejected(self):
        user = User.objects.create_user("gone", "gone@example.com", "pass-word-1")
        token = self._oauth_token(user)

        active = self._mcp(
            "initialize", INITIALIZE, HTTP_AUTHORIZATION=f"Bearer {token.token}"
        )
        user.is_active = False
        user.save()
        inactive = self._mcp(
            "initialize", INITIALIZE, HTTP_AUTHORIZATION=f"Bearer {token.token}"
        )

        self.assertEqual(active.status_code, 200)
        self.assertEqual(inactive.status_code, 401)
        self.assertIn("inactive", inactive.content.decode())


class ClientRegistrationTests(TestCase):
    """``oauth/register/`` with and without ``MCP_REQUIRE_AUTH``."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def _register(self, **metadata):
        body = {
            "client_name": "Test client",
            "redirect_uris": ["https://client.example/callback"],
            **metadata,
        }
        return self.client.post("/oauth/register/", body, format="json")

    @override_settings(**replica_overrides())
    def test_replica_registers_authorization_code_clients(self):
        response = self._register()

        self.assertEqual(response.status_code, 201)
        app = Application.objects.get(client_id=response.json()["client_id"])
        self.assertEqual(
            app.authorization_grant_type, Application.GRANT_AUTHORIZATION_CODE
        )

    @override_settings(**replica_overrides())
    def test_replica_refuses_client_credentials_clients(self):
        response = self._register(
            grant_types=["client_credentials"],
            token_endpoint_auth_method="client_secret_post",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_client_metadata")
        self.assertFalse(Application.objects.exists())

    def test_open_server_still_registers_client_credentials_clients(self):
        response = self._register(
            grant_types=["client_credentials"],
            token_endpoint_auth_method="client_secret_post",
        )

        self.assertEqual(response.status_code, 201)


def _tool_a():
    """First tool."""


def _tool_b():
    """Second tool."""


class RemoveDisabledToolsTests(SimpleTestCase):
    def _server(self):
        manager = ToolManager()
        manager.add_tool(_tool_a, name="tool_a")
        manager.add_tool(_tool_b, name="tool_b")
        return SimpleNamespace(_tool_manager=manager)

    def _names(self, server):
        return sorted(tool.name for tool in server._tool_manager.list_tools())

    def test_nothing_is_removed_by_default(self):
        server = self._server()

        self.assertEqual(remove_disabled_tools(server), [])
        self.assertEqual(self._names(server), ["tool_a", "tool_b"])

    @override_settings(MCP_DISABLED_TOOLS=["tool_b"])
    def test_named_tool_is_removed(self):
        server = self._server()

        self.assertEqual(remove_disabled_tools(server), ["tool_b"])
        self.assertEqual(self._names(server), ["tool_a"])

    @override_settings(MCP_DISABLED_TOOLS=["tool_x", "tool_a"])
    def test_unknown_name_is_logged_and_skipped(self):
        server = self._server()

        with self.assertLogs("oldp.apps.mcp.annotations", "WARNING") as logs:
            removed = remove_disabled_tools(server)

        self.assertEqual(removed, ["tool_a"])
        self.assertIn("tool_x", logs.output[0])

    def test_replica_disables_the_feedback_tool(self):
        self.assertEqual(replica_overrides()["MCP_DISABLED_TOOLS"], ["submit_feedback"])


class PlatformInfoToolListTests(SimpleTestCase):
    TOOLS = {
        "search": ["search_cases (full-text)", "filter_cases (structured)"],
        "feedback": ["submit_feedback (feature requests; signed-in users only)"],
    }

    def test_all_tools_are_listed_by_default(self):
        self.assertEqual(_without_disabled_tools(self.TOOLS), self.TOOLS)

    @override_settings(MCP_DISABLED_TOOLS=["submit_feedback"])
    def test_disabled_tool_and_its_empty_group_are_left_out(self):
        self.assertEqual(
            _without_disabled_tools(self.TOOLS), {"search": self.TOOLS["search"]}
        )

    @override_settings(MCP_DISABLED_TOOLS=["filter_cases"])
    def test_group_keeps_its_other_tools(self):
        self.assertEqual(
            _without_disabled_tools(self.TOOLS)["search"], ["search_cases (full-text)"]
        )
