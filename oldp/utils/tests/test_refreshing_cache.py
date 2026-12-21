from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from oldp.utils import refreshing_cache
from oldp.utils.refreshing_cache import get_or_refresh, refresh_now

KEY = "test:refreshing"


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "refreshing-cache-tests",
        }
    }
)
class RefreshingCacheTest(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.builds = 0

    def build(self):
        self.builds += 1
        return f"value {self.builds}"

    def _make_stale(self):
        entry = cache.get(KEY)
        cache.set(KEY, {**entry, "fresh_until": 0}, 600)

    def _inline_spawn(self):
        """Run the background refresh in the calling thread."""
        return patch.object(
            refreshing_cache, "_spawn", side_effect=refreshing_cache._refresh
        )

    def test_built_once_while_fresh(self):
        self.assertEqual(get_or_refresh(KEY, 60, self.build), "value 1")
        self.assertEqual(get_or_refresh(KEY, 60, self.build), "value 1")
        self.assertEqual(self.builds, 1)

    def test_stale_value_is_served_and_refreshed_in_the_background(self):
        get_or_refresh(KEY, 60, self.build)
        self._make_stale()
        with patch.object(refreshing_cache, "_spawn") as spawn:
            self.assertEqual(get_or_refresh(KEY, 60, self.build), "value 1")
            # A second caller does not start a second refresh.
            self.assertEqual(get_or_refresh(KEY, 60, self.build), "value 1")
        self.assertEqual(spawn.call_count, 1)
        self.assertEqual(self.builds, 1)

    def test_refresh_replaces_the_value_and_frees_the_lock(self):
        get_or_refresh(KEY, 60, self.build)
        self._make_stale()
        with self._inline_spawn():
            self.assertEqual(get_or_refresh(KEY, 60, self.build), "value 1")
            self.assertEqual(get_or_refresh(KEY, 60, self.build), "value 2")
        self.assertEqual(self.builds, 2)
        self.assertIsNone(cache.get(refreshing_cache._lock_key(KEY)))

    def test_failed_refresh_keeps_the_old_value(self):
        get_or_refresh(KEY, 60, self.build)

        def broken():
            raise RuntimeError("db down")

        self._make_stale()
        with self._inline_spawn(), self.assertLogs(refreshing_cache.logger):
            self.assertEqual(get_or_refresh(KEY, 60, broken), "value 1")
        self.assertEqual(cache.get(KEY)["value"], "value 1")
        self.assertIsNone(cache.get(refreshing_cache._lock_key(KEY)))

    def test_empty_cache_waits_for_the_build_of_another_request(self):
        cache.add(refreshing_cache._lock_key(KEY), 1, 60)

        def other_request_finishes(_seconds):
            refresh_now(KEY, 60, lambda: "from the other request")

        with patch.object(
            refreshing_cache.time, "sleep", side_effect=other_request_finishes
        ):
            value = get_or_refresh(KEY, 60, self.build)
        self.assertEqual(value, "from the other request")
        self.assertEqual(self.builds, 0)

    def test_empty_cache_builds_itself_if_the_other_build_takes_too_long(self):
        cache.add(refreshing_cache._lock_key(KEY), 1, 60)
        with (
            patch.object(refreshing_cache, "WAIT_SECONDS", 0.0),
            patch.object(refreshing_cache.time, "sleep"),
        ):
            self.assertEqual(get_or_refresh(KEY, 60, self.build), "value 1")

    def test_lock_is_freed_when_the_first_build_fails(self):
        def broken():
            raise RuntimeError("db down")

        with self.assertRaises(RuntimeError):
            get_or_refresh(KEY, 60, broken)
        self.assertIsNone(cache.get(refreshing_cache._lock_key(KEY)))
        self.assertEqual(get_or_refresh(KEY, 60, self.build), "value 1")
