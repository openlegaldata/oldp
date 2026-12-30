"""``LOG_QUERY_TEXT``: helpers, log formatter and error mail reporter."""

import logging
import logging.config
import sys

from django.conf import settings
from django.core import mail
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.utils.log import AdminEmailHandler

from oldp.settings import BaseConfiguration, ReplicaSettings
from oldp.utils.log_privacy import (
    HIDDEN,
    LogFormatter,
    RequestFreeExceptionReporter,
    caller_for_log,
    describe_exception,
    loggable,
    query_text_logged,
    traceback_without_message,
)

MARKER = "zzqueryzz"
REPORTER = "oldp.utils.log_privacy.RequestFreeExceptionReporter"


def _raised(chained=False):
    """Return ``sys.exc_info()`` of an exception that quotes the marker."""
    try:
        try:
            raise KeyError(f"no entry for {MARKER}")
        except KeyError as exc:
            if chained:
                raise ValueError(f"cannot parse {MARKER}") from exc
            raise
    except Exception:
        return sys.exc_info()


class HelperTests(SimpleTestCase):
    def test_text_is_logged_by_default(self):
        self.assertTrue(settings.LOG_QUERY_TEXT)
        self.assertTrue(query_text_logged())
        self.assertEqual(loggable(MARKER), MARKER)
        self.assertEqual(describe_exception(ValueError(MARKER)), MARKER)

    @override_settings(LOG_QUERY_TEXT=False)
    def test_text_is_hidden_when_switched_off(self):
        self.assertFalse(query_text_logged())
        self.assertEqual(loggable(MARKER), HIDDEN)
        self.assertEqual(describe_exception(ValueError(MARKER)), "ValueError")

    def test_exception_without_usable_text_is_described_by_its_class(self):
        class Broken(Exception):
            def __str__(self):
                raise IndexError("no text")

        self.assertEqual(describe_exception(Broken()), "Broken")

    def test_traceback_without_message_keeps_stack_and_class(self):
        text = traceback_without_message(_raised()[1])

        self.assertNotIn(MARKER, text)
        self.assertIn("KeyError", text)
        self.assertIn("test_log_privacy.py", text)
        self.assertIn("in _raised", text)

    def test_traceback_without_message_covers_the_cause(self):
        text = traceback_without_message(_raised(chained=True)[1])

        self.assertNotIn(MARKER, text)
        self.assertIn("ValueError", text)
        self.assertIn("KeyError", text)
        self.assertLess(text.index("ValueError"), text.index("KeyError"))

    def test_traceback_without_message_survives_a_cycle(self):
        first, second = ValueError(MARKER), KeyError(MARKER)
        first.__context__, second.__context__ = second, first

        text = traceback_without_message(first)

        self.assertEqual(text.count("Traceback"), 2)


class LogFormatterTests(SimpleTestCase):
    def _record(self, exc_info):
        return logging.LogRecord(
            "oldp.test", logging.ERROR, __file__, 1, "tool failed", (), exc_info
        )

    def test_prints_the_message_by_default(self):
        text = LogFormatter("%(message)s").format(self._record(_raised()))

        self.assertIn("tool failed", text)
        self.assertIn(MARKER, text)

    @override_settings(LOG_QUERY_TEXT=False)
    def test_hides_exception_messages_when_switched_off(self):
        text = LogFormatter("%(message)s").format(self._record(_raised(chained=True)))

        self.assertIn("tool failed", text)
        self.assertIn("ValueError", text)
        self.assertIn("in _raised", text)
        self.assertNotIn(MARKER, text)

    @override_settings(LOG_QUERY_TEXT=False)
    def test_ignores_a_traceback_cached_by_another_formatter(self):
        record = self._record(_raised())
        logging.Formatter("%(message)s").format(record)  # caches exc_text
        self.assertIn(MARKER, record.exc_text)

        text = LogFormatter("%(message)s").format(record)

        self.assertNotIn(MARKER, text)
        self.assertIn("KeyError", text)

    @override_settings(LOG_QUERY_TEXT=False)
    def test_records_without_exception_are_unchanged(self):
        text = LogFormatter("%(levelname)s %(message)s").format(self._record(None))

        self.assertEqual(text, "ERROR tool failed")

    def test_handlers_of_the_base_configuration_use_the_formatter(self):
        config = BaseConfiguration.LOGGING

        self.assertEqual(
            config["formatters"]["console"]["class"],
            "oldp.utils.log_privacy.LogFormatter",
        )
        for name, handler in config["handlers"].items():
            self.assertEqual(handler["formatter"], "console", name)

    def test_configured_formatter_can_be_built(self):
        config = {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": BaseConfiguration.LOGGING["formatters"],
        }

        formatters = logging.config.DictConfigurator(config).configure_formatter(
            config["formatters"]["console"]
        )

        self.assertIsInstance(formatters, LogFormatter)
        self.assertIn("%(message)s", formatters._fmt)


@override_settings(ADMINS=[("Ops", "ops@example.org")])
class ErrorMailTests(SimpleTestCase):
    """What Django's error mail to ``ADMINS`` contains."""

    def _send(self):
        request = RequestFactory().get(
            "/api/cases/search/",
            {"text": MARKER},
            HTTP_COOKIE=f"sessionid={MARKER}",
            HTTP_X_CUSTOM=MARKER,
        )
        record = logging.LogRecord(
            "django.request",
            logging.ERROR,
            __file__,
            1,
            "Internal Server Error: %s",
            (request.path,),
            _raised(chained=True),
        )
        record.request = request
        record.status_code = 500
        AdminEmailHandler().emit(record)
        self.assertEqual(len(mail.outbox), 1)
        return mail.outbox[0]

    def test_default_mail_contains_the_request(self):
        message = self._send()

        self.assertIn(MARKER, message.body)
        self.assertIn("GET:", message.body)

    @override_settings(DEFAULT_EXCEPTION_REPORTER=REPORTER)
    def test_reporter_leaves_out_the_request(self):
        message = self._send()

        self.assertIn("Internal Server Error: /api/cases/search/", message.subject)
        self.assertIn("Request data not supplied", message.body)
        self.assertNotIn("COOKIES:", message.body)
        self.assertNotIn(f"sessionid = '{MARKER}'", message.body)
        self.assertNotIn("HTTP_X_CUSTOM", message.body)
        self.assertNotIn(f"text = '{MARKER}'", message.body)
        # The messages of the exceptions are still there.
        self.assertIn(f"cannot parse {MARKER}", message.body)

    @override_settings(DEFAULT_EXCEPTION_REPORTER=REPORTER, LOG_QUERY_TEXT=False)
    def test_reporter_leaves_out_exception_messages_too(self):
        message = self._send()

        self.assertNotIn(MARKER, message.subject)
        self.assertNotIn(MARKER, message.body)
        self.assertIn("ValueError", message.body)
        self.assertIn("in _raised", message.body)
        self.assertIn(HIDDEN, message.body)

    @override_settings(LOG_QUERY_TEXT=False)
    def test_html_report_has_no_messages_and_no_variables(self):
        exc_info = _raised(chained=True)
        request = RequestFactory().get("/", {"text": MARKER})

        html = RequestFreeExceptionReporter(request, *exc_info).get_traceback_html()

        self.assertNotIn(MARKER, html)


class CallerForLogTests(SimpleTestCase):
    def test_the_caller_is_named_by_default(self):
        self.assertEqual(caller_for_log("user:7"), "user:7")
        self.assertEqual(caller_for_log("throttle_user_7"), "throttle_user_7")

    @override_settings(LOG_REQUESTS=False)
    def test_only_the_kind_of_caller_is_left(self):
        self.assertEqual(caller_for_log("user:7"), "user")
        self.assertEqual(caller_for_log("oauth:abc123"), "oauth")
        self.assertEqual(caller_for_log("anon"), "anon")

    @override_settings(LOG_REQUESTS=False)
    def test_anything_else_is_hidden(self):
        self.assertEqual(caller_for_log("throttle_user_7"), HIDDEN)
        self.assertEqual(caller_for_log("203.0.113.9"), HIDDEN)
        self.assertEqual(caller_for_log(None), HIDDEN)


class ReplicaSettingsTests(SimpleTestCase):
    def test_request_lines_are_on_by_default_and_off_on_a_replica(self):
        self.assertIs(BaseConfiguration.LOG_REQUESTS.default, True)
        self.assertIs(ReplicaSettings.LOG_REQUESTS.default, False)

    def test_replica_records_no_query_text(self):
        self.assertIs(ReplicaSettings.LOG_QUERY_TEXT, False)
        self.assertEqual(ReplicaSettings.DEFAULT_EXCEPTION_REPORTER, REPORTER)

    def test_replica_handlers_use_the_formatter(self):
        formatter = ReplicaSettings.LOGGING["formatters"]["console"]

        self.assertEqual(formatter["class"], "oldp.utils.log_privacy.LogFormatter")
