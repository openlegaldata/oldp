"""``DJANGO_DB_CONN_MAX_AGE`` turns on persistent database connections."""

import os
from unittest import mock

from django.test import SimpleTestCase

from oldp.settings import BaseConfiguration

ENV_VARS = ("DJANGO_DB_CONN_MAX_AGE", "DATABASE_URL")


def _database(env):
    """Default database settings of a fresh configuration class under ``env``."""
    clean = {k: v for k, v in os.environ.items() if k not in ENV_VARS}
    with mock.patch.dict(os.environ, {**clean, **env}, clear=True):

        class Config(BaseConfiguration):
            _DYNAMIC_SETTINGS_APPLIED = False

        Config.setup()
    return Config.DATABASES["default"]


class DbConnMaxAgeSettingTest(SimpleTestCase):
    def test_default_keeps_a_connection_per_request(self):
        database = _database({})

        self.assertEqual(database.get("CONN_MAX_AGE", 0), 0)
        self.assertFalse(database.get("CONN_HEALTH_CHECKS", False))

    def test_env_var_sets_lifetime_and_health_checks(self):
        database = _database({"DJANGO_DB_CONN_MAX_AGE": "60"})

        self.assertEqual(database["CONN_MAX_AGE"], 60)
        self.assertIs(database["CONN_HEALTH_CHECKS"], True)

    def test_applies_to_mysql_and_keeps_its_options(self):
        database = _database(
            {
                "DJANGO_DB_CONN_MAX_AGE": "30",
                "DATABASE_URL": "mysql://user:pass@db.example/oldp",
            }
        )

        self.assertEqual(database["ENGINE"], "django.db.backends.mysql")
        self.assertEqual(database["CONN_MAX_AGE"], 30)
        self.assertIs(database["CONN_HEALTH_CHECKS"], True)
        self.assertEqual(database["OPTIONS"]["charset"], "utf8mb4")
        self.assertEqual(database["OPTIONS"]["sql_mode"], "traditional")

    def test_zero_is_off(self):
        database = _database({"DJANGO_DB_CONN_MAX_AGE": "0"})

        self.assertEqual(database.get("CONN_MAX_AGE", 0), 0)
