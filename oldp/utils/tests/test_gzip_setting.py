"""``DJANGO_GZIP_ENABLED`` takes ``GZipMiddleware`` out of the middleware."""

import os
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase, TestCase, modify_settings

from oldp.settings import GZIP_MIDDLEWARE, BaseConfiguration


def _middleware(env):
    """``MIDDLEWARE`` of a fresh configuration class set up under ``env``."""
    clean = {k: v for k, v in os.environ.items() if k != "DJANGO_GZIP_ENABLED"}
    with mock.patch.dict(os.environ, {**clean, **env}, clear=True):

        class Config(BaseConfiguration):
            _DYNAMIC_SETTINGS_APPLIED = False

        Config.setup()
    return Config.MIDDLEWARE


class GzipSettingTest(SimpleTestCase):
    def test_on_by_default(self):
        self.assertIn(GZIP_MIDDLEWARE, _middleware({}))

    def test_off_removes_only_the_gzip_middleware(self):
        on = _middleware({"DJANGO_GZIP_ENABLED": "True"})
        off = _middleware({"DJANGO_GZIP_ENABLED": "False"})

        self.assertNotIn(GZIP_MIDDLEWARE, off)
        self.assertEqual(off, [name for name in on if name != GZIP_MIDDLEWARE])

    def test_off_does_not_change_the_base_class(self):
        _middleware({"DJANGO_GZIP_ENABLED": "False"})

        self.assertIn(GZIP_MIDDLEWARE, BaseConfiguration.MIDDLEWARE)


class GzipResponseTest(TestCase):
    """What a client that accepts gzip gets with the middleware in and out."""

    def _get(self):
        return self.client.get("/", HTTP_ACCEPT_ENCODING="gzip")

    def test_compressed_with_the_middleware(self):
        self.assertIn(GZIP_MIDDLEWARE, settings.MIDDLEWARE)

        self.assertEqual(self._get().get("Content-Encoding"), "gzip")

    @modify_settings(MIDDLEWARE={"remove": GZIP_MIDDLEWARE})
    def test_plain_without_it(self):
        response = self._get()

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.get("Content-Encoding"))
        self.assertIn(b"<html", response.content)
