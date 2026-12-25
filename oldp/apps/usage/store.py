"""The counter store of the request counting (docs/usage.md).

Counting happens on every request, so it must not write to the database.
The counters live in Redis (``USAGE_REDIS_URL``), in a logical database of
their own that never evicts keys, and ``manage.py flush_usage`` moves them
to the database every few minutes. Without the setting the counters live in
the memory of the process: enough for tests and for a development server
with one process, not for a server with several workers.

Two kinds of keys:

* ``usage:pending``: a hash of the requests that are not in the database
  yet, one field per day, team, user and surface.
* ``usage:month:<team>:<YYYY-MM>``: the requests of a team in a month,
  flushed or not. The quota is checked against it.

A flush renames ``usage:pending`` to ``usage:batch:<id>`` in one step,
writes the batch to the database and deletes it. A batch that is still
there at the next flush is offered again under the same id.
"""

import threading
import uuid

from django.conf import settings

PENDING = "usage:pending"
BATCH_PREFIX = "usage:batch:"


class MemoryStore:
    """Counters in the memory of this process."""

    def __init__(self):
        self._lock = threading.Lock()
        self._values = {}
        self._hashes = {}

    def get_int(self, key):
        """Return the counter ``key``, or ``None`` if it does not exist."""
        with self._lock:
            return self._values.get(key)

    def seed(self, key, value, ttl):
        """Create the counter ``key`` with ``value`` unless it exists."""
        with self._lock:
            self._values.setdefault(key, int(value))

    def count(self, field, month_key=None, ttl=None):
        """Count one request: in the pending hash and, if given, the month."""
        with self._lock:
            pending = self._hashes.setdefault(PENDING, {})
            pending[field] = pending.get(field, 0) + 1
            if month_key is not None:
                self._values[month_key] = self._values.get(month_key, 0) + 1

    def pending(self):
        """Return the counts that are not in the database yet."""
        with self._lock:
            return _merge(self._hashes.values())

    def take_batches(self):
        """Return ``[(batch id, counts)]`` to write to the database."""
        with self._lock:
            if self._hashes.get(PENDING):
                name = BATCH_PREFIX + uuid.uuid4().hex
                self._hashes[name] = self._hashes.pop(PENDING)
            return sorted(
                (name[len(BATCH_PREFIX) :], dict(counts))
                for name, counts in self._hashes.items()
                if name.startswith(BATCH_PREFIX)
            )

    def drop_batch(self, batch_id):
        """Forget a batch that is in the database."""
        with self._lock:
            self._hashes.pop(BATCH_PREFIX + batch_id, None)

    def clear(self):
        """Forget everything (tests)."""
        with self._lock:
            self._values.clear()
            self._hashes.clear()


class RedisStore:
    """Counters in Redis."""

    def __init__(self, url):
        import redis

        self._redis = redis.Redis.from_url(
            url, decode_responses=True, socket_timeout=2, socket_connect_timeout=2
        )

    def get_int(self, key):
        """Return the counter ``key``, or ``None`` if it does not exist."""
        value = self._redis.get(key)
        return None if value is None else int(value)

    def seed(self, key, value, ttl):
        """Create the counter ``key`` with ``value`` unless it exists."""
        self._redis.set(key, int(value), nx=True, ex=ttl)

    def count(self, field, month_key=None, ttl=None):
        """Count one request: in the pending hash and, if given, the month."""
        pipeline = self._redis.pipeline(transaction=True)
        pipeline.hincrby(PENDING, field, 1)
        if month_key is not None:
            pipeline.incr(month_key)
            if ttl:
                pipeline.expire(month_key, ttl)
        pipeline.execute()

    def _batch_names(self):
        return sorted(self._redis.scan_iter(match=BATCH_PREFIX + "*", count=100))

    def pending(self):
        """Return the counts that are not in the database yet."""
        names = [PENDING, *self._batch_names()]
        return _merge(
            {field: int(count) for field, count in self._redis.hgetall(name).items()}
            for name in names
        )

    def take_batches(self):
        """Return ``[(batch id, counts)]`` to write to the database."""
        import redis

        try:
            # Atomic: a request counted while the flush runs lands in a new
            # pending hash, not in the batch being written.
            self._redis.rename(PENDING, BATCH_PREFIX + uuid.uuid4().hex)
        except redis.ResponseError:
            pass  # nothing counted since the last flush
        return [
            (
                name[len(BATCH_PREFIX) :],
                {
                    field: int(count)
                    for field, count in self._redis.hgetall(name).items()
                },
            )
            for name in self._batch_names()
        ]

    def drop_batch(self, batch_id):
        """Forget a batch that is in the database."""
        self._redis.delete(BATCH_PREFIX + batch_id)

    def clear(self):
        """Delete every key of the counting (tests)."""
        keys = list(self._redis.scan_iter(match="usage:*", count=100))
        if keys:
            self._redis.delete(*keys)


def _merge(hashes):
    merged = {}
    for counts in hashes:
        for field, count in counts.items():
            merged[field] = merged.get(field, 0) + count
    return merged


_stores = {}
_stores_lock = threading.Lock()


def get_store():
    """Return the store for the current ``USAGE_REDIS_URL``.

    One store per URL and process, so the Redis connection pool is shared
    and the memory store keeps its counters between requests.
    """
    url = getattr(settings, "USAGE_REDIS_URL", "") or ""
    with _stores_lock:
        if url not in _stores:
            _stores[url] = RedisStore(url) if url else MemoryStore()
        return _stores[url]
