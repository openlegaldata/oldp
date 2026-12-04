"""The REST API throttle rates are settings that can be set via env vars."""

import os
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase

from oldp.settings import BaseConfiguration

RATE_ENV_VARS = (
    "DJANGO_API_NUM_PROXIES",
    "DJANGO_API_ANON_RATE",
    "DJANGO_API_USER_RATE",
    "DJANGO_API_ENRICHED_RATE",
)


def _configured(env):
    """Set up a fresh configuration class under ``env``; return its DRF settings."""
    clean = {k: v for k, v in os.environ.items() if k not in RATE_ENV_VARS}
    with mock.patch.dict(os.environ, {**clean, **env}, clear=True):

        class Config(BaseConfiguration):
            _DYNAMIC_SETTINGS_APPLIED = False

        Config.setup()
    return Config.REST_FRAMEWORK


def _configured_rates(env):
    """Throttle rates of a fresh configuration class set up under ``env``."""
    return _configured(env)["DEFAULT_THROTTLE_RATES"]


class ApiRateSettingsTest(SimpleTestCase):
    def test_active_settings_expose_the_rates_to_drf(self):
        rates = settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]
        self.assertEqual(rates["anon"], settings.API_ANON_RATE)
        self.assertEqual(rates["user"], settings.API_USER_RATE)
        self.assertEqual(rates["enriched"], settings.API_ENRICHED_RATE)

    def test_defaults(self):
        self.assertEqual(
            _configured_rates({}),
            {"anon": "100/day", "user": "500/hour", "enriched": "1000/hour"},
        )

    def test_env_vars_override_the_defaults(self):
        rates = _configured_rates(
            {
                "DJANGO_API_ANON_RATE": "9/day",
                "DJANGO_API_USER_RATE": "7/min",
                "DJANGO_API_ENRICHED_RATE": "11/hour",
            }
        )
        self.assertEqual(
            rates, {"anon": "9/day", "user": "7/min", "enriched": "11/hour"}
        )

    def test_override_does_not_leak_into_the_base_configuration(self):
        _configured_rates({"DJANGO_API_USER_RATE": "7/min"})
        self.assertEqual(_configured_rates({})["user"], "500/hour")

    def test_malformed_rate_is_rejected_at_startup(self):
        for bad in ("500", "500/week", "many/hour", "5 000/hour"):
            with self.subTest(rate=bad), self.assertRaises(ValueError):
                _configured_rates({"DJANGO_API_USER_RATE": bad})


class NumProxiesSettingTest(SimpleTestCase):
    def test_unset_by_default(self):
        self.assertIsNone(_configured({})["NUM_PROXIES"])

    def test_env_var(self):
        self.assertEqual(_configured({"DJANGO_API_NUM_PROXIES": "1"})["NUM_PROXIES"], 1)


class McpAnonRateSettingTest(SimpleTestCase):
    """The per-IP and the shared anonymous MCP rate are separate settings."""

    NAMES = ("DJANGO_MCP_ANON_RATE", "DJANGO_MCP_TRUSTED_ANON_RATE")

    def _config(self, env):
        clean = {k: v for k, v in os.environ.items() if k not in self.NAMES}
        with mock.patch.dict(os.environ, {**clean, **env}, clear=True):

            class Config(BaseConfiguration):
                _DYNAMIC_SETTINGS_APPLIED = False

            Config.setup()
        return Config

    def test_defaults(self):
        config = self._config({})
        self.assertEqual(config.MCP_ANON_RATE, "500/hour")
        self.assertEqual(config.MCP_TRUSTED_ANON_RATE, "500/hour")

    def test_env_vars_are_independent(self):
        config = self._config(
            {
                "DJANGO_MCP_ANON_RATE": "200/hour",
                "DJANGO_MCP_TRUSTED_ANON_RATE": "3000/hour",
            }
        )
        self.assertEqual(config.MCP_ANON_RATE, "200/hour")
        self.assertEqual(config.MCP_TRUSTED_ANON_RATE, "3000/hour")

    def test_old_env_var_name_is_ignored(self):
        config = self._config({"DJANGO_MCP_ANTHROPIC_ANON_RATE": "9/hour"})
        self.assertEqual(config.MCP_TRUSTED_ANON_RATE, "500/hour")

    def test_malformed_rate_is_rejected_at_startup(self):
        for name in self.NAMES:
            with self.subTest(name=name), self.assertRaises(ValueError):
                self._config({name: "200/week"})
