"""The team and its budget on the account pages."""

from django.test import TestCase, override_settings
from django.urls import reverse

from oldp.apps.usage import metering, teams
from oldp.apps.usage.tests.base import UsageTestMixin
from oldp.utils.replica_testing import replica_overrides

STORAGES = {
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}
}


class BudgetCardMixin(UsageTestMixin):
    page = "account_api_tokens"

    def get(self, user):
        self.client.force_login(user)
        response = self.client.get(reverse(self.page))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_member_sees_team_plan_and_month(self):
        team = self.make_team(monthly_quota=500, rate_limit_per_hour=50)
        user = self.make_user("jane@example.org", team)
        for _ in range(3):
            metering.count_request(user, team, "api")
        html = self.get(user)
        self.assertIn('id="team-budget"', html)
        self.assertIn("Example Firm", html)
        self.assertIn("standard", html)
        self.assertIn("50 requests per hour", html)
        self.assertIn("3 of 500 requests used this month.", html)

    def test_plan_without_quota_shows_the_count_only(self):
        team = self.make_team()
        user = self.make_user("jane@example.org", team)
        metering.count_request(user, team, "api")
        html = self.get(user)
        self.assertIn("1 requests this month.", html)
        self.assertNotIn("requests per hour", html)

    def test_suspended_team_is_told_so(self):
        team = self.make_team()
        user = self.make_user("jane@example.org", team)
        teams.set_active(team, False)
        self.assertIn("The access of your team is suspended.", self.get(user))

    def test_user_without_team_sees_no_card(self):
        self.assertNotIn(
            'id="team-budget"', self.get(self.make_user("solo@example.org"))
        )


@override_settings(
    **{**replica_overrides(), "LANGUAGE_CODE": "en", "STORAGES": STORAGES}
)
class ReplicaTokenPageTests(BudgetCardMixin, TestCase):
    """A replica's start page for a signed-in user."""


@override_settings(
    USAGE_METERING_ENABLED=True,
    USAGE_REDIS_URL="",
    STORAGES=STORAGES,
    LANGUAGE_CODE="en",
)
class DashboardTests(BudgetCardMixin, TestCase):
    """The dashboard of the full site."""

    page = "account_profile"

    @override_settings(USAGE_METERING_ENABLED=False)
    def test_without_counting_the_card_shows_no_numbers(self):
        team = self.make_team(monthly_quota=500)
        html = self.get(self.make_user("jane@example.org", team))
        self.assertIn('id="team-budget"', html)
        self.assertNotIn("this month", html)
