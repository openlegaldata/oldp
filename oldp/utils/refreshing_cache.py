"""Cache for values that are slow to build and may be a little out of date.

``cache.get`` / ``cache.set`` with a timeout has two problems for a value that
takes seconds to build (aggregate counts over the whole database):

* When the entry expires, the next request builds it and pays the full time.
  If that is longer than the request budget, the caller gets a gateway
  timeout although a perfectly usable value existed a second ago.
* Requests that arrive while it is being built each build it again.

:func:`get_or_refresh` keeps the value past its lifetime and marks it as
stale instead. A stale value is returned at once, and one background thread
builds the new one. Only when there is no value at all (first call after a
deploy with an empty cache) a request builds it, and requests that arrive
meanwhile wait for that result instead of building their own.
"""

import logging
import threading
import time

from django.core.cache import cache
from django.db import connections

logger = logging.getLogger(__name__)

#: How long a stale value is kept for serving while a refresh is due.
KEEP_STALE_SECONDS = 7 * 24 * 3600
#: Upper bound for one build; the lock frees itself after this time.
LOCK_SECONDS = 120
#: How long a request waits for a build that another request has started.
WAIT_SECONDS = 6.0
_POLL_SECONDS = 0.1


def _lock_key(key: str) -> str:
    return f"{key}:refreshing"


def _store(key: str, ttl: int, value):
    cache.set(
        key,
        {"value": value, "fresh_until": time.time() + ttl},
        ttl + KEEP_STALE_SECONDS,
    )


def _refresh(key: str, ttl: int, build) -> None:
    """Build and store the value, then free the lock (runs in a thread)."""
    try:
        _store(key, ttl, build())
    except Exception:
        logger.exception("refreshing_cache: refresh of %s failed", key)
    finally:
        cache.delete(_lock_key(key))
        # The thread got its own database connections; return them.
        connections.close_all()


def _spawn(key: str, ttl: int, build) -> None:
    """Start the background refresh. Separate so that tests can replace it."""
    threading.Thread(
        target=_refresh, args=(key, ttl, build), name=f"refresh-{key}", daemon=True
    ).start()


def get_or_refresh(key: str, ttl: int, build):
    """Return the cached value for ``key``, building it with ``build`` if needed.

    Args:
        key: Cache key.
        ttl: Seconds a value counts as fresh. Afterwards it is still served,
            and replaced in the background.
        build: Callable without arguments that returns the value. It may run
            in another thread, so it must not depend on the request.

    Returns:
        The value: fresh, stale (a refresh is then under way), or just built.
    """
    entry = cache.get(key)
    if entry is not None:
        if entry["fresh_until"] < time.time() and cache.add(
            _lock_key(key), 1, LOCK_SECONDS
        ):
            _spawn(key, ttl, build)
        return entry["value"]

    if not cache.add(_lock_key(key), 1, LOCK_SECONDS):
        # Another request is building it: wait for that result.
        deadline = time.monotonic() + WAIT_SECONDS
        while time.monotonic() < deadline:
            time.sleep(_POLL_SECONDS)
            entry = cache.get(key)
            if entry is not None:
                return entry["value"]
        return build()

    try:
        value = build()
        _store(key, ttl, value)
        return value
    finally:
        cache.delete(_lock_key(key))


def refresh_now(key: str, ttl: int, build):
    """Build and store the value at once (for a management command or a job)."""
    value = build()
    _store(key, ttl, value)
    return value
