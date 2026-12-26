"""Tests for ``GET /api/version/``."""

from django.contrib.auth.models import Permission, User
from django.core.cache import cache
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

import oldp
from oldp.api.version import (
    MIGRATION_STATE_CACHE_KEY,
    VIEW_VERSION_PERMISSION,
    applied_migrations,
    git_sha,
    image_digest,
)
from oldp.apps.accounts import replica_users
from oldp.apps.accounts.models import APIToken

LOCMEM_CACHE = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "version-tests",
    }
}
SHA = "0123456789abcdef0123456789abcdef01234567"
DIGEST = "sha256:" + "ab" * 32


class VersionAccessTests(TestCase):
    """Only a user who holds the permission, or a superuser, gets an answer."""

    @classmethod
    def setUpTestData(cls):
        cls.url = reverse("api-version")
        cls.regular = User.objects.create_user("regular", password="pw")  # noqa: S106
        cls.staff = User.objects.create_user(
            "staff",
            password="pw",  # noqa: S106
            is_staff=True,
        )
        cls.monitor = User.objects.create_user("monitor", password="pw")  # noqa: S106
        replica_users.grant(cls.monitor, "version")
        cls.superuser = User.objects.create_superuser(
            "root",
            password="pw",  # noqa: S106
        )

    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def _status(self, user=None, **extra):
        client = APIClient()
        if user is not None:
            client.force_authenticate(user=user)
        return client.get(self.url, **extra).status_code

    def test_the_permission_exists_under_its_name(self):
        app_label, codename = VIEW_VERSION_PERMISSION.split(".")
        permission = Permission.objects.get(
            content_type__app_label=app_label, codename=codename
        )
        self.assertEqual(permission.content_type.model, "apitoken")
        self.assertEqual(replica_users.RIGHTS["version"], (app_label, codename))

    def test_anonymous_is_refused_and_learns_nothing(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(set(response.json()), {"code", "message"})
        for word in ("git_sha", "image_digest", "migrations", oldp.__version__):
            self.assertNotIn(word, response.content.decode())

    def test_regular_user_is_refused(self):
        self.client.force_authenticate(user=self.regular)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(set(response.json()), {"code", "message"})
        for word in ("git_sha", "image_digest", "migrations", oldp.__version__):
            self.assertNotIn(word, response.content.decode())

    def test_staff_without_the_permission_is_refused(self):
        self.assertEqual(self._status(self.staff), 403)

    def test_user_with_the_permission_is_let_in(self):
        self.assertEqual(self._status(self.monitor), 200)

    def test_superuser_is_let_in(self):
        self.assertEqual(self._status(self.superuser), 200)

    def test_disabled_user_with_the_permission_is_refused(self):
        self.monitor.is_active = False
        self.monitor.save()

        self.assertEqual(self._status(self.monitor), 403)

    def test_permission_through_a_group_counts(self):
        from django.contrib.auth.models import Group

        group = Group.objects.create(name="operators")
        group.permissions.add(
            Permission.objects.get(
                content_type__app_label="accounts", codename="view_version"
            )
        )
        self.regular.groups.add(group)
        # has_perm() caches per user object; read the user anew.
        self.assertEqual(self._status(User.objects.get(pk=self.regular.pk)), 200)

    def test_api_token_of_a_permitted_user(self):
        """The permission belongs to the user and holds for each token."""
        token = APIToken.objects.create(user=self.monitor, name="probe")

        response = self.client.get(self.url, HTTP_AUTHORIZATION=f"Token {token.key}")

        self.assertEqual(response.status_code, 200)

    def test_api_token_of_a_regular_user(self):
        token = APIToken.objects.create(
            user=self.regular, name="all", scopes=["read", "write", "delete"]
        )

        response = self.client.get(self.url, HTTP_AUTHORIZATION=f"Token {token.key}")

        self.assertEqual(response.status_code, 403)

    def test_session_of_a_permitted_user(self):
        self.client.force_login(self.monitor)

        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_invalid_credentials_are_refused(self):
        response = self.client.get(self.url, HTTP_AUTHORIZATION="Token not-a-token")

        self.assertEqual(response.status_code, 401)

    def test_revoked_right_closes_the_endpoint(self):
        replica_users.revoke(self.monitor, "version")

        self.assertEqual(replica_users.rights_of(self.monitor), [])
        self.assertEqual(self._status(User.objects.get(pk=self.monitor.pk)), 403)

    def test_rights_of(self):
        self.assertEqual(replica_users.rights_of(self.monitor), ["version"])
        self.assertEqual(replica_users.rights_of(self.regular), [])
        replica_users.grant(self.monitor, "version")  # twice changes nothing
        self.assertEqual(self.monitor.user_permissions.count(), 1)

    def test_writes_are_refused_for_everybody(self):
        for user, expected in (
            (None, {401}),
            (self.regular, {403}),
            (self.monitor, {405}),
        ):
            client = APIClient()
            if user is not None:
                client.force_authenticate(user=user)
            for method in ("post", "put", "patch", "delete"):
                response = getattr(client, method)(self.url, {}, format="json")
                with self.subTest(user=user, method=method):
                    self.assertIn(response.status_code, expected)


class VersionEndpointTests(TestCase):
    """What a permitted user reads: which build runs, never from a client cache."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.url = reverse("api-version")
        self.user = User.objects.create_user("monitor", password="pw")  # noqa: S106
        replica_users.grant(self.user, "version")
        self.client.force_authenticate(user=self.user)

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

    def test_answer_says_nothing_about_the_caller(self):
        other = User.objects.create_superuser("root", password="pw")  # noqa: S106
        first = self.client.get(self.url).json()
        self.client.force_authenticate(user=other)

        self.assertEqual(first, self.client.get(self.url).json())

    @override_settings(
        REST_FRAMEWORK={
            "DEFAULT_THROTTLE_CLASSES": ("rest_framework.throttling.UserRateThrottle",),
            "DEFAULT_THROTTLE_RATES": {"user": "1/day"},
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

        # The permission check reads the user's permissions once per request
        # object; the state itself comes from the cache.
        state = cache.get(MIGRATION_STATE_CACHE_KEY)
        with self.assertNumQueries(0):
            response = self.client.get(self.url)
        self.assertEqual(state, cache.get(MIGRATION_STATE_CACHE_KEY))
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
