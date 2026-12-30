"""Rate limits, counting and quotas as a client of the API and of MCP sees them."""

import json
from datetime import timedelta
from unittest import mock

from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from oauth2_provider.models import AccessToken, get_application_model
from rest_framework.test import APIClient

from oldp.api.throttling import TokenUserRateThrottle
from oldp.apps.accounts.models import APIToken
from oldp.apps.mcp.throttles import MCPUserThrottle
from oldp.apps.usage import metering, teams
from oldp.apps.usage.models import UsageDaily
from oldp.apps.usage.tests.base import LOCMEM_CACHE, UsageTestMixin, rest_framework

STORAGES = {
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}
}
COUNTED_URL = "/api/courts/"


def mcp_message(method, params=None, message_id=1):
    message = {"jsonrpc": "2.0", "method": method}
    if message_id is not None:
        message["id"] = message_id
    if params is not None:
        message["params"] = params
    return message


TOOL_CALL = mcp_message("tools/call", {"name": "list_courts", "arguments": {}})
INITIALIZE = mcp_message(
    "initialize",
    {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
)


@override_settings(
    CACHES=LOCMEM_CACHE,
    STORAGES=STORAGES,
    REST_FRAMEWORK=rest_framework(),
    USAGE_METERING_ENABLED=True,
    USAGE_REDIS_URL="",
    SITE_URL="https://example.org",
)
class ApiTestCase(UsageTestMixin, TestCase):
    """Clients with an API token (REST) and an OAuth access token (MCP)."""

    def setUp(self):
        super().setUp()
        self.client = APIClient()

    def token_of(self, user, **fields):
        token = APIToken.objects.create(user=user, name="test", **fields)
        return {"HTTP_AUTHORIZATION": f"Token {token.key}"}

    def oauth_of(self, user):
        app = get_application_model().objects.create(
            name=f"client of {user.pk}",
            user=user,
            client_type="public",
            authorization_grant_type="authorization-code",
            redirect_uris="https://example.com/callback",
        )
        token = AccessToken.objects.create(
            user=user,
            application=app,
            token=f"oauth-{user.pk}-{AccessToken.objects.count()}",
            expires=timezone.now() + timedelta(hours=1),
            scope="read",
        )
        return {"HTTP_AUTHORIZATION": f"Bearer {token.token}"}

    def mcp(self, message, **auth):
        return self.client.post(
            "/mcp",
            data=json.dumps(message),
            content_type="application/json",
            HTTP_ACCEPT="application/json, text/event-stream",
            **auth,
        )

    def whoami(self, **auth):
        response = self.client.get("/api/whoami/", **auth)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()


class RateResolutionTests(ApiTestCase):
    """Token override, then the team's plan, then enriched, then the default."""

    def _resolve(self, user, auth=None):
        request = RequestFactory().get("/")
        request.user = user
        request.auth = auth
        return TokenUserRateThrottle().resolve_rate(request)

    def test_user_without_team_is_unchanged(self):
        user = self.make_user("solo@example.org")
        self.assertEqual(self._resolve(user), ("1000/hour", "registered"))
        user.profile.enriched_at = timezone.now()
        user.profile.save()
        self.assertEqual(self._resolve(user), ("2000/hour", "enriched"))

    def test_plan_comes_before_enriched_and_default(self):
        team = self.make_team(rate_limit_per_hour=7)
        user = self.make_user("jane@example.org", team)
        self.assertEqual(self._resolve(user), ("7/hour", "plan"))
        user.profile.enriched_at = timezone.now()
        user.profile.save()
        user.refresh_from_db()
        self.assertEqual(self._resolve(user), ("7/hour", "plan"))

    def test_token_override_comes_before_the_plan(self):
        team = self.make_team(rate_limit_per_hour=7)
        user = self.make_user("jane@example.org", team)
        token = APIToken.objects.create(user=user, name="own limit", rate_limit=3)
        self.assertEqual(self._resolve(user, token), ("3/hour", "custom"))

    def test_plan_without_rate_falls_through(self):
        team = self.make_team(monthly_quota=10)
        user = self.make_user("jane@example.org", team)
        self.assertEqual(self._resolve(user), ("1000/hour", "registered"))
        user.profile.enriched_at = timezone.now()
        user.profile.save()
        user.refresh_from_db()
        self.assertEqual(self._resolve(user), ("2000/hour", "enriched"))

    def test_mcp_resolves_the_same_rate(self):
        team = self.make_team(rate_limit_per_hour=7)
        user = self.make_user("jane@example.org", team)
        request = RequestFactory().post("/mcp")
        request.user, request.auth = user, None
        self.assertEqual(MCPUserThrottle().resolve_rate(request), ("7/hour", "plan"))


class TeamRateLimitTests(ApiTestCase):
    def test_hourly_rate_is_shared_by_the_members_and_by_rest_and_mcp(self):
        team = self.make_team(rate_limit_per_hour=3)
        jane = self.token_of(self.make_user("jane@example.org", team))
        joe = self.oauth_of(self.make_user("joe@example.org", team))
        self.assertEqual(self.client.get(COUNTED_URL, **jane).status_code, 200)
        self.assertEqual(self.mcp(TOOL_CALL, **joe).status_code, 200)
        self.assertEqual(self.client.get(COUNTED_URL, **jane).status_code, 200)
        refused = self.client.get(COUNTED_URL, **jane)
        self.assertEqual(refused.status_code, 429)
        self.assertEqual(refused.json()["code"], "throttled")
        self.assertTrue(0 < int(refused["Retry-After"]) <= 3600)
        self.assertEqual(self.mcp(TOOL_CALL, **joe).status_code, 429)
        # Requests refused by the rate limit are not counted.
        self.assertEqual(metering.month_used(team), 3)

    def test_other_users_are_not_affected(self):
        team = self.make_team(rate_limit_per_hour=1)
        member = self.token_of(self.make_user("jane@example.org", team))
        solo = self.token_of(self.make_user("solo@example.org"))
        self.client.get(COUNTED_URL, **member)
        self.assertEqual(self.client.get(COUNTED_URL, **member).status_code, 429)
        self.assertEqual(self.client.get(COUNTED_URL, **solo).status_code, 200)

    def test_new_window_lets_the_team_in_again(self):
        team = self.make_team(rate_limit_per_hour=1)
        auth = self.token_of(self.make_user("jane@example.org", team))
        start = 1_800_000_000.0 - (1_800_000_000.0 % 3600)
        with mock.patch.object(TokenUserRateThrottle, "timer", return_value=start + 10):
            self.assertEqual(self.client.get(COUNTED_URL, **auth).status_code, 200)
            refused = self.client.get(COUNTED_URL, **auth)
            self.assertEqual(refused.status_code, 429)
            self.assertEqual(int(refused["Retry-After"]), 3590)
        with mock.patch.object(
            TokenUserRateThrottle, "timer", return_value=start + 3601
        ):
            self.assertEqual(self.client.get(COUNTED_URL, **auth).status_code, 200)

    def test_rate_counter_is_one_number_not_a_list(self):
        team = self.make_team(rate_limit_per_hour=100000)
        auth = self.token_of(self.make_user("jane@example.org", team))
        self.client.get(COUNTED_URL, **auth)
        self.client.get(COUNTED_URL, **auth)
        from django.core.cache import cache

        key = TokenUserRateThrottle.team_window_key(team.pk, 3600)
        self.assertEqual(cache.get(key), 2)

    def test_whoami_shows_the_team_window(self):
        team = self.make_team(rate_limit_per_hour=5)
        auth = self.token_of(self.make_user("jane@example.org", team))
        self.client.get(COUNTED_URL, **auth)
        status = self.whoami(**auth)["rate_limit"]
        self.assertEqual(
            (status["tier"], status["bucket"], status["limit"]), ("plan", "team", 5)
        )
        # The whoami request itself counts against the rate limit.
        self.assertEqual((status["used"], status["remaining"]), (2, 3))
        self.assertEqual(status["window_seconds"], 3600)
        self.assertIsNone(status["retry_after_seconds"])
        self.assertIsNone(self.whoami(**auth)["upgrade"])


class QuotaTests(ApiTestCase):
    def test_rest_requests_use_up_the_quota(self):
        team = self.make_team(monthly_quota=2)
        auth = self.token_of(self.make_user("jane@example.org", team))
        self.assertEqual(self.client.get(COUNTED_URL, **auth).status_code, 200)
        self.assertEqual(self.client.get(COUNTED_URL, **auth).status_code, 200)
        refused = self.client.get(COUNTED_URL, **auth)
        self.assertEqual(refused.status_code, 429)
        body = refused.json()
        self.assertEqual(body["code"], "quota_exceeded")
        self.assertIn("monthly quota of 2 requests of Example Firm", body["message"])
        self.assertEqual(
            body["quota"],
            {
                "team": "Example Firm",
                "plan": "standard",
                "limit": 2,
                "used": 2,
                "resets_on": metering.next_month(metering.today()).isoformat(),
            },
        )
        self.assertIn("larger plan", body["upgrade"]["message"])
        self.assertEqual(int(refused["Retry-After"]), body["retry_after"])
        self.assertTrue(0 < body["retry_after"] <= 32 * 86400)

    def test_mcp_requests_over_oauth_use_up_the_same_quota(self):
        team = self.make_team(monthly_quota=2)
        user = self.make_user("jane@example.org", team)
        first, second = self.oauth_of(user), self.oauth_of(user)
        self.assertEqual(self.mcp(TOOL_CALL, **first).status_code, 200)
        # The access token was replaced meanwhile: same user, same budget.
        self.assertEqual(self.mcp(TOOL_CALL, **second).status_code, 200)
        refused = self.mcp(TOOL_CALL, **second)
        self.assertEqual(refused.status_code, 429)
        self.assertEqual(refused.json()["code"], "quota_exceeded")
        self.assertEqual(
            self.client.get(COUNTED_URL, **self.token_of(user)).status_code, 429
        )

    def test_quota_is_pooled_over_two_users(self):
        team = self.make_team(monthly_quota=2)
        jane = self.token_of(self.make_user("jane@example.org", team))
        joe = self.oauth_of(self.make_user("joe@example.org", team))
        self.assertEqual(self.client.get(COUNTED_URL, **jane).status_code, 200)
        self.assertEqual(self.mcp(TOOL_CALL, **joe).status_code, 200)
        self.assertEqual(self.client.get(COUNTED_URL, **jane).status_code, 429)
        self.assertEqual(self.mcp(TOOL_CALL, **joe).status_code, 429)

    def test_mcp_connection_setup_is_not_counted(self):
        team = self.make_team(monthly_quota=1)
        auth = self.oauth_of(self.make_user("jane@example.org", team))
        for message in (
            INITIALIZE,
            mcp_message("tools/list"),
            mcp_message("ping"),
            mcp_message("notifications/initialized", message_id=None),
        ):
            response = self.mcp(message, **auth)
            self.assertLess(response.status_code, 300, response.content)
        self.assertEqual(metering.month_used(team), 0)
        self.assertEqual(self.mcp(TOOL_CALL, **auth).status_code, 200)
        self.assertEqual(metering.month_used(team), 1)
        # With the quota used up a client can still connect and list tools.
        self.assertEqual(self.mcp(INITIALIZE, **auth).status_code, 200)
        self.assertEqual(self.mcp(mcp_message("tools/list"), **auth).status_code, 200)
        self.assertEqual(self.mcp(TOOL_CALL, **auth).status_code, 429)

    def test_mcp_connection_setup_leaves_the_hourly_rate_alone(self):
        """Setup has a bucket of its own; the plan's rate is for tool calls."""
        team = self.make_team(rate_limit_per_hour=1)
        auth = self.oauth_of(self.make_user("jane@example.org", team))
        for _ in range(3):
            self.assertEqual(self.mcp(INITIALIZE, **auth).status_code, 200)
            self.assertEqual(self.mcp(mcp_message("ping"), **auth).status_code, 200)
        self.assertEqual(self.mcp(TOOL_CALL, **auth).status_code, 200)
        self.assertEqual(self.mcp(TOOL_CALL, **auth).status_code, 429)
        # Still able to connect while the tool calls wait for the next hour.
        self.assertEqual(self.mcp(INITIALIZE, **auth).status_code, 200)

    def test_tool_call_hidden_in_a_batch_with_setup_is_counted(self):
        team = self.make_team(monthly_quota=5)
        auth = self.oauth_of(self.make_user("jane@example.org", team))
        self.mcp([mcp_message("ping"), TOOL_CALL], **auth)
        self.assertEqual(metering.month_used(team), 1)

    def test_whoami_is_not_counted_and_shows_plan_quota_and_remaining(self):
        team = self.make_team(monthly_quota=5, rate_limit_per_hour=100)
        auth = self.token_of(self.make_user("jane@example.org", team))
        self.client.get(COUNTED_URL, **auth)
        self.client.get(COUNTED_URL, **auth)
        for _ in range(3):
            plan = self.whoami(**auth)["plan"]
        self.assertEqual(
            plan,
            {
                "team": "Example Firm",
                "plan": "standard",
                "active": True,
                "monthly_quota": {
                    "limit": 5,
                    "used": 2,
                    "remaining": 3,
                    "resets_on": metering.next_month(metering.today()).isoformat(),
                },
            },
        )

    def test_whoami_answers_when_the_quota_is_used_up(self):
        team = self.make_team(monthly_quota=1)
        auth = self.token_of(self.make_user("jane@example.org", team))
        self.client.get(COUNTED_URL, **auth)
        self.assertEqual(self.client.get(COUNTED_URL, **auth).status_code, 429)
        quota = self.whoami(**auth)["plan"]["monthly_quota"]
        self.assertEqual((quota["used"], quota["remaining"]), (1, 0))

    def test_mcp_whoami_tool_shows_the_plan(self):
        team = self.make_team(monthly_quota=5)
        auth = self.oauth_of(self.make_user("jane@example.org", team))
        response = self.mcp(
            mcp_message("tools/call", {"name": "whoami", "arguments": {}}), **auth
        )
        self.assertEqual(response.status_code, 200, response.content)
        data = json.loads(response.json()["result"]["content"][0]["text"])
        self.assertEqual(data["plan"]["team"], "Example Firm")
        self.assertEqual(data["plan"]["monthly_quota"]["limit"], 5)

    def test_user_without_team_has_no_plan_and_no_quota(self):
        auth = self.token_of(self.make_user("solo@example.org"))
        for _ in range(5):
            self.assertEqual(self.client.get(COUNTED_URL, **auth).status_code, 200)
        data = self.whoami(**auth)
        self.assertIsNone(data["plan"])
        self.assertEqual(data["rate_limit"]["tier"], "registered")
        self.assertIsNone(self.whoami()["plan"])

    def test_anonymous_requests_are_not_counted(self):
        self.assertEqual(self.client.get(COUNTED_URL).status_code, 200)
        self.assertEqual(metering.flush()["requests"], 0)

    def test_quota_holds_when_the_counter_store_is_down(self):
        team = self.make_team(monthly_quota=1)
        auth = self.token_of(self.make_user("jane@example.org", team))
        with mock.patch(
            "oldp.apps.usage.metering.get_store", side_effect=ConnectionError("down")
        ):
            with self.assertLogs("oldp.apps.usage.metering", "ERROR"):
                for _ in range(3):
                    self.assertEqual(
                        self.client.get(COUNTED_URL, **auth).status_code, 200
                    )
                quota = self.whoami(**auth)["plan"]["monthly_quota"]
        self.assertEqual(
            (quota["limit"], quota["used"], quota["remaining"]), (1, None, None)
        )


class SurfaceTests(ApiTestCase):
    def test_requests_are_counted_by_surface(self):
        team = self.make_team()
        user = self.make_user("jane@example.org", team)
        auth = self.token_of(user)
        self.client.get(COUNTED_URL, **auth)
        self.client.get(COUNTED_URL, **auth)
        self.client.get("/api/laws/search/?text=miete", **auth)
        self.mcp(TOOL_CALL, **self.oauth_of(user))
        self.whoami(**auth)
        metering.flush()
        counts = dict(UsageDaily.objects.values_list("surface", "count"))
        self.assertEqual(counts, {"api": 2, "search": 1, "mcp": 1})
        self.assertEqual(
            set(UsageDaily.objects.values_list("user", "team")), {(user.pk, team.pk)}
        )

    def test_session_requests_are_counted_too(self):
        user = self.make_user("solo@example.org")
        self.client.force_login(user)
        self.client.get(COUNTED_URL)
        metering.flush()
        self.assertEqual(UsageDaily.objects.get().count, 1)


class SuspendedTeamTests(ApiTestCase):
    def test_requests_of_a_suspended_team_are_refused(self):
        team = self.make_team(monthly_quota=5)
        user = self.make_user("jane@example.org", team)
        rest, oauth = self.token_of(user), self.oauth_of(user)
        teams.set_active(team, False)
        refused = self.client.get(COUNTED_URL, **rest)
        self.assertEqual(refused.status_code, 403)
        self.assertIn("Example Firm is suspended", refused.json()["message"])
        self.assertEqual(self.mcp(TOOL_CALL, **oauth).status_code, 403)
        self.assertEqual(self.mcp(INITIALIZE, **oauth).status_code, 403)
        self.assertEqual(metering.month_used(team), 0)
        teams.set_active(team, True)
        self.assertEqual(self.client.get(COUNTED_URL, **rest).status_code, 200)

    def test_other_teams_and_users_are_served(self):
        team = self.make_team()
        teams.set_active(team, False)
        self.make_user("jane@example.org", team)
        solo = self.token_of(self.make_user("solo@example.org"))
        self.assertEqual(self.client.get(COUNTED_URL, **solo).status_code, 200)


@override_settings(USAGE_METERING_ENABLED=False)
class MeteringOffTests(ApiTestCase):
    def test_nothing_is_counted_and_no_quota_is_enforced(self):
        team = self.make_team(monthly_quota=1, rate_limit_per_hour=3)
        auth = self.token_of(self.make_user("jane@example.org", team))
        self.assertEqual(self.client.get(COUNTED_URL, **auth).status_code, 200)
        self.assertEqual(self.client.get(COUNTED_URL, **auth).status_code, 200)
        quota = self.whoami(**auth)["plan"]["monthly_quota"]
        self.assertEqual((quota["limit"], quota["used"]), (1, None))
        # The hourly rate of the plan applies all the same.
        self.assertEqual(self.client.get(COUNTED_URL, **auth).status_code, 429)
        self.assertEqual(metering.flush()["requests"], 0)


class TokenLimitTests(ApiTestCase):
    def test_plan_sets_the_number_of_tokens_per_member(self):
        team = self.make_team(max_tokens_per_user=2)
        user = self.make_user("jane@example.org", team)
        self.assertEqual(user.profile.get_max_api_tokens(), 2)
        user.profile.max_api_tokens = 9
        self.assertEqual(user.profile.get_max_api_tokens(), 9)

    def test_plan_without_token_limit_uses_the_default(self):
        team = self.make_team()
        user = self.make_user("jane@example.org", team)
        with override_settings(API_TOKENS_PER_USER_DEFAULT=4):
            self.assertEqual(user.profile.get_max_api_tokens(), 4)
            self.assertEqual(
                self.make_user("s@example.org").profile.get_max_api_tokens(), 4
            )
