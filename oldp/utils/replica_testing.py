"""Settings of replica mode for tests.

The test suite runs with ``TestConfiguration``. Tests of replica mode switch
to the replica's settings with ``override_settings(**replica_overrides())``,
which takes them from ``ReplicaSettings`` itself, so the tests exercise the
values a replica really runs with.

Two things ``override_settings`` cannot reach are checked by booting the
configuration class in a subprocess instead
(``oldp.api.tests.test_replica_configuration``): class attributes that DRF
binds when a view class is defined (renderers), and what happens at start
(tool registration, the start-up checks).
"""

import tempfile
from pathlib import Path

from configurations.values import Value
from django.conf import settings

from oldp.settings import REPLICA_TEMPLATES_DIR, ReplicaSettings

#: A key that passes the replica's start-up check.
TEST_SECRET_KEY = "replica-test-secret-key-0123456789abcdef"
TEST_SITE_URL = "https://replica.example"
#: The name a replica in the tests runs under, and its addresses.
TEST_SITE_TITLE = "Example Law Data"
TEST_SITE_EMAIL = "support@replica.example"
TEST_FROM_EMAIL = "Example Law Data <no-reply@replica.example>"

_pages_dir = None


def pages_dir() -> str:
    """A directory with the three legal pages, created once per process."""
    global _pages_dir
    if _pages_dir is None:
        _pages_dir = tempfile.mkdtemp(prefix="replica-pages-")
        for slug, title in (
            ("imprint", "Replica imprint"),
            ("privacy", "Replica privacy policy"),
            ("terms", "Replica terms"),
        ):
            Path(_pages_dir, f"{slug}.md").write_text(
                f"title: {title}\n\n# {title}\n\nText of the {slug} page.\n",
                encoding="utf-8",
            )
    return _pages_dir


def replica_overrides(**extra) -> dict:
    """Return the settings of ``ReplicaSettings`` for ``override_settings``.

    Args:
        **extra: Further settings, which win over the replica's.

    Returns:
        The constants of ``ReplicaSettings`` plus test values for the
        settings a replica reads from the environment, and an in-memory
        cache (tests clear it in ``setUp``). ``LOGGING`` is left out, so the
        test run keeps its quiet logging.
    """
    overrides = {
        name: value
        for name, value in vars(ReplicaSettings).items()
        if name.isupper() and not isinstance(value, Value)
    }
    overrides.pop("LOGGING", None)
    overrides["REST_FRAMEWORK"] = {
        **overrides["REST_FRAMEWORK"],
        # Filled in at start-up from the rate settings; keep the test rates.
        "DEFAULT_THROTTLE_RATES": settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"],
    }
    # What ReplicaSettings.post_setup does at start: the templates of the
    # replica's content pages come before the website's.
    engine = settings.TEMPLATES[0]
    dirs = [d for d in engine["DIRS"] if str(d) != REPLICA_TEMPLATES_DIR]
    overrides["TEMPLATES"] = [{**engine, "DIRS": [REPLICA_TEMPLATES_DIR, *dirs]}]
    overrides.update(
        # The test run uses a dummy cache. Replica tests get a real one, so
        # that they also show what a cached answer would do.
        CACHES={
            "default": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": "replica-tests",
            }
        },
        SECRET_KEY=TEST_SECRET_KEY,
        ALLOWED_HOSTS=["testserver", "replica.example"],
        SITE_URL=TEST_SITE_URL,
        SITE_TITLE=TEST_SITE_TITLE,
        SITE_NAME="",
        SITE_EMAIL=TEST_SITE_EMAIL,
        DEFAULT_FROM_EMAIL=TEST_FROM_EMAIL,
        API_TERMS_URL="",
        MCP_SERVER_NAME="",
        MCP_PLATFORM_NAME="",
        MARKDOWN_PAGES_DIR=pages_dir(),
        # Requests are counted; the counters stay in the test process.
        USAGE_METERING_ENABLED=True,
        USAGE_REDIS_URL="",
        ADMINS=(),
        SOCIALACCOUNT_PROVIDERS={},
    )
    overrides.update(extra)
    return overrides
