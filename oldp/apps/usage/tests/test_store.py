"""The counter store: in memory, and in Redis where one is available.

The Redis tests run when ``USAGE_TEST_REDIS_URL`` names a Redis the tests
may empty (keys ``usage:*``), for example ``redis://127.0.0.1:6379/15``.
"""

import os
import unittest

from django.test import SimpleTestCase

from oldp.apps.usage.store import MemoryStore, RedisStore

REDIS_URL = os.environ.get("USAGE_TEST_REDIS_URL", "")


class StoreBehaviour:
    """What the counting relies on, for every kind of store."""

    def make_store(self):
        raise NotImplementedError

    def setUp(self):
        self.store = self.make_store()
        self.store.clear()

    def tearDown(self):
        self.store.clear()

    def test_counter_that_does_not_exist_is_none(self):
        self.assertIsNone(self.store.get_int("usage:month:1:2026-01"))

    def test_seed_creates_a_counter_once(self):
        self.store.seed("usage:month:1:2026-01", 40, 60)
        self.store.seed("usage:month:1:2026-01", 99, 60)
        self.assertEqual(self.store.get_int("usage:month:1:2026-01"), 40)

    def test_count_adds_to_pending_and_to_the_month(self):
        self.store.seed("usage:month:1:2026-01", 40, 60)
        for _ in range(3):
            self.store.count("a", month_key="usage:month:1:2026-01", ttl=60)
        self.store.count("b")
        self.assertEqual(self.store.get_int("usage:month:1:2026-01"), 43)
        self.assertEqual(self.store.pending(), {"a": 3, "b": 1})

    def test_count_creates_a_month_counter_that_was_not_seeded(self):
        self.store.count("a", month_key="usage:month:2:2026-01", ttl=60)
        self.assertEqual(self.store.get_int("usage:month:2:2026-01"), 1)

    def test_nothing_counted_gives_no_batch(self):
        self.assertEqual(self.store.take_batches(), [])

    def test_a_batch_is_offered_until_it_is_dropped(self):
        self.store.count("a")
        self.store.count("a")
        first = self.store.take_batches()
        self.assertEqual([counts for _id, counts in first], [{"a": 2}])
        # The flush stopped here: the same batch, under the same id, again.
        self.assertEqual(self.store.take_batches(), first)
        self.store.drop_batch(first[0][0])
        self.assertEqual(self.store.take_batches(), [])

    def test_requests_during_a_flush_go_to_the_next_batch(self):
        self.store.count("a")
        first = self.store.take_batches()
        self.store.count("a")
        self.store.count("b")
        self.store.drop_batch(first[0][0])
        second = self.store.take_batches()
        self.assertEqual([counts for _id, counts in second], [{"a": 1, "b": 1}])
        self.assertNotEqual(first[0][0], second[0][0])

    def test_pending_includes_a_batch_that_is_not_dropped(self):
        self.store.count("a")
        self.store.take_batches()
        self.store.count("a")
        self.assertEqual(self.store.pending(), {"a": 2})

    def test_clear_removes_everything(self):
        self.store.seed("usage:month:1:2026-01", 1, 60)
        self.store.count("a")
        self.store.take_batches()
        self.store.clear()
        self.assertIsNone(self.store.get_int("usage:month:1:2026-01"))
        self.assertEqual(self.store.pending(), {})
        self.assertEqual(self.store.take_batches(), [])


class MemoryStoreTests(StoreBehaviour, SimpleTestCase):
    def make_store(self):
        return MemoryStore()


@unittest.skipUnless(REDIS_URL, "USAGE_TEST_REDIS_URL is not set")
class RedisStoreTests(StoreBehaviour, SimpleTestCase):
    def make_store(self):
        return RedisStore(REDIS_URL)

    def test_month_counter_expires(self):
        self.store.count("a", month_key="usage:month:3:2026-01", ttl=600)
        ttl = self.store._redis.ttl("usage:month:3:2026-01")
        self.assertTrue(0 < ttl <= 600, ttl)

    def test_pending_does_not_expire(self):
        self.store.count("a")
        self.assertEqual(self.store._redis.ttl("usage:pending"), -1)

    def test_two_clients_count_into_the_same_store(self):
        other = RedisStore(REDIS_URL)
        self.store.count("a", month_key="usage:month:4:2026-01", ttl=60)
        other.count("a", month_key="usage:month:4:2026-01", ttl=60)
        self.assertEqual(self.store.get_int("usage:month:4:2026-01"), 2)
        self.assertEqual(other.pending(), {"a": 2})
