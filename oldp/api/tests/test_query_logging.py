"""With ``LOG_QUERY_TEXT`` off, nothing a user asks for reaches the logs.

End-to-end: API searches and MCP tool calls are sent with a marker string
in every free-text argument, while a handler on the root logger records
everything that any logger emits, formatted the way the configured log
handlers format it. The marker must not turn up, neither when the request
succeeds nor when the search backend or a tool fails with an error that
quotes the query.

The same requests are run once with the default setting, to show that the
recording would have caught the marker.
"""

import contextlib
import io
import json
import logging
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from elasticsearch.exceptions import RequestError
from rest_framework.test import APIClient

from oldp.apps.accounts.models import APIToken
from oldp.utils.log_privacy import LogFormatter
from oldp.utils.replica_testing import replica_overrides

MARKER = "zzqueryzz"
BACKEND = "oldp.apps.search.mock_backend.MockElasticsearchBackend.search"
STATIC = {
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}
}


def backend_rejection():
    """Return the error Elasticsearch raises for a query it cannot parse.

    Its message quotes the query, as the real one does.
    """
    reason = f"Failed to parse query [{MARKER}]"
    error = RequestError(
        400,
        "search_phase_execution_exception",
        {
            "error": {
                "root_cause": [{"type": "query_shard_exception", "reason": reason}]
            }
        },
    )
    assert MARKER in str(error)
    return error


@contextlib.contextmanager
def record_all_logs():
    """Record what every logger emits, at every level, as the handlers format it.

    Yields:
        A callable that returns the text recorded so far.
    """
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(LogFormatter("%(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    loggers = [root] + [
        logger
        for logger in logging.Logger.manager.loggerDict.values()
        if isinstance(logger, logging.Logger)
    ]
    before = [(logger, logger.level, logger.propagate) for logger in loggers]
    disabled = logging.root.manager.disable
    logging.disable(logging.NOTSET)
    for logger in loggers:
        logger.setLevel(logging.NOTSET)
        logger.propagate = True
    root.setLevel(logging.DEBUG)
    root.addHandler(handler)
    try:
        yield stream.getvalue
    finally:
        root.removeHandler(handler)
        for logger, level, propagate in before:
            logger.setLevel(level)
            logger.propagate = propagate
        logging.disable(disabled)


class RequestsMixin:
    """Requests that carry the marker, sent by a signed-in user."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(
            "reader", "reader@example.org", "a-long-password-1"
        )
        cls.token = APIToken.objects.create(user=cls.user, name="test")

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.client.raise_request_exception = False
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}")

    def api_search(self, path="/api/cases/search/"):
        return self.client.get(path, {"text": MARKER, "court": MARKER})

    def mcp(self, tool, **arguments):
        return self.client.post(
            "/mcp",
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool, "arguments": arguments},
                }
            ),
            content_type="application/json",
            HTTP_ACCEPT="application/json, text/event-stream",
        )

    def assertToolRan(self, response):  # noqa: N802 (unittest naming)
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertIn("result", response.json())


class QueryTextStaysOutOfTheLogs(RequestsMixin):
    """The checks; the subclasses choose the settings."""

    def test_api_searches(self):
        with record_all_logs() as recorded:
            for path in ("/api/cases/search/", "/api/laws/search/"):
                response = self.api_search(path)
                self.assertEqual(response.status_code, 200, path)

        self.assertNotIn(MARKER, recorded())

    def test_api_search_when_the_backend_rejects_the_query(self):
        error = backend_rejection()
        with mock.patch(BACKEND, side_effect=error), record_all_logs() as recorded:
            response = self.api_search()

        self.assertEqual(response.status_code, 503)
        self.assertNotIn(MARKER, recorded())
        self.assertIn("/api/cases/search/", recorded())  # the failure is logged

    @override_settings(ADMINS=[("Ops", "ops@example.org")])
    def test_api_search_that_crashes(self):
        error = ValueError(f"unexpected character in {MARKER}")
        with mock.patch(BACKEND, side_effect=error), record_all_logs() as recorded:
            response = self.api_search()

        self.assertEqual(response.status_code, 500)
        self.assertNotIn(MARKER, recorded())
        # The traceback is there, without the message of the exception.
        self.assertIn("Internal Server Error: /api/cases/search/", recorded())
        self.assertIn("ValueError", recorded())
        self.assertIn("Traceback", recorded())
        for message in mail.outbox:
            self.assertNotIn(MARKER, message.subject + message.body)

    def test_mcp_tool_calls(self):
        calls = [
            ("search_cases", {"query": MARKER, "court_code": MARKER}),
            ("search_laws", {"query": MARKER, "book_code": MARKER}),
            ("search_legal", {"query": MARKER}),
            ("get_case", {"slug": MARKER}),
            ("get_law_section", {"book_code": MARKER, "section": MARKER}),
            ("validate_citation", {"citation": f"§ 1 {MARKER}"}),
            ("list_courts", {"search": MARKER}),
        ]
        with record_all_logs() as recorded:
            for tool, arguments in calls:
                self.assertToolRan(self.mcp(tool, **arguments))

        text = recorded()
        self.assertNotIn(MARKER, text)
        for tool, _ in calls:
            # Each call is still recorded: tool, caller, duration, result size.
            self.assertIn(f"mcp_tool_start tool={tool} auth=user:", text)
            self.assertRegex(text, rf"mcp_tool_end tool={tool} auth=\S+ duration_ms=")

    def test_mcp_search_when_the_backend_rejects_the_query(self):
        error = backend_rejection()
        with mock.patch(BACKEND, side_effect=error), record_all_logs() as recorded:
            for tool in ("search_cases", "search_laws", "search_legal"):
                self.assertToolRan(self.mcp(tool, query=MARKER))

        self.assertNotIn(MARKER, recorded())
        self.assertIn("mcp_tool_search_failed tool=search_cases", recorded())
        self.assertIn("error=RequestError", recorded())

    def test_mcp_tool_that_crashes(self):
        error = RuntimeError(f"cannot handle {MARKER}")
        target = "oldp.apps.courts.mcp.Court.objects"
        with mock.patch(target) as objects, record_all_logs() as recorded:
            objects.filter.side_effect = error
            response = self.mcp("list_courts", search=MARKER)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["result"]["isError"])
        text = recorded()
        self.assertNotIn(MARKER, text)
        self.assertIn("mcp_tool_error tool=list_courts", text)
        self.assertIn("RuntimeError", text)

    def test_mcp_message_that_is_rejected(self):
        with record_all_logs() as recorded:
            response = self.client.post(
                "/mcp",
                data=json.dumps({"jsonrpc": "2.0", "id": 1, MARKER: MARKER}),
                content_type="application/json",
                HTTP_ACCEPT="application/json, text/event-stream",
            )

        self.assertGreaterEqual(response.status_code, 400)
        self.assertNotIn(MARKER, recorded())
        self.assertIn("mcp_request_rejected", recorded())


@override_settings(LOG_QUERY_TEXT=False, STORAGES=STATIC)
class OpenServerTests(QueryTextStaysOutOfTheLogs, TestCase):
    """A server of the default kind with the switch off."""


@override_settings(**replica_overrides(STORAGES=STATIC))
class ReplicaTests(QueryTextStaysOutOfTheLogs, TestCase):
    """A replica, where the switch is always off."""

    def test_switch_is_off(self):
        from django.conf import settings

        self.assertFalse(settings.LOG_QUERY_TEXT)
        self.assertEqual(
            settings.DEFAULT_EXCEPTION_REPORTER,
            "oldp.utils.log_privacy.RequestFreeExceptionReporter",
        )


@override_settings(STORAGES=STATIC)
class DefaultLoggingTests(RequestsMixin, TestCase):
    """The default: the same recording does contain the marker."""

    def test_mcp_tool_arguments_are_logged(self):
        with record_all_logs() as recorded:
            self.assertToolRan(self.mcp("search_cases", query=MARKER))

        self.assertIn(f"query='{MARKER}'", recorded())

    def test_backend_errors_are_logged_with_their_message(self):
        error = backend_rejection()
        with mock.patch(BACKEND, side_effect=error), record_all_logs() as recorded:
            self.assertToolRan(self.mcp("search_cases", query=MARKER))

        self.assertIn(f"Failed to parse query [{MARKER}]", recorded())

    def test_crash_is_logged_with_its_message(self):
        error = ValueError(f"unexpected character in {MARKER}")
        with mock.patch(BACKEND, side_effect=error), record_all_logs() as recorded:
            response = self.api_search()

        self.assertEqual(response.status_code, 500)
        self.assertIn(f"unexpected character in {MARKER}", recorded())
