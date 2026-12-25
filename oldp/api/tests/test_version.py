"""Tests for ``GET /api/version/``."""

from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

import oldp
from oldp.api.version import (
    MIGRATION_STATE_CACHE_KEY,
    applied_migrations,
    git_sha,
    image_digest,
)

LOCMEM_CACHE = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "version-tests",
    }
}
SHA = "0123456789abcdef0123456789abcdef01234567"
DIGEST = "sha256:" + "ab" * 32


class VersionEndpointTests(TestCase):
    """The endpoint is open, uncached by clients and tells which build runs."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.url = reverse("api-version")

    def test_route(self):
        self.assertEqual(self.url, "/api/version/")

    @override_settings(OLDP_GIT_SHA=SHA, OLDP_IMAGE_DIGEST=DIGEST)
    def test_reports_build_identity(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertEqual(response["Cache-Control"], "no-store")
        data = response.json()
        self.assertEqual(
            set(data), {"version", "git_sha", "image_digest", "migrations", "data"}
        )
        self.assertEqual(data["version"], oldp.__version__)
        self.assertEqual(data["git_sha"], SHA)
        self.assertEqual(data["image_digest"], DIGEST)

    @override_settings(OLDP_GIT_SHA="", OLDP_IMAGE_DIGEST="")
    def test_unknown_build_is_null(self):
        data = self.client.get(self.url).json()

        self.assertIsNone(data["git_sha"])
        self.assertIsNone(data["image_digest"])

    def test_reports_latest_migration_per_app(self):
        data = self.client.get(self.url).json()

        applied = MigrationRecorder(connection).applied_migrations()
        for app in ("cases", "laws", "courts", "references", "accounts"):
            names = [name for a, name in applied if a == app]
            self.assertTrue(names, app)
            self.assertEqual(data["migrations"][app], max(names))
        self.assertEqual(list(data["migrations"]), sorted(data["migrations"]))

    def test_same_answer_with_and_without_credentials(self):
        user = User.objects.create_user("version-user", password="pw")  # noqa: S106
        anonymous = self.client.get(self.url).json()
        self.client.force_authenticate(user=user)
        authenticated = self.client.get(self.url).json()

        self.assertEqual(anonymous, authenticated)

    def test_invalid_credentials_are_ignored(self):
        """A monitoring probe with a stale token still gets an answer."""
        response = self.client.get(self.url, HTTP_AUTHORIZATION="Token not-a-token")

        self.assertEqual(response.status_code, 200)

    def test_read_only(self):
        for method in ("post", "put", "patch", "delete"):
            response = getattr(self.client, method)(self.url, {}, format="json")
            self.assertEqual(response.status_code, 405, method)

    @override_settings(
        REST_FRAMEWORK={
            "DEFAULT_THROTTLE_CLASSES": ("rest_framework.throttling.AnonRateThrottle",),
            "DEFAULT_THROTTLE_RATES": {"anon": "1/day"},
        },
        CACHES=LOCMEM_CACHE,
    )
    def test_not_throttled(self):
        for _ in range(3):
            self.assertEqual(self.client.get(self.url).status_code, 200)

    @override_settings(CACHES=LOCMEM_CACHE)
    def test_migration_state_is_cached(self):
        cache.clear()
        self.client.get(self.url)
        self.assertIsNotNone(cache.get(MIGRATION_STATE_CACHE_KEY))

        with self.assertNumQueries(0):
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        cache.clear()


class BuildIdentityTests(TestCase):
    """Only values that look like a commit id or a digest are reported."""

    def test_git_sha_formats(self):
        for value, expected in (
            (SHA, SHA),
            (SHA.upper() + "\n", SHA),
            ("0123abc", "0123abc"),
            ("", None),
            ("unknown", None),
            ("<script>", None),
            (SHA + "0", None),
        ):
            with override_settings(OLDP_GIT_SHA=value):
                self.assertEqual(git_sha(), expected, value)

    def test_image_digest_formats(self):
        for value, expected in (
            (DIGEST, DIGEST),
            (" " + DIGEST + " ", DIGEST),
            ("", None),
            ("ab" * 32, None),
            ("sha256:abc", None),
            ("ghcr.io/openlegaldata/oldp@" + DIGEST, None),
        ):
            with override_settings(OLDP_IMAGE_DIGEST=value):
                self.assertEqual(image_digest(), expected, value)

    def test_applied_migrations_can_be_restricted(self):
        result = applied_migrations(app_labels={"cases", "laws"})

        self.assertEqual(set(result), {"cases", "laws"})
