"""Counting requests, the monthly quota and the flush to the database."""

import datetime
import os
import unittest
from unittest import mock

from django.test import TestCase, override_settings

from oldp.apps.usage import metering, teams
from oldp.apps.usage.models import UsageDaily, UsageFlushBatch
from oldp.apps.usage.store import RedisStore, get_store
from oldp.apps.usage.tests.base import UsageTestMixin

REDIS_URL = os.environ.get("USAGE_TEST_REDIS_URL", "")

JAN_31 = datetime.date(2026, 1, 31)
FEB_1 = datetime.date(2026, 2, 1)


def on(day):
    """Run the counting as if today were ``day``."""
    return mock.patch("oldp.apps.usage.metering.today", return_value=day)


@override_settings(USAGE_METERING_ENABLED=True, USAGE_REDIS_URL="")
class CountingTests(UsageTestMixin, TestCase):
    def test_request_of_a_user_without_team_is_counted(self):
        user = self.make_user("solo@example.org")
        self.assertIsNone(metering.count_request(user, None, "api"))
        self.assertIsNone(metering.count_request(user, None, "mcp"))
        metering.flush()
        rows = {(row.surface, row.count) for row in UsageDaily.objects.all()}
        self.assertEqual(rows, {("api", 1), ("mcp", 1)})
        self.assertEqual(UsageDaily.objects.filter(team=None, user=user).count(), 2)

    def test_quota_is_pooled_over_the_members_of_a_team(self):
        team = self.make_team(monthly_quota=3)
        jane = self.make_user("jane@example.org", team)
        joe = self.make_user("joe@example.org", team)
        self.assertIsNone(metering.count_request(jane, team, "api"))
        self.assertIsNone(metering.count_request(joe, team, "mcp"))
        self.assertIsNone(metering.count_request(jane, team, "search"))
        refused = metering.count_request(joe, team, "api")
        self.assertIsNotNone(refused)
        self.assertEqual((refused.limit, refused.used, refused.remaining), (3, 3, 0))
        # The refused request is not counted.
        self.assertEqual(metering.month_used(team), 3)

    def test_teams_do_not_share_a_quota(self):
        first = self.make_team("First", plan="small", monthly_quota=1)
        second = teams.create_team("Second", first.plan)
        a = self.make_user("a@example.org", first)
        b = self.make_user("b@example.org", second)
        self.assertIsNone(metering.count_request(a, first, "api"))
        self.assertIsNotNone(metering.count_request(a, first, "api"))
        self.assertIsNone(metering.count_request(b, second, "api"))

    def test_plan_without_quota_counts_without_limit(self):
        team = self.make_team()
        user = self.make_user("jane@example.org", team)
        for _ in range(5):
            self.assertIsNone(metering.count_request(user, team, "api"))
        quota = metering.quota_of(team)
        self.assertEqual((quota.limit, quota.used, quota.remaining), (None, 5, None))
        self.assertFalse(quota.exhausted)

    def test_quota_starts_again_with_the_month(self):
        team = self.make_team(monthly_quota=1)
        user = self.make_user("jane@example.org", team)
        with on(JAN_31):
            self.assertIsNone(metering.count_request(user, team, "api"))
            refused = metering.count_request(user, team, "api")
            self.assertEqual(refused.resets_on, FEB_1)
        with on(FEB_1):
            self.assertIsNone(metering.count_request(user, team, "api"))
            self.assertEqual(
                metering.quota_of(team).resets_on, datetime.date(2026, 3, 1)
            )

    def test_raising_the_quota_lets_the_team_in_again(self):
        team = self.make_team(monthly_quota=1)
        user = self.make_user("jane@example.org", team)
        metering.count_request(user, team, "api")
        self.assertIsNotNone(metering.count_request(user, team, "api"))
        teams.update_plan(team.plan, monthly_quota=2)
        self.assertIsNone(metering.count_request(user, metering.team_of(user), "api"))

    def test_month_counter_is_rebuilt_when_the_store_was_emptied(self):
        team = self.make_team(monthly_quota=10)
        user = self.make_user("jane@example.org", team)
        with on(JAN_31):
            for _ in range(4):
                metering.count_request(user, team, "api")
            metering.flush()
            for _ in range(2):
                metering.count_request(user, team, "mcp")
            # Only the month counter is lost: flushed and pending still count.
            get_store()._values.clear()
            self.assertEqual(metering.month_used(team), 6)
            # The whole store is lost (Redis restarted): what was flushed counts.
            get_store().clear()
            self.assertEqual(metering.month_used(team), 4)

    def test_rebuilt_counter_ignores_other_months_and_teams(self):
        team = self.make_team(monthly_quota=10)
        other = teams.create_team("Other", team.plan)
        user = self.make_user("jane@example.org", team)
        stranger = self.make_user("joe@example.org", other)
        with on(JAN_31):
            metering.count_request(user, team, "api")
            metering.count_request(stranger, other, "api")
        with on(FEB_1):
            metering.count_request(user, team, "api")
            metering.count_request(user, team, "api")
            get_store()._values.clear()
            self.assertEqual(metering.month_used(team), 2)
            metering.flush()
            get_store().clear()
            self.assertEqual(metering.month_used(team), 2)

    def test_store_that_is_down_serves_the_request_uncounted(self):
        team = self.make_team(monthly_quota=1)
        user = self.make_user("jane@example.org", team)
        with mock.patch(
            "oldp.apps.usage.metering.get_store", side_effect=ConnectionError("down")
        ):
            with self.assertLogs("oldp.apps.usage.metering", "ERROR") as logs:
                self.assertIsNone(metering.count_request(user, team, "api"))
                self.assertIsNone(metering.count_request(user, None, "api"))
                self.assertIsNone(metering.quota_of(team))
        self.assertIn("usage_store_error", logs.output[0])
        self.assertEqual(metering.month_used(team), 0)


@override_settings(USAGE_METERING_ENABLED=True, USAGE_REDIS_URL="")
class FlushTests(UsageTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.team = self.make_team(monthly_quota=1000)
        self.jane = self.make_user("jane@example.org", self.team)
        self.joe = self.make_user("joe@example.org", self.team)

    def _count(self, user, surface, times=1, team="own"):
        team = self.team if team == "own" else team
        for _ in range(times):
            metering.count_request(user, team, surface)

    def test_flush_writes_one_row_per_user_day_and_surface(self):
        with on(JAN_31):
            self._count(self.jane, "api", 3)
            self._count(self.jane, "mcp", 2)
            self._count(self.joe, "api", 1)
        with on(FEB_1):
            self._count(self.jane, "api", 4)
        result = metering.flush()
        self.assertEqual(result, {"batches": 1, "requests": 10, "repeated": 0})
        rows = {
            (row.user.email, row.date, row.surface, row.count, row.team_id)
            for row in UsageDaily.objects.select_related("user")
        }
        self.assertEqual(
            rows,
            {
                ("jane@example.org", JAN_31, "api", 3, self.team.pk),
                ("jane@example.org", JAN_31, "mcp", 2, self.team.pk),
                ("joe@example.org", JAN_31, "api", 1, self.team.pk),
                ("jane@example.org", FEB_1, "api", 4, self.team.pk),
            },
        )

    def test_later_flush_adds_to_the_same_row(self):
        with on(JAN_31):
            self._count(self.jane, "api", 3)
            metering.flush()
            self._count(self.jane, "api", 2)
            metering.flush()
        row = UsageDaily.objects.get()
        self.assertEqual(row.count, 5)

    def test_flush_with_nothing_counted_writes_nothing(self):
        self.assertEqual(metering.flush(), {"batches": 0, "requests": 0, "repeated": 0})
        self.assertEqual(UsageDaily.objects.count(), 0)
        self.assertEqual(UsageFlushBatch.objects.count(), 0)

    def test_batch_that_was_written_but_not_dropped_is_not_added_again(self):
        self._count(self.jane, "api", 3)
        store = get_store()
        # The flush writes the batch and then dies before it can drop it.
        with mock.patch.object(store, "drop_batch", side_effect=RuntimeError("died")):
            with self.assertRaises(RuntimeError):
                metering.flush()
        self.assertEqual(UsageDaily.objects.get().count, 3)
        self._count(self.jane, "api", 2)
        result = metering.flush()
        self.assertEqual(result, {"batches": 1, "requests": 2, "repeated": 1})
        self.assertEqual(UsageDaily.objects.get().count, 5)
        self.assertEqual(metering.flush()["batches"], 0)
        self.assertEqual(UsageDaily.objects.get().count, 5)

    def test_batch_whose_write_failed_is_written_by_the_next_flush(self):
        self._count(self.jane, "api", 3)
        with mock.patch(
            "oldp.apps.usage.metering._add", side_effect=RuntimeError("database gone")
        ):
            with self.assertRaises(RuntimeError):
                metering.flush()
        # Nothing of the failed flush is in the database, its id included.
        self.assertEqual(UsageDaily.objects.count(), 0)
        self.assertEqual(UsageFlushBatch.objects.count(), 0)
        self.assertEqual(metering.flush()["requests"], 3)
        self.assertEqual(UsageDaily.objects.get().count, 3)

    def test_flush_does_not_change_what_the_quota_sees(self):
        self._count(self.jane, "api", 3)
        before = metering.month_used(self.team)
        metering.flush()
        self.assertEqual(metering.month_used(self.team), before)
        get_store().clear()
        self.assertEqual(metering.month_used(self.team), before)

    def test_count_of_a_removed_user_stays_with_the_team(self):
        self._count(self.joe, "api", 2)
        self.joe.delete()
        metering.flush()
        row = UsageDaily.objects.get()
        self.assertEqual((row.user, row.team, row.count), (None, self.team, 2))

    def test_removing_a_user_keeps_flushed_rows(self):
        self._count(self.joe, "api", 2)
        metering.flush()
        self.joe.delete()
        row = UsageDaily.objects.get()
        self.assertEqual((row.user, row.team, row.count), (None, self.team, 2))

    def test_count_stays_with_the_team_the_user_was_in(self):
        other = teams.create_team("Other", self.team.plan)
        self._count(self.jane, "api", 2)
        teams.assign(self.jane, other)
        self._count(self.jane, "api", 1, team=other)
        metering.flush()
        counts = dict(UsageDaily.objects.values_list("team__name", "count"))
        self.assertEqual(counts, {"Example Firm": 2, "Other": 1})

    def test_field_that_cannot_be_read_is_skipped(self):
        store = get_store()
        store.count("not-a-field")
        store.count("2026-01-31|x|y|api")
        store.count(f"2026-01-31||{self.jane.pk}|fax")
        self._count(self.jane, "api")
        with self.assertLogs("oldp.apps.usage.metering", "WARNING") as logs:
            result = metering.flush()
        self.assertEqual(result["requests"], 1)
        self.assertEqual(len(logs.output), 3)
        self.assertEqual(UsageDaily.objects.count(), 1)

    def test_old_batch_ids_are_forgotten(self):
        self._count(self.jane, "api")
        metering.flush()
        UsageFlushBatch.objects.update(
            created=metering.timezone.now() - datetime.timedelta(days=30)
        )
        metering.flush()
        self.assertEqual(UsageFlushBatch.objects.count(), 0)


@override_settings(USAGE_METERING_ENABLED=True, USAGE_REDIS_URL="")
class ReportTests(UsageTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.team = self.make_team(monthly_quota=1000)
        self.jane = self.make_user("jane@example.org", self.team)
        self.solo = self.make_user("solo@example.org")
        with on(JAN_31):
            for _ in range(3):
                metering.count_request(self.jane, self.team, "api")
            metering.count_request(self.solo, None, "mcp")
        with on(datetime.date(2026, 1, 2)):
            metering.count_request(self.jane, self.team, "api")
        with on(FEB_1):
            metering.count_request(self.jane, self.team, "api")
        metering.flush()

    def test_month_is_summed_per_team_user_and_surface(self):
        self.assertEqual(
            metering.usage_rows(JAN_31),
            [
                {
                    "team": "",
                    "plan": "",
                    "monthly_quota": None,
                    "user": "solo@example.org",
                    "surface": "mcp",
                    "requests": 1,
                },
                {
                    "team": "Example Firm",
                    "plan": "standard",
                    "monthly_quota": 1000,
                    "user": "jane@example.org",
                    "surface": "api",
                    "requests": 4,
                },
            ],
        )

    def test_by_day_and_for_one_team(self):
        lines = metering.usage_rows(JAN_31, team=self.team, by_day=True)
        self.assertEqual(
            [(line["date"], line["requests"]) for line in lines],
            [("2026-01-02", 1), ("2026-01-31", 3)],
        )

    def test_removed_user_is_named_as_such(self):
        self.jane.delete()
        lines = metering.usage_rows(JAN_31, team=self.team)
        self.assertEqual(
            [(line["user"], line["requests"]) for line in lines],
            [("(removed user)", 4)],
        )


@unittest.skipUnless(REDIS_URL, "USAGE_TEST_REDIS_URL is not set")
@override_settings(USAGE_METERING_ENABLED=True, USAGE_REDIS_URL=REDIS_URL)
class RedisCountingTests(UsageTestMixin, TestCase):
    """The counting from request to usage table, with the counters in Redis."""

    def setUp(self):
        super().setUp()
        self.assertIsInstance(get_store(), RedisStore)
        self.team = self.make_team(monthly_quota=5)
        self.jane = self.make_user("jane@example.org", self.team)
        self.joe = self.make_user("joe@example.org", self.team)

    def test_pooled_quota_flush_and_rebuild(self):
        for user, surface in (
            (self.jane, "api"),
            (self.joe, "mcp"),
            (self.jane, "api"),
        ):
            self.assertIsNone(metering.count_request(user, self.team, surface))
        self.assertEqual(metering.month_used(self.team), 3)
        self.assertEqual(metering.flush(), {"batches": 1, "requests": 3, "repeated": 0})
        self.assertEqual(metering.flush()["batches"], 0)
        self.assertIsNone(metering.count_request(self.joe, self.team, "api"))
        self.assertIsNone(metering.count_request(self.joe, self.team, "api"))
        refused = metering.count_request(self.jane, self.team, "api")
        self.assertEqual((refused.used, refused.remaining), (5, 0))
        # Redis lost everything: the flushed requests still count.
        get_store().clear()
        self.assertEqual(metering.month_used(self.team), 3)
        counts = {
            (row.user.email, row.surface): row.count
            for row in UsageDaily.objects.select_related("user")
        }
        self.assertEqual(
            counts, {("jane@example.org", "api"): 2, ("joe@example.org", "mcp"): 1}
        )

    def test_batch_is_added_once_when_the_flush_dies_before_dropping_it(self):
        metering.count_request(self.jane, self.team, "api")
        with mock.patch.object(RedisStore, "drop_batch", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                metering.flush()
        self.assertEqual(metering.flush()["repeated"], 1)
        self.assertEqual(UsageDaily.objects.get().count, 1)
        self.assertEqual(get_store().take_batches(), [])


class HelperTests(TestCase):
    def test_next_month(self):
        self.assertEqual(metering.next_month(JAN_31), FEB_1)
        self.assertEqual(
            metering.next_month(datetime.date(2026, 12, 15)), datetime.date(2027, 1, 1)
        )

    def test_parse_month(self):
        self.assertEqual(metering.parse_month("2026-02"), FEB_1)
        for text in ("2026", "2026-13", "February"):
            with self.assertRaises(ValueError):
                metering.parse_month(text)

    def test_seconds_until_reset_is_positive(self):
        quota = metering.Quota(
            limit=1, used=1, resets_on=metering.next_month(metering.today())
        )
        self.assertTrue(0 < quota.seconds_until_reset() <= 32 * 86400)
