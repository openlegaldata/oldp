"""Unit tests for the MCP monitoring/logging decorator."""

import logging
from types import SimpleNamespace

from django.test import TestCase, override_settings

from oldp.apps.mcp.monitoring import (
    _summarise_result,
    _summarise_value,
    get_auth_state,
    log_tool_call,
)


class AuthStateTests(TestCase):
    """Tests for get_auth_state()."""

    def test_anon_for_none_request(self):
        self.assertEqual(get_auth_state(None), "anon")

    def test_anon_for_empty_namespace(self):
        self.assertEqual(get_auth_state(SimpleNamespace()), "anon")

    def test_anon_for_unauthenticated_user(self):
        request = SimpleNamespace(
            user=SimpleNamespace(is_authenticated=False), auth=None
        )
        self.assertEqual(get_auth_state(request), "anon")

    def test_user_pk_for_authenticated_user(self):
        request = SimpleNamespace(
            user=SimpleNamespace(is_authenticated=True, pk=42), auth=None
        )
        self.assertEqual(get_auth_state(request), "user:42")

    def test_oauth_client_id_takes_precedence(self):
        """OAuth tokens carry a linked Application with client_id."""
        auth = SimpleNamespace(application=SimpleNamespace(client_id="abc-123"))
        request = SimpleNamespace(
            user=SimpleNamespace(is_authenticated=True, pk=42), auth=auth
        )
        self.assertEqual(get_auth_state(request), "oauth:abc-123")


class SummariseValueTests(TestCase):
    """Tests for argument value summarisation used in log output."""

    def test_none(self):
        self.assertEqual(_summarise_value(None), "None")

    def test_int(self):
        self.assertEqual(_summarise_value(7), "7")

    def test_short_string(self):
        self.assertEqual(_summarise_value("hello"), "'hello'")

    def test_long_string_truncated(self):
        long_str = "x" * 500
        result = _summarise_value(long_str)
        self.assertTrue(result.startswith("<str len=500>"))

    def test_list_summary(self):
        self.assertEqual(_summarise_value([1, 2, 3]), "<list len=3>")

    def test_dict_summary(self):
        self.assertEqual(_summarise_value({"a": 1, "b": 2}), "<dict keys=2>")


class SummariseResultTests(TestCase):
    """Tests for result summarisation used in log output."""

    def test_error_result(self):
        summary = _summarise_result({"error": "Case not found."})
        self.assertIn("error=", summary)

    def test_result_with_total_and_results(self):
        summary = _summarise_result({"total": 100, "results": [{"id": 1}, {"id": 2}]})
        self.assertIn("total=100", summary)
        self.assertIn("results=2", summary)

    def test_result_with_found(self):
        summary = _summarise_result({"found": True, "matches": []})
        self.assertIn("found=True", summary)

    def test_list_result(self):
        summary = _summarise_result([1, 2, 3, 4])
        self.assertEqual(summary, "list len=4")


class LogToolCallTests(TestCase):
    """Tests for the @log_tool_call decorator."""

    def setUp(self):
        self.logger_name = "oldp.mcp.tools"

    def _make_instance(self, request=None):
        """Build a minimal fake toolset instance with a ``request`` attr."""
        return SimpleNamespace(request=request)

    def test_returns_wrapped_result(self):
        @log_tool_call
        def my_tool(self, x: int) -> dict:
            return {"result": x * 2}

        instance = self._make_instance()
        with self.assertLogs(self.logger_name, level="INFO"):
            result = my_tool(instance, 21)

        self.assertEqual(result, {"result": 42})

    def test_logs_start_and_end(self):
        @log_tool_call
        def my_tool(self) -> dict:
            return {"ok": True}

        instance = self._make_instance()
        with self.assertLogs(self.logger_name, level="INFO") as cm:
            my_tool(instance)

        joined = "\n".join(cm.output)
        self.assertIn("mcp_tool_start", joined)
        self.assertIn("mcp_tool_end", joined)
        self.assertIn("tool=my_tool", joined)

    def test_logs_include_auth_state_anon(self):
        @log_tool_call
        def my_tool(self) -> dict:
            return {}

        instance = self._make_instance(request=None)
        with self.assertLogs(self.logger_name, level="INFO") as cm:
            my_tool(instance)
        self.assertTrue(any("auth=anon" in line for line in cm.output))

    def test_logs_include_auth_state_user(self):
        @log_tool_call
        def my_tool(self) -> dict:
            return {}

        request = SimpleNamespace(
            user=SimpleNamespace(is_authenticated=True, pk=7), auth=None
        )
        instance = self._make_instance(request=request)
        with self.assertLogs(self.logger_name, level="INFO") as cm:
            my_tool(instance)
        self.assertTrue(any("auth=user:7" in line for line in cm.output))

    def test_logs_duration(self):
        @log_tool_call
        def my_tool(self) -> dict:
            return {}

        instance = self._make_instance()
        with self.assertLogs(self.logger_name, level="INFO") as cm:
            my_tool(instance)
        self.assertTrue(any("duration_ms=" in line for line in cm.output))

    def test_logs_exception_and_reraises(self):
        class Boom(RuntimeError):
            pass

        @log_tool_call
        def bad_tool(self):
            raise Boom("kapow")

        instance = self._make_instance()
        with self.assertLogs(self.logger_name, level="ERROR") as cm:
            with self.assertRaises(Boom):
                bad_tool(instance)

        joined = "\n".join(cm.output)
        self.assertIn("mcp_tool_error", joined)
        self.assertIn("tool=bad_tool", joined)
        self.assertIn("Boom", joined)

    def test_logs_kwargs(self):
        @log_tool_call
        def my_tool(self, case_id: int = 0, slug: str = "") -> dict:
            return {}

        instance = self._make_instance()
        with self.assertLogs(self.logger_name, level="INFO") as cm:
            my_tool(instance, case_id=99, slug="abc")

        joined = "\n".join(cm.output)
        self.assertIn("case_id=99", joined)
        self.assertIn("slug='abc'", joined)

    def test_preserves_function_metadata(self):
        @log_tool_call
        def my_tool(self, x: int) -> dict:
            """My docstring."""
            return {"x": x}

        self.assertEqual(my_tool.__name__, "my_tool")
        self.assertIn("docstring", my_tool.__doc__)

    def test_logger_disabled_does_not_crash(self):
        """Decorator must still work when logging is disabled upstream."""
        root_logger = logging.getLogger(self.logger_name)
        previous_level = root_logger.level
        root_logger.setLevel(logging.CRITICAL)
        try:

            @log_tool_call
            def my_tool(self) -> dict:
                return {"ok": True}

            instance = self._make_instance()
            # Should not raise even without any handlers/output
            result = my_tool(instance)
            self.assertEqual(result, {"ok": True})
        finally:
            root_logger.setLevel(previous_level)

    def test_mocked_time_measures_duration(self):
        """Verify duration measurement by patching time.perf_counter."""
        import oldp.apps.mcp.monitoring as mon

        original = mon.time.perf_counter
        counter = [0.0]

        def fake_counter():
            counter[0] += 0.5  # 500ms per call
            return counter[0]

        mon.time.perf_counter = fake_counter
        try:

            @log_tool_call
            def my_tool(self) -> dict:
                return {}

            instance = self._make_instance()
            with self.assertLogs(self.logger_name, level="INFO") as cm:
                my_tool(instance)
            self.assertTrue(any("duration_ms=500.0" in line for line in cm.output))
        finally:
            mon.time.perf_counter = original


class ThrottleLoggingTests(TestCase):
    """Ensure throttle failures are logged."""

    def test_anon_throttle_logs_on_failure(self):
        from oldp.apps.mcp.throttles import MCPAnonThrottle

        throttle = MCPAnonThrottle()
        throttle.num_requests = 1
        throttle.duration = 60
        throttle.history = [1]
        throttle.now = 0.0
        throttle.key = "test"

        with self.assertLogs("oldp.mcp.throttle", level="WARNING") as cm:
            try:
                throttle.throttle_failure()
            except Exception:
                pass
        self.assertTrue(any("mcp_throttle_hit" in line for line in cm.output))

    def test_user_throttle_logs_on_failure(self):
        from oldp.apps.mcp.throttles import MCPUserThrottle

        throttle = MCPUserThrottle()
        throttle.num_requests = 1
        throttle.duration = 60
        throttle.history = [1]
        throttle.now = 0.0
        throttle.key = "test"

        with self.assertLogs("oldp.mcp.throttle", level="WARNING") as cm:
            try:
                throttle.throttle_failure()
            except Exception:
                pass
        self.assertTrue(any("mcp_throttle_hit" in line for line in cm.output))


@override_settings(LOG_QUERY_TEXT=False)
class LogToolCallWithoutQueryTextTests(TestCase):
    """``LOG_QUERY_TEXT`` off: who called which tool, not what was asked."""

    MARKER = "zzqueryzz"

    def _call(self, tool, *args, **kwargs):
        instance = SimpleNamespace(
            request=SimpleNamespace(
                user=SimpleNamespace(is_authenticated=True, pk=7), auth=None
            )
        )
        with self.assertLogs("oldp.mcp.tools", level="INFO") as cm:
            try:
                tool(instance, *args, **kwargs)
            except RuntimeError:
                pass
        return "\n".join(cm.output)

    def test_arguments_are_not_logged(self):
        @log_tool_call
        def search_cases(self, query: str, court: str = "", limit: int = 10) -> dict:
            return {"total": 3, "results": [1, 2, 3]}

        output = self._call(search_cases, self.MARKER, court=self.MARKER, limit=5)

        self.assertNotIn(self.MARKER, output)
        self.assertNotIn("limit=", output)
        self.assertIn("mcp_tool_start tool=search_cases auth=user:7", output)
        self.assertIn("args=<not logged>", output)
        self.assertIn("mcp_tool_end tool=search_cases auth=user:7", output)
        self.assertIn("duration_ms=", output)
        self.assertIn("total=3 results=3", output)

    def test_call_without_arguments_is_marked_as_such(self):
        @log_tool_call
        def whoami(self) -> dict:
            return {"ok": True}

        self.assertIn("args=-", self._call(whoami))

    def test_error_text_of_a_result_is_not_logged(self):
        marker = self.MARKER

        @log_tool_call
        def get_case(self, slug: str) -> dict:
            return {"error": f"No case with slug {marker}"}

        output = self._call(get_case, slug=self.MARKER)

        self.assertNotIn(self.MARKER, output)
        self.assertIn("result=error=yes", output)

    def test_exception_is_logged_without_its_message(self):
        marker = self.MARKER

        @log_tool_call
        def search_laws(self, query: str) -> dict:
            raise RuntimeError(f"cannot parse {marker}")

        output = self._call(search_laws, query=self.MARKER)

        self.assertNotIn(self.MARKER, output)
        self.assertIn("mcp_tool_error tool=search_laws auth=user:7", output)
        self.assertIn("error=RuntimeError", output)
        self.assertIn("in search_laws", output)  # the stack is kept

    @override_settings(LOG_QUERY_TEXT=True)
    def test_default_logs_arguments_and_messages(self):
        marker = self.MARKER

        @log_tool_call
        def search_laws(self, query: str) -> dict:
            raise RuntimeError(f"cannot parse {marker}")

        output = self._call(search_laws, query=self.MARKER)

        self.assertIn(f"args=query='{self.MARKER}'", output)
        self.assertIn(f"cannot parse {self.MARKER}", output)


@override_settings(LOG_REQUESTS=False)
class LogToolCallWithoutRequestLinesTests(TestCase):
    """``LOG_REQUESTS`` off: nothing per call, and nobody is named."""

    def _instance(self):
        return SimpleNamespace(
            request=SimpleNamespace(
                user=SimpleNamespace(is_authenticated=True, pk=7), auth=None
            )
        )

    def test_a_call_that_works_logs_nothing(self):
        @log_tool_call
        def my_tool(self, query: str = "") -> dict:
            return {"total": 3, "results": [1, 2, 3]}

        with self.assertNoLogs("oldp.mcp.tools", level="INFO"):
            result = my_tool(self._instance(), query="x")

        self.assertEqual(result["total"], 3)

    def test_a_call_that_fails_is_logged_without_the_caller(self):
        @log_tool_call
        def my_tool(self) -> dict:
            raise RuntimeError("boom")

        with self.assertLogs("oldp.mcp.tools", level="INFO") as cm:
            with self.assertRaises(RuntimeError):
                my_tool(self._instance())

        joined = "\n".join(cm.output)
        self.assertIn("mcp_tool_error tool=my_tool auth=user ", joined)
        self.assertNotIn("user:7", joined)
        self.assertNotIn("mcp_tool_start", joined)

    def test_a_rate_limit_hit_is_logged_without_the_caller(self):
        from oldp.apps.mcp.throttles import MCPAnonThrottle, MCPUserThrottle

        for throttle_class in (MCPAnonThrottle, MCPUserThrottle):
            throttle = throttle_class()
            throttle.num_requests = 1
            throttle.duration = 60
            throttle.history = [1]
            throttle.now = 0.0
            throttle.key = "throttle_user_7"
            with self.assertLogs("oldp.mcp.throttle", level="WARNING") as cm:
                try:
                    throttle.throttle_failure()
                except Exception:
                    pass
            joined = "\n".join(cm.output)
            self.assertIn("mcp_throttle_hit", joined)
            self.assertNotIn("throttle_user_7", joined)

    @override_settings(LOG_REQUESTS=True)
    def test_with_the_setting_on_the_caller_is_named(self):
        @log_tool_call
        def my_tool(self) -> dict:
            return {}

        with self.assertLogs("oldp.mcp.tools", level="INFO") as cm:
            my_tool(self._instance())

        self.assertIn("auth=user:7", "\n".join(cm.output))


@override_settings(MCP_TRUSTED_ANON_CIDRS=["160.79.104.0/21"])
class TrustedIPCachingTests(TestCase):
    """Verify that the trusted-range check is memoised for perf."""

    def test_lru_cache_reuses_results(self):
        from oldp.apps.mcp.throttles import _ip_in_cidrs, is_trusted_anon_ip

        # Clear cache first so we get a clean info snapshot
        _ip_in_cidrs.cache_clear()

        is_trusted_anon_ip("160.79.104.10")
        is_trusted_anon_ip("160.79.104.10")
        is_trusted_anon_ip("160.79.104.10")

        info = _ip_in_cidrs.cache_info()
        self.assertEqual(info.hits, 2)
        self.assertEqual(info.misses, 1)
