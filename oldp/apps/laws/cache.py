"""Cache invalidation for the law HTML pages.

The law views (index, book and section pages) are cached by
:func:`oldp.utils.cache_per_user.cache_per_role` under keys of the form::

    view_cache_<host>_<language>_<method>_<full path>_<role>

e.g. ``view_cache_de.openlegaldata.io_de_GET_/law/gg/1_anon``. The host and
language parts are not known when a model is saved, so stale entries are found
by scanning the cache for every cached law page and keeping the ones that
belong to the changed book. The scan needs the ``iter_keys`` method of the
django-redis backend; with other backends (``LocMemCache``, ``DummyCache``
in tests) invalidation is skipped and the entries expire with their TTL.
"""

import logging
import re

from django.core.cache import cache

logger = logging.getLogger(__name__)

#: Glob that matches every cached law page (and a few other keys whose query
#: string contains ``/law/``; those are filtered out by :func:`law_page_path`).
LAW_PAGE_KEY_GLOB = "view_cache_*_/law/*"

#: Keys per SCAN round trip. django-redis defaults to 10, which turns a scan
#: over a large cache into thousands of round trips.
SCAN_ITERSIZE = 5000

_KEY_RE = re.compile(r"^view_cache_.*?_[A-Z]+_(/law/.*)_(?:anon|auth|staff)$")
_INDEX_RE = re.compile(r"^/law/(?:(?:[-a-zA-Z0-9]|0-9)/)?(?:\?.*)?$")


def law_page_path(key: str) -> str | None:
    """Return the request path of a cached law page key.

    Args:
        key: Cache key as written by ``cache_per_role``.

    Returns:
        The full path (with query string) if ``key`` is a cached law page,
        otherwise ``None``.
    """
    match = _KEY_RE.match(key)
    return match.group(1) if match else None


def is_stale_law_page(key: str, book_slug: str, include_index: bool) -> bool:
    """Whether ``key`` caches a page that shows data of ``book_slug``.

    Args:
        key: Cache key as written by ``cache_per_role``.
        book_slug: Slug of the changed law book.
        include_index: Also match the law index pages (``/law/``,
            ``/law/<char>/`` and their ``?page=`` variants), which list the
            latest revision of every book.

    Returns:
        ``True`` if the cached page must be dropped.
    """
    path = law_page_path(key)
    if path is None:
        return False
    if path.startswith(f"/law/{book_slug}/"):
        return True
    return include_index and bool(_INDEX_RE.match(path))


def invalidate_law_pages(book_slug: str, include_index: bool = False) -> int:
    """Drop the cached book page and section pages of ``book_slug``.

    All revisions of a book share its slug, so this covers every revision
    (``?revision_date=`` variants included).

    Args:
        book_slug: Slug of the changed law book.
        include_index: Also drop the cached law index pages.

    Returns:
        Number of deleted cache entries (``0`` if the backend cannot scan).
    """
    if not hasattr(cache, "iter_keys"):
        return 0

    keys = [
        key
        for key in cache.iter_keys(LAW_PAGE_KEY_GLOB, itersize=SCAN_ITERSIZE)
        if is_stale_law_page(key, book_slug, include_index)
    ]
    if keys:
        cache.delete_many(keys)
    logger.debug("Dropped %d cached law page(s) for book %s", len(keys), book_slug)
    return len(keys)
