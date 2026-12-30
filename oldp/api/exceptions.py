from django.conf import settings
from django.urls import NoReverseMatch, reverse
from rest_framework.exceptions import APIException, Throttled
from rest_framework.views import exception_handler

from oldp.apps.accounts.models import APIToken


class QuotaExceeded(Throttled):
    """The monthly quota of the caller's team is used up (HTTP 429).

    A kind of throttling: the answer carries ``Retry-After`` with the seconds
    until the next month begins. The code ``quota_exceeded`` tells clients
    that waiting an hour will not help.
    """

    default_code = "quota_exceeded"

    def __init__(self, team, quota):
        self.team = team
        self.quota = quota
        detail = (
            f"The monthly quota of {quota.limit} requests of {team.name} is used "
            f"up. It is available again on {quota.resets_on.isoformat()}."
        )
        # Not Throttled.__init__: it appends "Expected available in N seconds".
        APIException.__init__(self, detail, self.default_code)
        self.wait = quota.seconds_until_reset()

    def as_dict(self):
        """The quota as it is added to the answer."""
        return {
            "team": self.team.name,
            "plan": self.team.plan.name,
            "limit": self.quota.limit,
            "used": self.quota.used,
            "resets_on": self.quota.resets_on.isoformat(),
        }


def _site_url(path):
    """Absolute URL for a site-relative path, based on SITE_URL."""
    base = getattr(settings, "SITE_URL", "") or ""
    return base.rstrip("/") + path


def _site_url_for(name):
    """Absolute URL of a named route, or None where the route does not exist.

    A replica (docs/replica.md) has no contact form and no signup page.
    """
    try:
        return _site_url(reverse(name))
    except NoReverseMatch:
        return None


def _is_mcp_view(view):
    """True when the throttled view belongs to the MCP app."""
    return view is not None and type(view).__module__.startswith("oldp.apps.mcp")


def _throttle_upgrade(request, view):
    """Build the upgrade call-to-action attached to a 429 response.

    A 429 is the moment a client feels the free-tier limit, so we tell them how
    to get more. Copy is deliberately English (developer/API audience) and never
    quotes a numeric limit. It is tailored by surface (REST API vs MCP) and by
    who hit the wall (anonymous / free authenticated / a paying token).

    Where signup is closed (``ACCOUNT_SIGNUP_OPEN`` off, as on a replica) the
    text does not offer a free account, and a link is only given for a page
    that exists.
    """
    if not getattr(settings, "ACCOUNT_SIGNUP_OPEN", True):
        return _throttle_upgrade_closed(request)

    contact_url = _site_url_for("contact:form")
    docs_url = getattr(settings, "SITE_API_DOCS_URL", "")
    is_mcp = _is_mcp_view(view)

    user = getattr(request, "user", None)
    authenticated = bool(user and user.is_authenticated)

    # A token carrying an explicit rate_limit override is a paying customer.
    token = getattr(request, "auth", None)
    has_custom_limit = (
        isinstance(token, APIToken) and token.get_rate_limit() is not None
    )

    if not authenticated:
        if is_mcp:
            message = (
                "You've hit the rate limit for anonymous MCP access. Sign in "
                f"with your {settings.SITE_TITLE} account for higher limits, or "
                "contact us for production access."
            )
        else:
            message = (
                "You've hit the anonymous API rate limit. Register a free "
                f"{settings.SITE_TITLE} account for higher limits, or contact us "
                "for production access."
            )
        upgrade = {
            "message": message,
            "register_url": _site_url_for("account_signup"),
            "contact_url": contact_url,
        }
    elif has_custom_limit:
        upgrade = {
            "message": (
                "You've reached the rate limit on your API token. Contact us to "
                "raise your contracted limit."
            ),
            "contact_url": contact_url,
        }
    elif is_mcp:
        upgrade = {
            "message": (
                "You've hit your MCP rate limit. Contact us for higher or "
                "premium MCP access."
            ),
            "contact_url": contact_url,
        }
    else:
        upgrade = {
            "message": (
                "You've hit your API rate limit. Need higher limits for "
                "production use? Contact us for production access."
            ),
            "contact_url": contact_url,
        }

    if docs_url:
        upgrade["docs_url"] = docs_url
    return {key: value for key, value in upgrade.items() if value is not None}


def _throttle_upgrade_closed(request):
    """The 429 hint of a server without signup: no free account to offer."""
    user = getattr(request, "user", None)
    if user and user.is_authenticated:
        message = (
            "You've hit your rate limit. Slow down and retry after the time "
            "given in retry_after, or ask the operator of this service for a higher limit."
        )
    else:
        message = "You've hit the rate limit for requests without credentials."
    upgrade = {"message": message}
    contact_url = _site_url_for("contact:form")
    if contact_url:
        upgrade["contact_url"] = contact_url
    return upgrade


def full_details_exception_handler(exc, context):
    """This overrides the default exception handler to
    include the human-readable message AND the error code
    so that clients can respond programmatically.

    On a 429 (rate limited) it additionally attaches an ``upgrade`` call-to-
    action and ``retry_after`` so clients learn how to get higher limits — the
    free-tier limit is the natural conversion trigger.
    """
    if isinstance(exc, APIException):
        exc.detail = exc.get_full_details()

    response = exception_handler(exc, context)

    if (
        isinstance(exc, Throttled)
        and response is not None
        and isinstance(response.data, dict)
    ):
        request = context.get("request")
        if isinstance(exc, QuotaExceeded):
            response.data["quota"] = exc.as_dict()
            response.data["upgrade"] = {
                "message": (
                    "The monthly quota of your team's plan is used up. Ask the "
                    "operator of this service for a larger plan."
                )
            }
        elif request is not None:
            response.data["upgrade"] = _throttle_upgrade(request, context.get("view"))
        if exc.wait is not None:
            response.data["retry_after"] = int(exc.wait)

    return response
