"""Boot ``ReplicaConfiguration`` for real, in a process of its own.

The other replica tests switch settings with ``override_settings``. That
cannot show three things, which are checked here by starting Django with
``DJANGO_CONFIGURATION=ReplicaConfiguration``:

- what is fixed when classes are defined (the renderers of the API views,
  the tools and instructions of the MCP server);
- that environment variables cannot open what replica mode closes;
- that a replica refuses to start with an unsafe or incomplete
  configuration.
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from oldp.api.tests.test_replica_routes import FOREIGN_NAMES
from oldp.utils.replica_testing import (
    TEST_FROM_EMAIL,
    TEST_SECRET_KEY,
    TEST_SITE_EMAIL,
    TEST_SITE_TITLE,
    TEST_SITE_URL,
    pages_dir,
)

PROBE = """
import json
import configurations
configurations.setup()

from django.conf import settings
from django.core.checks import run_checks
from django.urls import Resolver404, get_resolver, resolve
from oldp.apps.mcp.server import global_mcp_server

# Load the URLconf first, as a server does with its first request.
get_resolver().url_patterns

from oldp.apps.cases.api_views import CaseViewSet
from oldp.api.urls_replica import router


def routed(path):
    try:
        resolve(path)
    except Resolver404:
        return False
    return True


tools = sorted(tool.name for tool in global_mcp_server._tool_manager.list_tools())
print(json.dumps({
    "replica_mode": settings.REPLICA_MODE,
    "debug": settings.DEBUG,
    "secret_key": settings.SECRET_KEY,
    "allowed_hosts": settings.ALLOWED_HOSTS,
    "middleware": settings.MIDDLEWARE,
    "conn_max_age": settings.DATABASES["default"].get("CONN_MAX_AGE"),
    "signup_open": settings.ACCOUNT_SIGNUP_OPEN,
    "mcp_require_auth": settings.MCP_REQUIRE_AUTH,
    "social_providers": settings.SOCIALACCOUNT_PROVIDERS,
    "throttle_rates": settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"],
    "oldp_log_level": settings.LOGGING["loggers"]["oldp"]["level"],
    "renderers": [cls.__name__ for cls in CaseViewSet.renderer_classes],
    "routed_renderers": sorted({
        cls.__name__
        for _prefix, viewset, _basename in router.registry
        for cls in viewset.renderer_classes
    }),
    "tools": tools,
    "instructions": global_mcp_server.instructions,
    "server_name": global_mcp_server._lowlevel_server.name,
    "tool_texts": [
        f"{tool.name} {tool.title} {tool.description}"
        for tool in global_mcp_server._tool_manager.list_tools()
    ],
    "site_title": settings.SITE_TITLE,
    "usage_metering": settings.USAGE_METERING_ENABLED,
    "usage_redis_url": settings.USAGE_REDIS_URL,
    "template_dirs": [str(d) for d in settings.TEMPLATES[0]["DIRS"]],
    "static_dirs": [str(d) for d in settings.STATICFILES_DIRS],
    "admin_routed": routed("/admin/"),
    "signup_routed": routed("/accounts/signup/"),
    "api_routed": routed("/api/cases/"),
    "checks": [str(message) for message in run_checks()],
}))
"""


def expected_checks() -> list[str]:
    """What the system checks say about a sound replica.

    Nothing where the image's Sass compiler and the ``redis`` extra are
    installed, as in the image. Without the compiler the stylesheet of the
    layout cannot be compiled, which is a warning. Without the Python
    package ``redis`` the requests cannot be counted in the store the
    replica names, which is an error; the test environment of ``make test``
    does not install that extra.
    """
    messages = []
    if not shutil.which("sass"):
        messages.append(
            "?: (oldp.theme.W001) No Sass compiler ('sass') is installed: "
            "/theme.css carries the base colours only, without derived shades, "
            "gradients, the dark scheme or the theme's own SCSS."
        )
    if importlib.util.find_spec("redis") is None:
        messages.append(
            "?: (oldp.usage.E001) USAGE_REDIS_URL is set, but the Python "
            "package 'redis' is not installed.\n"
            "\tHINT: Install oldp with the extra 'redis'."
        )
    return messages


def boot(script=PROBE, **env):
    """Start Django as a replica and return the finished process.

    Args:
        script: Python source to run.
        **env: Environment variables. ``None`` removes a variable.
    """
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("DJANGO_")
    }
    environment.update(
        DJANGO_SETTINGS_MODULE="oldp.settings",
        DJANGO_CONFIGURATION="ReplicaConfiguration",
        DJANGO_SECRET_KEY=TEST_SECRET_KEY,
        DJANGO_ALLOWED_HOSTS="replica.example",
        DJANGO_SITE_URL=TEST_SITE_URL,
        DJANGO_SITE_TITLE=TEST_SITE_TITLE,
        DJANGO_SITE_EMAIL=TEST_SITE_EMAIL,
        DJANGO_DEFAULT_FROM_EMAIL=TEST_FROM_EMAIL,
        DJANGO_MARKDOWN_PAGES_DIR=pages_dir(),
        # Never connected to: the configuration only checks the URL.
        DJANGO_USAGE_REDIS_URL="redis://usage-redis.invalid:6379/0",
    )
    for name, value in env.items():
        if value is None:
            environment.pop(name, None)
        else:
            environment[name] = value
    return subprocess.run(
        [sys.executable, "-W", "ignore", "-c", script],
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        cwd=Path(__file__).resolve().parents[3],
    )


class ReplicaConfigurationBootTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # One start with every attempt to open the replica from outside.
        process = boot(
            DJANGO_DEBUG="True",
            DJANGO_ACCOUNT_SIGNUP_OPEN="True",
            DJANGO_MCP_REQUIRE_AUTH="False",
            DJANGO_MCP_DISABLED_TOOLS="",
            DJANGO_API_ANON_RESPONSE_CACHE="True",
            DJANGO_GITHUB_CLIENT_ID="id",
            DJANGO_GITHUB_CLIENT_SECRET="secret",
            DJANGO_API_USER_RATE="77/hour",
            DJANGO_GZIP_ENABLED="False",
            DJANGO_DB_CONN_MAX_AGE="60",
        )
        if process.returncode != 0:
            raise AssertionError(f"replica did not start:\n{process.stderr[-3000:]}")
        cls.state = json.loads(process.stdout.strip().splitlines()[-1])

    def test_starts_in_replica_mode(self):
        self.assertTrue(self.state["replica_mode"])
        self.assertEqual(self.state["secret_key"], TEST_SECRET_KEY)
        self.assertEqual(self.state["allowed_hosts"], ["replica.example"])
        self.assertEqual(self.state["checks"], expected_checks())

    def test_templates_of_the_content_pages_come_first(self):
        self.assertTrue(self.state["template_dirs"][0].endswith("templates_replica"))

    def test_environment_cannot_open_it(self):
        self.assertFalse(self.state["debug"])
        self.assertFalse(self.state["signup_open"])
        self.assertTrue(self.state["mcp_require_auth"])
        self.assertEqual(self.state["social_providers"], {})
        self.assertNotIn("submit_feedback", self.state["tools"])

    def test_requests_are_counted_in_a_store_of_their_own(self):
        self.assertTrue(self.state["usage_metering"])
        self.assertEqual(
            self.state["usage_redis_url"], "redis://usage-redis.invalid:6379/0"
        )

    def test_environment_still_sets_what_is_meant_to_be_set(self):
        self.assertEqual(self.state["throttle_rates"]["user"], "77/hour")
        # Compression can be left to the web server, connections kept open.
        self.assertNotIn(
            "django.middleware.gzip.GZipMiddleware", self.state["middleware"]
        )
        self.assertIn(
            "django.middleware.security.SecurityMiddleware", self.state["middleware"]
        )
        self.assertEqual(self.state["conn_max_age"], 60)

    def test_api_answers_in_json_only(self):
        # No browsable API: its pages use the website's layout and forms.
        self.assertEqual(self.state["renderers"], ["JSONRenderer"])
        self.assertEqual(self.state["routed_renderers"], ["JSONRenderer"])

    def test_mcp_server_has_the_read_tools_only(self):
        tools = self.state["tools"]

        self.assertIn("search_cases", tools)
        self.assertIn("get_case", tools)
        self.assertIn("whoami", tools)
        self.assertNotIn("submit_feedback", tools)
        self.assertNotIn("submit_feedback", self.state["instructions"])

    def test_routes(self):
        self.assertTrue(self.state["api_routed"])
        self.assertFalse(self.state["admin_routed"])
        self.assertFalse(self.state["signup_routed"])

    def test_logs_at_info(self):
        self.assertEqual(self.state["oldp_log_level"], "INFO")

    def test_mcp_server_runs_under_the_replicas_name(self):
        self.assertEqual(self.state["site_title"], TEST_SITE_TITLE)
        self.assertEqual(self.state["server_name"], "example-law-data")
        texts = [self.state["instructions"], *self.state["tool_texts"]]
        self.assertGreater(len(texts), 10)
        for text in texts:
            self.assertIsNone(FOREIGN_NAMES.search(text), text[:200])


class ReplicaThemeDirectoryBootTests(SimpleTestCase):
    """A replica started with a theme directory."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.theme = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.theme.cleanup)
        for part in ("templates", "static/sample"):
            Path(cls.theme.name, part).mkdir(parents=True)
        Path(cls.theme.name, "static/sample/logo.svg").write_text("<svg/>")
        process = boot(
            DJANGO_THEME_DIR=cls.theme.name,
            DJANGO_THEME_LOGO="sample/logo.svg",
            DJANGO_THEME_PRIMARY_COLOR="#0a0b0c",
        )
        if process.returncode != 0:
            raise AssertionError(f"replica did not start:\n{process.stderr[-3000:]}")
        cls.state = json.loads(process.stdout.strip().splitlines()[-1])

    def test_theme_directory_comes_first(self):
        templates = str(Path(self.theme.name, "templates"))
        static = str(Path(self.theme.name, "static"))

        self.assertEqual(self.state["template_dirs"][0], templates)
        self.assertTrue(self.state["template_dirs"][1].endswith("templates_replica"))
        self.assertEqual(self.state["static_dirs"][0], static)
        # The directories shipped with the code are still searched after it.
        self.assertGreater(len(self.state["template_dirs"]), 1)
        self.assertGreater(len(self.state["static_dirs"]), 1)

    def test_theme_passes_the_checks(self):
        self.assertEqual(self.state["checks"], expected_checks())


class ReplicaConfigurationRefusalTests(SimpleTestCase):
    """A replica with an unsafe or incomplete configuration does not start."""

    def assertRefused(self, expected, **env):
        process = boot("import configurations; configurations.setup()", **env)

        self.assertNotEqual(process.returncode, 0, process.stdout)
        self.assertIn(expected, process.stderr)

    def test_missing_secret_key(self):
        self.assertRefused("SECRET_KEY", DJANGO_SECRET_KEY=None)

    def test_short_secret_key(self):
        self.assertRefused("SECRET_KEY", DJANGO_SECRET_KEY="short")

    def test_wildcard_host(self):
        self.assertRefused("ALLOWED_HOSTS", DJANGO_ALLOWED_HOSTS="*")

    def test_counting_cannot_be_switched_off(self):
        process = boot(DJANGO_USAGE_METERING_ENABLED="false")
        self.assertEqual(process.returncode, 0, process.stderr)
        state = json.loads(process.stdout.strip().splitlines()[-1])
        self.assertTrue(state["usage_metering"])

    def test_missing_counter_store(self):
        self.assertRefused("USAGE_REDIS_URL", DJANGO_USAGE_REDIS_URL=None)
        self.assertRefused("USAGE_REDIS_URL", DJANGO_USAGE_REDIS_URL="")
        self.assertRefused("USAGE_REDIS_URL", DJANGO_USAGE_REDIS_URL="localhost:6379")

    def test_missing_name_or_address(self):
        for name in ("SITE_TITLE", "SITE_EMAIL", "DEFAULT_FROM_EMAIL"):
            with self.subTest(name=name):
                self.assertRefused(name, **{f"DJANGO_{name}": None})

    def test_colour_that_is_no_hex_value(self):
        self.assertRefused(
            "THEME_HEADER_BG must be a hex colour",
            DJANGO_THEME_HEADER_BG="navy; } body { display: none",
        )

    def test_logo_that_does_not_exist(self):
        self.assertRefused(
            "THEME_LOGO names the static file 'missing/logo.svg'",
            DJANGO_THEME_LOGO="missing/logo.svg",
        )

    def test_theme_directory_that_does_not_exist(self):
        self.assertRefused("THEME_DIR", DJANGO_THEME_DIR="/no/such/theme")

    def test_missing_legal_pages(self):
        with tempfile.TemporaryDirectory() as empty:
            missing = os.path.join(empty, "not-there")
            self.assertRefused("MARKDOWN_PAGES_DIR", DJANGO_MARKDOWN_PAGES_DIR=missing)
