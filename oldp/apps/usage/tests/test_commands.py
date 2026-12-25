"""The management commands for plans, teams and usage reports."""

import csv
import io
import os
import tempfile

from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from oldp.apps.usage import metering, teams
from oldp.apps.usage.checks import check_counter_store
from oldp.apps.usage.models import Team, UsageDaily, UsagePlan
from oldp.apps.usage.tests.base import UsageTestMixin, User
from oldp.utils.replica_testing import replica_overrides


def run(*args):
    out = io.StringIO()
    call_command(*args, stdout=out)
    return out.getvalue()


@override_settings(USAGE_METERING_ENABLED=True, USAGE_REDIS_URL="")
class PlanCommandTests(UsageTestMixin, TestCase):
    def test_add_sets_only_the_limits_given(self):
        out = run("usage_plan", "add", "standard", "--monthly-quota", "200000")
        plan = UsagePlan.objects.get(name="standard")
        self.assertEqual(plan.monthly_quota, 200000)
        self.assertIsNone(plan.rate_limit_per_hour)
        self.assertIsNone(plan.max_users)
        self.assertIsNone(plan.max_tokens_per_user)
        self.assertIn("200000 requests/month", out)
        self.assertIn("no limit requests/hour", out)

    def test_set_changes_one_limit_and_none_removes_one(self):
        run("usage_plan", "add", "standard", "--monthly-quota", "5", "--max-users", "3")
        run("usage_plan", "set", "standard", "--rate-limit-per-hour", "50")
        plan = UsagePlan.objects.get()
        self.assertEqual(
            (plan.monthly_quota, plan.max_users, plan.rate_limit_per_hour), (5, 3, 50)
        )
        run("usage_plan", "set", "standard", "--monthly-quota", "none")
        plan.refresh_from_db()
        self.assertEqual((plan.monthly_quota, plan.max_users), (None, 3))

    def test_refusals(self):
        run("usage_plan", "add", "standard")
        for args, message in (
            (("add", "standard"), "exists"),
            (("set", "missing", "--max-users", "1"), "No plan called 'missing'"),
            (("set", "standard"), "Nothing to change"),
            (("set", "standard", "--max-users", "many"), "neither a whole number"),
            (("set", "standard", "--max-users", "-1"), "neither a whole number"),
        ):
            with self.subTest(args=args), self.assertRaises(CommandError) as raised:
                run("usage_plan", *args)
            self.assertIn(message, str(raised.exception))

    def test_list(self):
        run("usage_plan", "add", "small", "--max-tokens-per-user", "2")
        teams.create_team("A", teams.find_plan("small"))
        out = run("usage_plan", "list")
        self.assertIn("small: ", out)
        self.assertIn("2 tokens per member, 1 team(s)", out)
        self.assertIn("1 plan(s).", out)


@override_settings(USAGE_METERING_ENABLED=True, USAGE_REDIS_URL="")
class TeamCommandTests(UsageTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        teams.create_plan("standard", monthly_quota=100, max_users=2)
        teams.create_plan("large")
        self.jane = self.make_user("jane@example.org")
        self.joe = self.make_user("joe@example.org")

    def test_add_assign_and_show(self):
        run("team", "add", "Example Firm", "--plan", "standard")
        out = run(
            "team", "assign", "Example Firm", "jane@example.org", "JOE@example.org"
        )
        self.assertIn("joe@example.org is in Example Firm.", out)
        team = Team.objects.get()
        self.assertEqual(team.member_count(), 2)
        metering.count_request(self.jane, team, "api")
        out = run("team", "show", "Example Firm")
        self.assertIn("Example Firm (active)", out)
        self.assertIn("Requests this month: 1 of 100", out)
        self.assertIn("  jane@example.org", out)
        self.assertIn("2 member(s).", out)

    def test_full_team_takes_no_more_members(self):
        team = teams.create_team("Example Firm", teams.find_plan("standard"))
        third = self.make_user("third@example.org")
        teams.assign(self.jane, team)
        teams.assign(self.joe, team)
        with self.assertRaises(CommandError) as raised:
            run("team", "assign", "Example Firm", "third@example.org")
        self.assertIn("is full", str(raised.exception))
        third.profile.refresh_from_db()
        self.assertIsNone(third.profile.team)
        # Assigning a member again is no error and takes no place.
        run("team", "assign", "Example Firm", "jane@example.org")

    def test_unknown_address_assigns_nobody(self):
        teams.create_team("Example Firm", teams.find_plan("standard"))
        with self.assertRaises(CommandError):
            run(
                "team", "assign", "Example Firm", "jane@example.org", "typo@example.org"
            )
        self.jane.profile.refresh_from_db()
        self.assertIsNone(self.jane.profile.team)

    def test_unassign(self):
        team = teams.create_team("Example Firm", teams.find_plan("standard"))
        teams.assign(self.jane, team)
        run("team", "unassign", "jane@example.org")
        self.jane.profile.refresh_from_db()
        self.assertIsNone(self.jane.profile.team)

    def test_user_moves_from_one_team_to_another(self):
        first = teams.create_team("First", teams.find_plan("standard"))
        teams.create_team("Second", teams.find_plan("large"))
        teams.assign(self.jane, first)
        run("team", "assign", "Second", "jane@example.org")
        self.assertEqual(first.member_count(), 0)

    def test_set_plan_refuses_a_plan_that_is_too_small(self):
        team = teams.create_team("Example Firm", teams.find_plan("large"))
        third = self.make_user("third@example.org")
        for user in (self.jane, self.joe, third):
            teams.assign(user, team)
        with self.assertRaises(CommandError) as raised:
            run("team", "set", "Example Firm", "--plan", "standard")
        self.assertIn("has 3 members", str(raised.exception))
        teams.unassign(third)
        run("team", "set", "Example Firm", "--plan", "standard")
        team.refresh_from_db()
        self.assertEqual(team.plan.name, "standard")

    def test_suspend_resume_and_list(self):
        run("team", "add", "Example Firm", "--plan", "standard")
        run("team", "suspend", "Example Firm")
        self.assertFalse(Team.objects.get().active)
        self.assertIn(
            "Example Firm  suspended, plan standard, 0 member(s)", run("team", "list")
        )
        run("team", "resume", "Example Firm")
        self.assertTrue(Team.objects.get().active)

    def test_refusals(self):
        run("team", "add", "Example Firm", "--plan", "standard")
        for args, message in (
            (("add", "Example Firm", "--plan", "standard"), "exists"),
            (("add", "Other", "--plan", "missing"), "No plan called 'missing'"),
            (("show", "Missing"), "No team called 'Missing'"),
            (("unassign", "nobody@example.org"), "No user with the email"),
        ):
            with self.subTest(args=args), self.assertRaises(CommandError) as raised:
                run("team", *args)
            self.assertIn(message, str(raised.exception))

    def test_removing_a_user_keeps_the_team(self):
        team = teams.create_team("Example Firm", teams.find_plan("standard"))
        teams.assign(self.jane, team)
        self.jane.delete()
        self.assertEqual(Team.objects.get().member_count(), 0)


@override_settings(USAGE_METERING_ENABLED=True, USAGE_REDIS_URL="")
class FlushAndExportCommandTests(UsageTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.team = self.make_team(monthly_quota=100)
        self.jane = self.make_user("jane@example.org", self.team)
        self.month = metering.month_of(metering.today())

    def test_flush_usage_reports_what_it_wrote(self):
        for _ in range(3):
            metering.count_request(self.jane, self.team, "api")
        self.assertIn("3 request(s) in 1 batch(es) written.", run("flush_usage"))
        self.assertIn("0 request(s) in 0 batch(es) written.", run("flush_usage"))
        self.assertEqual(UsageDaily.objects.get().count, 3)

    def test_export_flushes_first_and_writes_csv(self):
        for _ in range(3):
            metering.count_request(self.jane, self.team, "api")
        metering.count_request(self.jane, self.team, "mcp")
        rows = list(
            csv.DictReader(io.StringIO(run("export_usage", "--month", self.month)))
        )
        self.assertEqual(
            rows,
            [
                {
                    "team": "Example Firm",
                    "plan": "standard",
                    "monthly_quota": "100",
                    "user": "jane@example.org",
                    "surface": surface,
                    "requests": requests,
                }
                for surface, requests in (("api", "3"), ("mcp", "1"))
            ],
        )

    def test_export_by_day_to_a_file_for_one_team(self):
        solo = self.make_user("solo@example.org")
        metering.count_request(self.jane, self.team, "api")
        metering.count_request(solo, None, "api")
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "usage.csv")
            out = run(
                "export_usage",
                "--month", self.month,
                "--team", "Example Firm",
                "--by-day",
                "--output", path,
            )  # fmt: skip
            with open(path, encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
        self.assertIn("1 line(s) written", out)
        self.assertEqual(rows[0]["date"], metering.today().isoformat())
        self.assertEqual(rows[0]["user"], "jane@example.org")

    def test_export_without_flush_leaves_the_counters(self):
        metering.count_request(self.jane, self.team, "api")
        out = run("export_usage", "--month", self.month, "--no-flush")
        self.assertEqual(
            out.strip().splitlines(), ["team,plan,monthly_quota,user,surface,requests"]
        )
        self.assertEqual(UsageDaily.objects.count(), 0)

    def test_export_of_another_month_is_empty(self):
        metering.count_request(self.jane, self.team, "api")
        out = run("export_usage", "--month", "2001-01")
        self.assertEqual(len(out.strip().splitlines()), 1)

    def test_export_refuses_what_is_not_a_month_or_team(self):
        for args in (("--month", "last"), ("--month", self.month, "--team", "Missing")):
            with self.subTest(args=args), self.assertRaises(CommandError):
                run("export_usage", *args)

    def test_cells_cannot_be_formulas(self):
        teams.create_team("=cmd()", self.team.plan)
        risky = self.make_user("+risky@example.org", teams.find_team("=cmd()"))
        metering.count_request(risky, teams.find_team("=cmd()"), "api")
        rows = list(
            csv.DictReader(io.StringIO(run("export_usage", "--month", self.month)))
        )
        self.assertEqual(
            (rows[0]["team"], rows[0]["user"]), ("'=cmd()", "'+risky@example.org")
        )
        self.assertEqual(rows[0]["requests"], "1")


@override_settings(**replica_overrides())
class ReplicaUserTeamTests(UsageTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.team = self.make_team(max_users=1)

    def test_add_with_team(self):
        out = run("replica_user", "add", "jane@example.org", "--team", "Example Firm")
        self.assertIn("Created jane@example.org in Example Firm.", out)
        self.assertEqual(User.objects.get().profile.team, self.team)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("team Example Firm", run("replica_user", "list"))

    def test_unknown_or_full_team_creates_no_user(self):
        with self.assertRaises(CommandError):
            run("replica_user", "add", "jane@example.org", "--team", "Missing")
        self.assertEqual(User.objects.count(), 0)
        run("replica_user", "add", "jane@example.org", "--team", "Example Firm")
        with self.assertRaises(CommandError) as raised:
            run("replica_user", "add", "joe@example.org", "--team", "Example Firm")
        self.assertIn("is full", str(raised.exception))
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)


class CheckTests(TestCase):
    def test_no_store_url_passes(self):
        with override_settings(USAGE_REDIS_URL=""):
            self.assertEqual(check_counter_store(None), [])

    def test_store_url_without_the_client_package_is_an_error(self):
        from unittest import mock

        with override_settings(USAGE_REDIS_URL="redis://localhost:6379/0"):
            with mock.patch("importlib.util.find_spec", return_value=None):
                errors = check_counter_store(None)
        self.assertEqual([error.id for error in errors], ["oldp.usage.E001"])
