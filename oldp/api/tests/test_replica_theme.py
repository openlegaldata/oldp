"""The look and the name of a replica come from its settings.

A replica gets a second name, other colours and a theme directory here, and
everything it shows is checked for them: the pages, the stylesheet, mails,
the API documentation and the MCP server. Nothing may still carry the names
the code ships as defaults. See docs/replica.md, "Theme".

What a replica refuses to start with (an invalid colour, a missing logo) is
tested by booting the configuration, in ``test_replica_configuration``.
"""

import json
import re
import shutil
import tempfile
from pathlib import Path
from unittest import skipUnless

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.core.checks import run_checks
from django.template.loader import get_template
from django.test import Client, SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from oldp.api.tests.test_replica_routes import FOREIGN_NAMES
from oldp.apps.accounts import replica_users
from oldp.apps.accounts.models import APIToken
from oldp.apps.mcp.annotations import apply_server_identity, platform_name, server_name
from oldp.apps.mcp.server import global_mcp_server
from oldp.utils.replica_testing import replica_overrides
from oldp.utils.theme import (
    is_dark,
    plain_css,
    reset_cache,
    scss_entry,
    theme_css,
    theme_version,
)

TITLE = "Second Name Law"
EMAIL = "help@second.example"
SENDER = "Second Name Law <mail@second.example>"
SITE = "https://second.example"

#: The compiled stylesheet needs Dart Sass, which the image ships. Where
#: the tests run without it, the stylesheet's fallback is tested alone.
HAS_SASS = shutil.which("sass") is not None
needs_sass = skipUnless(HAS_SASS, "no Sass compiler installed")

_theme_dir = None


def theme_dir() -> str:
    """A theme directory with static files and one template, created once."""
    global _theme_dir
    if _theme_dir is None:
        _theme_dir = tempfile.mkdtemp(prefix="replica-theme-")
        static = Path(_theme_dir, "static", "second")
        static.mkdir(parents=True)
        for name in ("logo.svg", "favicon.ico", "extra.css"):
            static.joinpath(name).write_text("/* test */", encoding="utf-8")
        templates = Path(_theme_dir, "templates", "includes")
        templates.mkdir(parents=True)
        scss = Path(_theme_dir, "scss")
        scss.mkdir()
        scss.joinpath("own.scss").write_text(
            '@use "replica/palette" as palette;\n'
            ".own-rule { color: palette.$primary; }\n"
            "@if palette.$gradient { .own-gradient { top: 0; } }\n",
            encoding="utf-8",
        )
        scss.joinpath("broken.scss").write_text(
            ".broken { color: $no-such-variable; }\n", encoding="utf-8"
        )
    return _theme_dir


def theme_overrides(**extra) -> dict:
    """Replica settings with a second name, other colours and a theme dir."""
    directory = theme_dir()
    overrides = replica_overrides(
        SITE_TITLE=TITLE,
        SITE_EMAIL=EMAIL,
        DEFAULT_FROM_EMAIL=SENDER,
        SITE_URL=SITE,
        ALLOWED_HOSTS=["testserver", "second.example"],
        THEME_DIR=directory,
        THEME_PRIMARY_COLOR="#AA0011",
        THEME_ACCENT_COLOR="#00bb22",
        THEME_HEADER_BG="#0c0d0e",
        THEME_HEADER_TEXT="#f0f1f2",
        THEME_PAGE_BG="#fafbfc",
        THEME_TEXT_COLOR="#101112",
        THEME_LOGO="second/logo.svg",
        THEME_FAVICON="second/favicon.ico",
        THEME_CUSTOM_CSS="second/extra.css",
        STATICFILES_DIRS=[
            str(Path(directory, "static")),
            *settings.STATICFILES_DIRS,
        ],
        STORAGES={
            "staticfiles": {
                "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
            }
        },
    )
    overrides.update(extra)
    return overrides


def assert_own_name_only(test, text, where):
    """Fail if ``text`` carries a name the code ships as a default."""
    found = FOREIGN_NAMES.search(text)
    test.assertIsNone(
        found, found and f"{where}: …{text[max(0, found.start() - 120) :][:260]}…"
    )


@override_settings(**theme_overrides())
class ThemedPagesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(
            "reader", "reader@second.example", "a-long-password-1"
        )

    def setUp(self):
        cache.clear()
        self.browser = Client()

    def _pages(self):
        yield "login", self.browser.get("/accounts/login/")
        yield "password reset", self.browser.get("/accounts/password/reset/")
        yield "imprint", self.browser.get("/pages/imprint/")
        yield "not found", self.browser.get("/no/such/page/")
        self.browser.force_login(self.user)
        yield "tokens", self.browser.get("/accounts/api/tokens/")
        yield "change password", self.browser.get("/accounts/password/change/")
        yield "consent error", self.browser.get("/oauth/authorize/")

    def test_pages_show_name_logo_and_stylesheets(self):
        version = theme_version(settings)
        for name, response in self._pages():
            html = response.content.decode()
            with self.subTest(page=name):
                self.assertIn("<html", html)
                self.assertIn(f"- {TITLE}</title>", html)
                self.assertIn(
                    f'<img class="replica-logo" src="/static/second/logo.svg" '
                    f'alt="{TITLE}">',
                    html,
                )
                self.assertIn(
                    '<link rel="icon" href="/static/second/favicon.ico">', html
                )
                self.assertIn(
                    f'<link rel="stylesheet" href="/theme.css?v={version}">', html
                )
                self.assertIn(
                    '<link rel="stylesheet" href="/static/second/extra.css">', html
                )
                self.assertIn(f'href="mailto:{EMAIL}"', html)
                assert_own_name_only(self, html, name)

    def test_stylesheets_come_in_an_order_that_lets_the_theme_win(self):
        html = self.browser.get("/accounts/login/").content.decode()

        positions = [
            html.index("css/replica.css"),
            html.index("/theme.css?v="),
            html.index("second/extra.css"),
        ]

        self.assertEqual(positions, sorted(positions))

    def test_token_page_shows_the_replicas_own_address(self):
        self.browser.force_login(self.user)

        html = self.browser.get("/accounts/api/tokens/").content.decode()

        self.assertIn(f"{SITE}/api/cases/", html)

    def test_title_stands_next_to_the_logo_only_if_asked_for(self):
        without = self.browser.get("/accounts/login/").content.decode()
        with override_settings(THEME_SHOW_TITLE=True):
            with_title = self.browser.get("/accounts/login/").content.decode()

        self.assertNotIn(f"<span>{TITLE}</span>", without)
        # The title is read once: the image next to it has no text then.
        self.assertIn(f'alt=""><span>{TITLE}</span>', with_title)

    @override_settings(THEME_LOGO="", THEME_FAVICON="", THEME_CUSTOM_CSS="")
    def test_without_logo_the_title_is_shown_as_text(self):
        html = self.browser.get("/accounts/login/").content.decode()

        self.assertNotIn("<img", html)
        self.assertNotIn('rel="icon"', html)
        self.assertIn(f'<a class="replica-site-name" href="/">{TITLE}</a>', html)


@override_settings(**theme_overrides())
class ThemeDirectoryTemplateTests(TestCase):
    """A template in the theme directory comes before the shipped one."""

    def test_theme_template_overrides_a_block_of_the_layout(self):
        directory = Path(theme_dir(), "templates")
        directory.joinpath("layout_replica.html").write_text(
            '{% extends "layout_replica_base.html" %}', encoding="utf-8"
        )
        self.addCleanup(directory.joinpath("layout_replica.html").unlink)
        shipped = Path(get_template("layout_replica.html").origin.name)
        directory.joinpath("layout_replica_base.html").write_text(
            shipped.read_text(encoding="utf-8").replace(
                "{% block footer_links %}", "{% block footer_links %}THEME FOOTER "
            ),
            encoding="utf-8",
        )
        self.addCleanup(directory.joinpath("layout_replica_base.html").unlink)
        templates = [dict(settings.TEMPLATES[0])]
        templates[0]["DIRS"] = [str(directory), *templates[0]["DIRS"]]

        with override_settings(TEMPLATES=templates):
            html = Client().get("/accounts/login/").content.decode()

        self.assertIn("THEME FOOTER", html)
        self.assertIn(TITLE, html)


PLAIN_CSS = (
    ":root {\n"
    "    --theme-primary: #aa0011;\n"
    "    --theme-accent: #00bb22;\n"
    "    --theme-header-bg: #0c0d0e;\n"
    "    --theme-header-text: #f0f1f2;\n"
    "    --theme-page: #fafbfc;\n"
    "    --theme-text: #101112;\n"
    "}\n"
)


def properties(css: str, block: int = 0) -> dict:
    """Custom properties of the ``block``-th ``:root`` rule of a stylesheet."""
    body = css.split(":root{")[block + 1].split("}")[0]
    pairs = (item.split(":", 1) for item in body.split(";") if ":" in item)
    return {name.strip(): value.strip() for name, value in pairs}


@override_settings(**theme_overrides(THEME_SASS_COMMAND=""))
class ThemeStylesheetTests(SimpleTestCase):
    """The stylesheet where no Sass compiler is installed."""

    def test_stylesheet_sets_the_configured_colours(self):
        response = self.client.get("/theme.css")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/css; charset=utf-8")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.content.decode(), PLAIN_CSS)

    def test_shipped_stylesheet_uses_every_variable(self):
        shipped = Path(settings.STATICFILES_DIRS[-1], "css", "replica.css").read_text(
            encoding="utf-8"
        )

        for variable in (
            "--theme-primary",
            "--theme-accent",
            "--theme-header-bg",
            "--theme-header-text",
            "--theme-page",
            "--theme-text",
        ):
            self.assertIn(f"var({variable})", shipped)

    def test_shipped_stylesheet_has_a_default_for_every_property_it_uses(self):
        """Without a compiled stylesheet the layout falls back to these."""
        shipped = Path(settings.STATICFILES_DIRS[-1], "css", "replica.css").read_text(
            encoding="utf-8"
        )
        defaults = shipped.split(":root {")[1].split("}")[0]

        # ``var(--a, var(--b))`` names its own fallback and needs no default.
        used = set(re.findall(r"var\((--theme-[a-z-]+)\)", shipped))

        self.assertGreater(len(used), 12)
        for variable in sorted(used):
            self.assertIn(f"{variable}:", defaults)

    def test_shipped_defaults_are_gray(self):
        """The look that the code ships has no hue of its own."""
        shipped = Path(settings.STATICFILES_DIRS[-1], "css", "replica.css").read_text(
            encoding="utf-8"
        )
        defaults = shipped.split(":root {")[1].split("}")[0]
        neutral = ("--theme-success", "--theme-warning", "--theme-danger")
        lines = [
            line
            for line in defaults.splitlines()
            if "--theme-" in line and not line.strip().startswith(neutral)
        ]

        colours = re.findall(r"#([0-9a-f]{6})\b", "\n".join(lines))

        self.assertGreater(len(colours), 12)
        for colour in colours:
            red, green, blue = colour[0:2], colour[2:4], colour[4:6]
            self.assertTrue(red == green == blue, f"#{colour} is not gray")

    def test_fingerprinted_url_may_be_kept_for_good(self):
        version = theme_version(settings)

        current = self.client.get("/theme.css", {"v": version})
        stale = self.client.get("/theme.css", {"v": "an-older-one"})
        bare = self.client.get("/theme.css")

        self.assertIn("immutable", current["Cache-Control"])
        self.assertEqual(stale["Cache-Control"], "public, max-age=300")
        self.assertEqual(bare["Cache-Control"], "public, max-age=300")
        self.assertEqual(stale.content, current.content)

    def test_other_colours_give_another_fingerprint(self):
        before = theme_version(settings)

        with override_settings(THEME_PRIMARY_COLOR="#123456"):
            after = theme_version(settings)

        self.assertNotEqual(before, after)

    def test_stylesheet_is_read_only(self):
        self.assertEqual(self.client.head("/theme.css").status_code, 200)
        self.assertEqual(self.client.post("/theme.css").status_code, 405)

    def test_an_invalid_colour_is_never_written(self):
        with override_settings(THEME_PRIMARY_COLOR="red;} body{display:none"):
            css = theme_css(settings)
            entry = scss_entry(settings)

        self.assertNotIn("display", css)
        self.assertNotIn("--theme-primary", css)
        self.assertNotIn("display", entry)
        self.assertNotIn("$primary:", entry)

    def test_dark_colours_carry_white_text(self):
        for colour, dark in (
            ("#000000", True),
            ("#404040", True),
            ("#1d4e89", True),
            ("#aa0011", True),
            ("#d0d0d0", False),
            ("#ffd400", False),
            ("#fff", False),
        ):
            with self.subTest(colour=colour):
                self.assertEqual(is_dark(colour), dark)


@needs_sass
@override_settings(**theme_overrides())
class CompiledStylesheetTests(SimpleTestCase):
    """The stylesheet as the image serves it: compiled from SCSS."""

    def setUp(self):
        reset_cache()
        self.addCleanup(reset_cache)

    def test_base_colours_and_derived_shades(self):
        css = self.client.get("/theme.css").content.decode()
        root = properties(css)

        self.assertEqual(root["--theme-primary"], "#aa0011")
        self.assertEqual(root["--theme-accent"], "#00bb22")
        self.assertEqual(root["--theme-header-bg"], "#0c0d0e")
        self.assertEqual(root["--theme-header-text"], "#f0f1f2")
        self.assertEqual(root["--theme-page"], "#fafbfc")
        self.assertEqual(root["--theme-text"], "#101112")
        self.assertEqual(root["--theme-on-primary"], "#fff")
        self.assertEqual(root["color-scheme"], "light")
        for derived in (
            "--theme-primary-dark",
            "--theme-primary-light",
            "--theme-accent-light",
            "--theme-muted",
            "--theme-border",
            "--theme-border-strong",
            "--theme-surface",
            "--theme-highlight",
        ):
            self.assertRegex(root[derived], r"^#[0-9a-f]{3,6}$")
        self.assertNotEqual(root["--theme-primary-dark"], root["--theme-primary"])

    def test_compiled_stylesheet_sets_every_property_the_layout_uses(self):
        shipped = Path(settings.STATICFILES_DIRS[-1], "css", "replica.css").read_text(
            encoding="utf-8"
        )
        root = properties(theme_css(settings))

        for variable in sorted(set(re.findall(r"var\((--theme-[a-z-]+)", shipped))):
            self.assertIn(variable, root)

    def test_gradients_can_be_switched_off(self):
        with_gradient = properties(theme_css(settings))
        with override_settings(THEME_GRADIENT=False):
            flat = properties(theme_css(settings))

        self.assertIn("linear-gradient", with_gradient["--theme-header-background"])
        self.assertIn("linear-gradient", with_gradient["--theme-primary-background"])
        self.assertEqual(flat["--theme-header-background"], "#0c0d0e")
        self.assertEqual(flat["--theme-primary-background"], "#aa0011")
        self.assertNotIn("gradient", theme_css_without_spaces(flat))

    def test_dark_scheme_turns_the_page_dark_and_keeps_the_hues(self):
        light = properties(theme_css(settings))
        with override_settings(THEME_COLOR_SCHEME="dark"):
            dark = properties(theme_css(settings))

        self.assertEqual(dark["color-scheme"], "dark")
        self.assertTrue(is_dark(dark["--theme-page"]))
        self.assertTrue(is_dark(dark["--theme-surface"]))
        self.assertFalse(is_dark(dark["--theme-text"]))
        self.assertFalse(is_dark(light["--theme-page"]))
        # The header keeps its colour; links get a lighter shade of primary.
        self.assertEqual(dark["--theme-header-bg"], "#0c0d0e")
        self.assertNotEqual(dark["--theme-primary"], light["--theme-primary"])

    def test_auto_scheme_follows_the_reader(self):
        with override_settings(THEME_COLOR_SCHEME="auto"):
            css = theme_css(settings)

        self.assertIn("@media(prefers-color-scheme: dark){:root{", css)
        self.assertEqual(properties(css, 0)["color-scheme"], "light")
        self.assertEqual(properties(css, 1)["color-scheme"], "dark")
        self.assertNotIn("prefers-color-scheme", theme_css(settings))

    def test_a_light_primary_colour_carries_dark_text(self):
        with override_settings(THEME_PRIMARY_COLOR="#ffd400"):
            root = properties(theme_css(settings))

        self.assertTrue(is_dark(root["--theme-on-primary"]))

    def test_the_themes_own_scss_follows_the_palette(self):
        with override_settings(THEME_SCSS="own"):
            css = theme_css(settings)
            flat = None
            with override_settings(THEME_GRADIENT=False):
                flat = theme_css(settings)

        self.assertIn(".own-rule{color:#a01}", css)
        self.assertLess(css.index(":root{"), css.index(".own-rule"))
        self.assertIn(".own-gradient", css)
        self.assertNotIn(".own-gradient", flat)
        self.assertNotIn(".own-rule", theme_css(settings))

    def test_other_settings_give_another_fingerprint(self):
        versions = {theme_version(settings)}
        for change in (
            {"THEME_GRADIENT": False},
            {"THEME_COLOR_SCHEME": "dark"},
            {"THEME_SCSS": "own"},
            {"THEME_PAGE_BG": "#eeeeee"},
        ):
            with override_settings(**change):
                versions.add(theme_version(settings))

        self.assertEqual(len(versions), 5)

    def test_scss_that_does_not_compile_leaves_the_base_colours(self):
        with override_settings(THEME_SCSS="broken"):
            with self.assertLogs("oldp.utils.theme", "ERROR") as logs:
                css = theme_css(settings)
            errors = [m for m in run_checks() if m.id.startswith("oldp.theme.E")]

        self.assertEqual(css, plain_css(settings))
        self.assertIn("theme_scss_failed", logs.output[0])
        self.assertEqual(len(errors), 1)
        self.assertIn("does not compile", errors[0].msg)
        self.assertIn("no-such-variable", errors[0].msg)


def theme_css_without_spaces(root: dict) -> str:
    """The values of a rule's properties as one string."""
    return "".join(root.values())


@override_settings(**theme_overrides())
class ThemeCheckTests(SimpleTestCase):
    def _theme_errors(self):
        return [m for m in run_checks() if m.id.startswith("oldp.theme.E")]

    def test_a_missing_compiler_is_a_warning_in_replica_mode_only(self):
        def warnings():
            return [m for m in run_checks() if m.id == "oldp.theme.W001"]

        with override_settings(THEME_SASS_COMMAND="no-such-sass-binary"):
            in_replica = warnings()
            with override_settings(REPLICA_MODE=False):
                elsewhere = warnings()

        self.assertEqual(len(in_replica), 1)
        self.assertIn("base colours only", in_replica[0].msg)
        self.assertEqual(elsewhere, [])

    def test_invalid_colour_scheme_is_reported(self):
        with override_settings(THEME_COLOR_SCHEME="sepia"):
            errors = self._theme_errors()

        self.assertEqual(len(errors), 1)
        self.assertIn(
            "THEME_COLOR_SCHEME must be one of light, dark, auto", errors[0].msg
        )

    def test_scss_file_must_exist_and_have_a_plain_name(self):
        for value, message in (
            ("none", "THEME_DIR/scss has no none.scss"),
            ("../own", "must name an SCSS file below THEME_DIR/scss"),
            ("own.scss", "must name an SCSS file below THEME_DIR/scss"),
            ('own"; @import "x', "must name an SCSS file below THEME_DIR/scss"),
        ):
            with self.subTest(value=value):
                with override_settings(THEME_SCSS=value):
                    errors = self._theme_errors()
                self.assertEqual(len(errors), 1)
                self.assertIn(message, errors[0].msg)

    def test_valid_theme_passes(self):
        self.assertEqual(self._theme_errors(), [])

    def test_invalid_colours_are_reported(self):
        for value in ("red", "#12", "#12345", "1f4e79", "#1f4e7g", "", None):
            with self.subTest(value=value):
                with override_settings(THEME_ACCENT_COLOR=value):
                    errors = self._theme_errors()
                self.assertEqual(len(errors), 1)
                self.assertIn("THEME_ACCENT_COLOR must be a hex colour", errors[0].msg)

    def test_short_and_alpha_colours_are_accepted(self):
        with override_settings(THEME_PRIMARY_COLOR="#abc", THEME_HEADER_BG="#11223344"):
            self.assertEqual(self._theme_errors(), [])

    def test_missing_files_are_reported(self):
        with override_settings(THEME_LOGO="second/none.svg", THEME_FAVICON="x.ico"):
            errors = self._theme_errors()

        self.assertEqual(len(errors), 2)
        self.assertIn(
            "THEME_LOGO names the static file 'second/none.svg'", errors[0].msg
        )
        self.assertIn("THEME_FAVICON", errors[1].msg)

    def test_paths_that_are_no_static_paths_are_reported(self):
        for value in ("../logo.svg", "/etc/passwd", 'a"onerror="x', "https://x/y.svg"):
            with self.subTest(value=value):
                with override_settings(THEME_LOGO=value):
                    errors = self._theme_errors()
                self.assertEqual(len(errors), 1)
                self.assertIn("must be the path of a static file", errors[0].msg)

    def test_missing_theme_directory_is_reported(self):
        with override_settings(THEME_DIR="/no/such/theme"):
            errors = self._theme_errors()

        self.assertEqual(len(errors), 1)
        self.assertIn("THEME_DIR", errors[0].msg)


@override_settings(**theme_overrides())
class ThemedMailTests(TestCase):
    def setUp(self):
        cache.clear()
        # The site row is written by migrate from SITE_TITLE and SITE_URL.
        from django.contrib.sites.models import Site

        from oldp.apps.accounts.signals import name_site_of_replica

        name_site_of_replica(sender=apps.get_app_config("sites"))
        self.addCleanup(Site.objects.clear_cache)

    def _check(self, message):
        self.assertEqual(message.from_email, SENDER)
        text = f"{message.subject}\n{message.body}"
        self.assertIn(TITLE, text)
        self.assertIn(SITE.split("//")[1], text)
        assert_own_name_only(self, text, message.subject)

    def test_invitation(self):
        user = replica_users.create_user("new@second.example")

        replica_users.send_invitation(user)

        self.assertEqual(len(mail.outbox), 1)
        self._check(mail.outbox[0])

    def test_password_reset(self):
        get_user_model().objects.create_user(
            "reader", "reader@second.example", "a-long-password-1"
        )

        response = Client().post(
            "/accounts/password/reset/", {"email": "reader@second.example"}
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        self._check(mail.outbox[0])


@override_settings(**theme_overrides())
class ThemedApiAndMcpTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(
            "reader", "reader@second.example", "a-long-password-1"
        )
        cls.token = APIToken.objects.create(user=cls.user, name="test")
        # So that the version endpoint answers this user too.
        replica_users.grant(cls.user, "version")

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}")
        # The server is named at start; do here what start does.
        server = global_mcp_server._lowlevel_server
        self.addCleanup(setattr, server, "name", server.name)
        self.addCleanup(setattr, server, "instructions", server.instructions)
        apply_server_identity()

    def _mcp(self, method, params=None):
        payload = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            payload["params"] = params
        response = self.client.post(
            "/mcp",
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_ACCEPT="application/json, text/event-stream",
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        return response

    def test_api_documentation(self):
        schema = self.client.get("/api/schema.json").json()

        self.assertEqual(schema["info"]["title"], f"{TITLE} API")
        self.assertIn(f"With the {TITLE} API", schema["info"]["description"])
        self.assertIn(SITE, schema["info"]["description"])
        self.assertEqual(schema["info"]["termsOfService"], SITE)
        self.assertEqual(schema["info"]["contact"], {"email": EMAIL})
        assert_own_name_only(self, json.dumps(schema), "schema")
        self.assertNotIn("/mcp", schema["paths"])

    def test_api_documentation_pages(self):
        for url in ("/api/schema/", "/api/docs/"):
            html = self.client.get(url).content.decode()
            with self.subTest(url=url):
                self.assertIn(f"{TITLE} API", html)
                assert_own_name_only(self, html, url)

    def test_mcp_handshake(self):
        result = self._mcp(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1.0"},
            },
        ).json()["result"]

        self.assertEqual(result["serverInfo"]["name"], "second-name-law")
        self.assertIn("German legal data", result["instructions"])
        assert_own_name_only(self, json.dumps(result), "initialize")

    def test_mcp_tool_list(self):
        tools = self._mcp("tools/list").json()["result"]["tools"]

        # Tools are taken off the server at start (MCP_DISABLED_TOOLS); the
        # server of this test run was started with the default settings.
        offered = [t for t in tools if t["name"] not in settings.MCP_DISABLED_TOOLS]
        self.assertIn("search_cases", [tool["name"] for tool in offered])
        self.assertLess(len(offered), len(tools))
        for tool in offered:
            assert_own_name_only(self, json.dumps(tool), tool["name"])

    def test_mcp_tools_that_describe_the_server(self):
        for tool in ("get_platform_info", "get_server_instructions", "whoami"):
            text = self._mcp(
                "tools/call", {"name": tool, "arguments": {}}
            ).content.decode()
            with self.subTest(tool=tool):
                assert_own_name_only(self, text, tool)
        info = self._mcp(
            "tools/call", {"name": "get_platform_info", "arguments": {}}
        ).json()["result"]
        self.assertIn(TITLE, json.dumps(info))
        self.assertIn(SITE, json.dumps(info))

    def test_api_answers_that_describe_the_server(self):
        for url in ("/api/", "/api/whoami/", "/api/version/"):
            response = self.client.get(url)
            with self.subTest(url=url):
                self.assertEqual(response.status_code, 200)
                assert_own_name_only(self, response.content.decode(), url)

    def test_refusals(self):
        anonymous = APIClient()
        answers = {
            "api": anonymous.get("/api/cases/"),
            "mcp": anonymous.post("/mcp", data="{}", content_type="application/json"),
            "write": self.client.post("/api/cases/", {}),
        }
        for name, response in answers.items():
            with self.subTest(answer=name):
                self.assertIn(response.status_code, (401, 403, 405))
                headers = "\n".join(f"{k}: {v}" for k, v in response.items())
                assert_own_name_only(self, headers + response.content.decode(), name)


class ServerNameTests(SimpleTestCase):
    def test_default_server_keeps_its_names(self):
        self.assertEqual(server_name(), "oldp")
        self.assertEqual(platform_name(), "Open Legal Data Platform (OLDP)")

    @override_settings(
        MCP_SERVER_NAME="", MCP_PLATFORM_NAME="", SITE_TITLE="Ä Law & Data"
    )
    def test_names_are_made_from_the_title(self):
        self.assertEqual(server_name(), "a-law-data")
        self.assertEqual(platform_name(), "Ä Law & Data")

    @override_settings(MCP_SERVER_NAME="law-api", MCP_PLATFORM_NAME="Law API")
    def test_explicit_names_win(self):
        self.assertEqual(server_name(), "law-api")
        self.assertEqual(platform_name(), "Law API")

    @override_settings(MCP_SERVER_NAME="", SITE_TITLE="§§§")
    def test_a_title_without_letters_still_gives_a_name(self):
        self.assertEqual(server_name(), "mcp-server")


class DefaultServerIsUnchangedTests(TestCase):
    """What the website serves does not change with the theme settings."""

    def test_api_documentation_keeps_its_texts(self):
        from oldp.api import api_info

        info = api_info()

        self.assertEqual(info["title"], "Open Legal Data API")
        self.assertEqual(
            info["description"],
            "With the Open Legal Data API you can access various data from the "
            "legal domain, e.g. law text or case files. The data may be used for "
            "semantic analysis or to create statistics. For more information "
            "visit our website. https://openlegaldata.io/",
        )
        self.assertEqual(info["termsOfService"], "https://openlegaldata.io/")
        self.assertEqual(info["contact"]["email"], "hello@openlegaldata.io")

    def test_mcp_server_keeps_its_name_and_instructions(self):
        config = settings.DJANGO_MCP_GLOBAL_SERVER_CONFIG

        self.assertEqual(global_mcp_server._lowlevel_server.name, "oldp")
        self.assertTrue(
            config["instructions"].startswith(
                "Open Legal Data Platform (OLDP) - German legal data including "
                "court decisions and legislation with cross-references.\n"
                "Start with get_platform_info"
            )
        )

    def test_website_layout_does_not_link_the_theme(self):
        html = Client().get("/accounts/login/").content.decode()

        self.assertNotIn("theme.css", html)
        self.assertNotIn("replica", html)
