"""Content pages in replica mode: for signed-in users, read-only, counted.

A replica serves its pages for cases, laws, courts and search to signed-in
users only (docs/replica.md). ``oldp.urls_replica`` routes each of them
through :func:`content_page`, which

- sends a visitor without a session to the login page,
- answers only ``GET`` and ``HEAD``,
- applies the same checks as the API to the request: a suspended team is
  refused, the hourly rate and the monthly quota of the team's plan hold
  for pages and API requests together, and the page view is counted
  (surface ``web``, docs/usage.md),
- marks the request so that nothing shared is cached for it
  (:func:`oldp.utils.cache_per_user.shared_cache_allowed`).

The last point has two reasons. A page carries the name of the signed-in
user, so a response cached for one user must not be served to another. And
a document that a new snapshot removes must be gone with the next request,
not when a cache entry runs out.
"""

from functools import wraps

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.views.decorators.http import require_safe
from rest_framework.exceptions import PermissionDenied

from oldp.api.exceptions import QuotaExceeded
from oldp.api.throttling import TokenUserRateThrottle
from oldp.apps.usage.models import UsageDaily


class _WebPage:
    """What the throttle is shown in place of an API view."""

    usage_surface = UsageDaily.WEB


def _refusal(request, status: int, message, wait=None):
    """Render the page that tells a user why a content page is not shown."""
    response = render(
        request,
        "replica/refused.html",
        {"message": message, "status": status, "wait": wait},
        status=status,
    )
    if wait is not None:
        response["Retry-After"] = str(int(wait) + 1)
    return response


def check_access(request):
    """Apply the API's checks to a page view and count it.

    Args:
        request: The request of a signed-in user.

    Returns:
        ``None`` if the page may be shown, else the response that refuses it:
        403 for a suspended team, 429 when the rate limit or the monthly
        quota is used up. A refused page view is not counted.
    """
    if not hasattr(request, "auth"):
        # The throttle looks for a token; a page view comes with a session.
        request.auth = None
    throttle = TokenUserRateThrottle()
    try:
        allowed = throttle.allow_request(request, _WebPage)
    except QuotaExceeded as refused:
        return _refusal(request, 429, refused.detail, refused.wait)
    except PermissionDenied as refused:
        return _refusal(request, 403, refused.detail)
    if not allowed:
        return _refusal(request, 429, None, throttle.wait())
    return None


def content_page(view):
    """Wrap ``view`` as a content page of a replica.

    Args:
        view: A Django view function (``View.as_view()`` for a class).

    Returns:
        The view for signed-in users and safe methods only, checked and
        counted as described in the module docstring.
    """

    @wraps(view)
    def page(request, *args, **kwargs):
        refused = check_access(request)
        if refused is not None:
            return refused
        request.no_shared_cache = True
        return view(request, *args, **kwargs)

    wrapped = require_safe(login_required(page))
    wrapped.replica_content_page = True
    return wrapped


def is_content_page(view) -> bool:
    """Whether ``view`` was made by :func:`content_page`."""
    return getattr(view, "replica_content_page", False)
