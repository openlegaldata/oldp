"""Keep what users ask for out of the logs.

By default the application logs the arguments of MCP tool calls and, when a
search fails, the query that failed. That is what an operator needs to see
how the service is used and why something broke. A deployment whose users
expect their queries to stay unrecorded switches it off with
``LOG_QUERY_TEXT = False`` (docs/configuration.md, "Logging").

Three things follow the setting:

* Log statements that carry something a user typed use the helpers here::

      logger.warning(
          "Search failed (q=%r): %s", loggable(query), describe_exception(exc)
      )

  With the setting off they log a placeholder instead of the text, and the
  class of an exception instead of its message, because search backends and
  parsers quote the input in their errors.
* :class:`LogFormatter`, the formatter of the log handlers, then prints
  tracebacks without exception messages, for the same reason. That also
  covers tracebacks logged by libraries.
* :class:`RequestFreeExceptionReporter` then leaves exception messages out
  of error mails. (It always leaves out the request.)

A second setting, ``LOG_REQUESTS = False``, goes further: the application
log then has no line for a request that worked, and no line names who made
a request. :func:`requests_logged` and :func:`caller_for_log` are for the
statements that follow it.
"""

import logging
import traceback

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.views.debug import ExceptionReporter

HIDDEN = "<not logged>"


def query_text_logged() -> bool:
    """Whether log statements may contain text that a user sent."""
    try:
        return getattr(settings, "LOG_QUERY_TEXT", True)
    except ImproperlyConfigured:  # logging before the settings are loaded
        return True


def requests_logged() -> bool:
    """Whether the log has a line per request and may name the caller."""
    try:
        return getattr(settings, "LOG_REQUESTS", True)
    except ImproperlyConfigured:  # logging before the settings are loaded
        return True


def caller_for_log(caller) -> str:
    """Return who made a request, as a log statement may say it.

    Args:
        caller: What identifies the caller: ``user:12``, ``oauth:<client>``,
            a throttle key, or ``None``.

    Returns:
        ``caller`` itself where ``LOG_REQUESTS`` is on. Where it is off, the
        kind of caller only (``user``, ``oauth``, ``anon``), or a placeholder
        for anything else.
    """
    if requests_logged():
        return caller
    kind = str(caller).split(":", 1)[0] if caller is not None else ""
    return kind if kind in ("user", "oauth", "anon") else HIDDEN


def loggable(value):
    """Return ``value`` for a log statement, or a placeholder if it is hidden."""
    return value if query_text_logged() else HIDDEN


def describe_exception(exc: BaseException) -> str:
    """Return what to log about an exception that may quote a query.

    The message as it is, or only the class name when query text is hidden
    (or when the exception cannot be turned into text).
    """
    if query_text_logged():
        try:
            return str(exc)
        except Exception:  # a log statement must not fail the request
            pass
    return exc.__class__.__name__


def traceback_without_message(exc: BaseException) -> str:
    """Format an exception and its causes without their messages.

    Args:
        exc: The exception, with its traceback.

    Returns:
        For the exception and every exception it was raised from or while
        handling: the stack (files, lines, source code) and the class name.
        The outermost exception comes first.
    """
    parts = []
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        frames = "".join(traceback.format_tb(exc.__traceback__))
        parts.append(
            "Traceback (most recent call last):\n"
            f"{frames}{exc.__class__.__module__}.{exc.__class__.__qualname__}"
        )
        if exc.__cause__ is not None:
            exc = exc.__cause__
        elif not exc.__suppress_context__:
            exc = exc.__context__
        else:
            exc = None
    return "\n\nRaised from, or while handling:\n".join(parts)


class LogFormatter(logging.Formatter):
    """Log formatter that follows ``LOG_QUERY_TEXT`` for tracebacks."""

    def formatException(self, ei):  # noqa: N802 (name of the base class)
        """Format a traceback, without exception messages if they are hidden."""
        if query_text_logged() or ei[1] is None:
            return super().formatException(ei)
        return traceback_without_message(ei[1])

    def format(self, record):
        """Format a record; never reuse a traceback another handler cached."""
        if record.exc_info and not query_text_logged():
            # ``exc_text`` is cached on the record by the first formatter
            # that sees it, which may have been one that prints messages.
            record = logging.makeLogRecord(record.__dict__)
            record.exc_text = None
        return super().format(record)


class RequestFreeExceptionReporter(ExceptionReporter):
    """Error reports without the request that failed.

    Django's error mails to ``ADMINS`` list the URL parameters, form data,
    cookies and headers of the request. Set ``DEFAULT_EXCEPTION_REPORTER`` to
    this class and the mail keeps the traceback and drops all of that. Where
    ``LOG_QUERY_TEXT`` is off, exception messages are left out as well.
    """

    def __init__(self, request, *args, **kwargs):
        super().__init__(None, *args, **kwargs)

    def get_traceback_data(self):
        """Return the report's data, without exception messages if hidden."""
        data = super().get_traceback_data()
        if not query_text_logged():
            if data.get("exception_value"):
                data["exception_value"] = HIDDEN
            data.pop("exception_notes", None)
            data.pop("unicode_hint", None)
            data.pop("lastframe", None)
            for frame in data.get("frames", []):
                frame["vars"] = []
                if frame.get("exc_cause"):
                    frame["exc_cause"] = HIDDEN
        return data
