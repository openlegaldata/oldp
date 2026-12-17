"""Tests for the law page cache invalidation (oldp.apps.laws.cache)."""

from unittest import mock

from django.core.cache import caches
from django.test import TestCase, override_settings, tag
from django.urls import reverse

from oldp.apps.laws.cache import is_stale_law_page, law_page_path
from oldp.apps.laws.models import Law, LawBook

LOCMEM = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "law-cache-tests",
    }
}


class FakeRedisCache:
    """Minimal stand-in for the django-redis methods the invalidation uses."""

    def __init__(self, keys):
        self.keys = set(keys)
        self.scans = []

    def iter_keys(self, pattern, itersize=None):
        self.scans.append((pattern, itersize))
        return iter(sorted(self.keys))

    def delete_many(self, keys):
        self.keys -= set(keys)


@tag("cache")
@override_settings(CACHES=LOCMEM)
class LawPageCacheKeyTestCase(TestCase):
    """The key matcher must match the keys the views really write."""

    fixtures = ["laws/laws.json"]

    def setUp(self):
        caches["default"].clear()

    def cached_keys(self):
        # LocMemCache stores keys as ":<version>:<key>".
        keys = [k.split(":", 2)[2] for k in caches["default"]._cache]
        return [k for k in keys if k.startswith("view_cache_")]

    def test_matches_keys_written_by_the_law_views(self):
        urls = [
            reverse("laws:book", args=("gg",)),
            reverse("laws:book", args=("gg",)) + "?revision_date=2010-07-26",
            reverse("laws:law", args=("gg", "artikel-1")),
            reverse("laws:book", args=("aappro-2002",)),
            reverse("laws:index"),
            reverse("laws:index_char", args=("g",)),
        ]
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 200, url)

        keys = self.cached_keys()
        self.assertEqual(len(keys), len(urls), keys)

        paths = sorted(law_page_path(k) for k in keys)
        self.assertEqual(paths, sorted(urls))

        stale = {law_page_path(k) for k in keys if is_stale_law_page(k, "gg", False)}
        self.assertEqual(stale, set(urls[:3]))

        stale_with_index = {
            law_page_path(k) for k in keys if is_stale_law_page(k, "gg", True)
        }
        self.assertEqual(stale_with_index, set(urls[:3] + urls[4:]))


@tag("cache")
class LawPageCacheMatcherTestCase(TestCase):
    def key(self, path, role="anon"):
        return f"view_cache_de.example.org_de_GET_{path}_{role}"

    def test_book_pages(self):
        for path in ["/law/gg/", "/law/gg/?revision_date=2010-07-26", "/law/gg/1"]:
            self.assertTrue(is_stale_law_page(self.key(path), "gg", False), path)
        for role in ["auth", "staff"]:
            self.assertTrue(is_stale_law_page(self.key("/law/gg/1", role), "gg", False))

    def test_other_books_and_prefixes_do_not_match(self):
        for path in ["/law/ggg/", "/law/g/", "/law/bgb/gg", "/case/gg/"]:
            self.assertFalse(is_stale_law_page(self.key(path), "gg", False), path)

    def test_law_in_query_string_does_not_match(self):
        key = self.key("/search/?q=/law/gg/1")
        self.assertIsNone(law_page_path(key))
        self.assertFalse(is_stale_law_page(key, "gg", True))

    def test_index_pages_only_with_include_index(self):
        for path in ["/law/", "/law/?page=2", "/law/g/", "/law/0-9/", "/law/g/?page=3"]:
            self.assertFalse(is_stale_law_page(self.key(path), "gg", False), path)
            self.assertTrue(is_stale_law_page(self.key(path), "gg", True), path)
        # Other books' pages are not index pages.
        self.assertFalse(is_stale_law_page(self.key("/law/bgb/"), "gg", True))


@tag("cache")
class LawPageCacheSignalTestCase(TestCase):
    fixtures = ["laws/laws.json"]

    KEYS = [
        "view_cache_h_de_GET_/law/gg/_anon",
        "view_cache_h_de_GET_/law/gg/artikel-1_staff",
        "view_cache_h_en_GET_/law/gg/?revision_date=2010-07-26_auth",
        "view_cache_h_de_GET_/law/_anon",
        "view_cache_h_de_GET_/law/g/_anon",
        "view_cache_h_de_GET_/law/aappro-2002/_anon",
        "view_cache_h_de_GET_/case/foo/_anon",
    ]

    def run_with_fake_cache(self, action):
        fake = FakeRedisCache(self.KEYS)
        with mock.patch("oldp.apps.laws.cache.cache", fake):
            action()
        return fake

    def test_book_save_drops_book_and_index_pages(self):
        book = LawBook.objects.filter(slug="gg").first()
        fake = self.run_with_fake_cache(book.save)

        self.assertEqual(
            fake.keys,
            {
                "view_cache_h_de_GET_/law/aappro-2002/_anon",
                "view_cache_h_de_GET_/case/foo/_anon",
            },
        )
        self.assertEqual(fake.scans, [("view_cache_*_/law/*", 5000)])

    def test_law_save_drops_book_pages_only(self):
        law = Law.objects.filter(book__slug="gg", slug="artikel-1").first()
        fake = self.run_with_fake_cache(law.save)

        self.assertEqual(
            fake.keys,
            {
                "view_cache_h_de_GET_/law/_anon",
                "view_cache_h_de_GET_/law/g/_anon",
                "view_cache_h_de_GET_/law/aappro-2002/_anon",
                "view_cache_h_de_GET_/case/foo/_anon",
            },
        )

    def test_backend_without_scan_is_skipped(self):
        # DummyCache (test settings) has no iter_keys: saving must not fail.
        LawBook.objects.filter(slug="gg").first().save()
