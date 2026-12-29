import time

from rest_framework.exceptions import PermissionDenied
from rest_framework.throttling import SimpleRateThrottle

from oldp.api.exceptions import QuotaExceeded
from oldp.apps.accounts.models import APIToken
from oldp.apps.usage import metering

#: Surface under which a view's requests are counted unless the view says
#: otherwise with a ``usage_surface`` attribute (``None``: not counted).
DEFAULT_SURFACE = "api"


class TokenUserRateThrottle(SimpleRateThrottle):
    """Rate throttle for authenticated users, and the place requests are counted.

    Uses the ``user`` scope from ``DEFAULT_THROTTLE_RATES`` as the default
    rate.  If the request was authenticated with an ``APIToken`` that has a
    non-null ``rate_limit``, that value (requests/hour) overrides the default.
    A user in a team (``UserProfile.team``) gets the hourly rate of the
    team's plan, counted over all members together.

    The cache key is per **user ID** so that a user's total requests are
    counted across all their tokens; for a team's plan it is per team.

    A request that passes the rate limit is counted for the usage report and
    checked against the team's monthly quota (``oldp.apps.usage.metering``),
    if the server counts requests (``USAGE_METERING_ENABLED``).

    Anonymous requests return ``None`` from ``get_cache_key`` and are therefore
    skipped (``AnonRateThrottle`` handles those separately).
    """

    scope = "user"

    def __init__(self):
        # Intentionally skip SimpleRateThrottle.__init__ which calls
        # get_rate() before we have a request.  Rate parsing is deferred to
        # allow_request() where we know the request context.
        pass

    def allow_request(self, request, view):
        """Check if the request should be throttled.

        Resolves the applicable rate (per-token override, team plan or
        default) and checks it; then counts the request.

        Raises:
            PermissionDenied: If the user's team is suspended.
            QuotaExceeded: If the monthly quota of the user's team is used up.
        """
        if not request.user or not request.user.is_authenticated:
            return True

        team = self.refuse_suspended(request)

        rate_string, tier = self.resolve_rate(request)
        if rate_string is not None:
            self.rate = rate_string
            self.num_requests, self.duration = self.parse_rate(self.rate)
            if tier == "plan":
                allowed = self._allow_in_fixed_window(team)
            else:
                allowed = self._allow_in_sliding_window(request, view)
            if not allowed:
                return False

        self.count(request, view, team)
        return True

    def refuse_suspended(self, request):
        """Return the team of the request's user, refusing a suspended one.

        Raises:
            PermissionDenied: If the user's team is suspended.
        """
        team = self.team_of(request)
        if team is not None and not team.active:
            raise PermissionDenied(
                f"The access of {team.name} is suspended. Ask the operator of "
                "this service."
            )
        return team

    def _allow_in_sliding_window(self, request, view):
        """The rate check of a single user: a list of request times."""
        self._fixed_wait = None
        self.key = self.get_cache_key(request, view)
        if self.key is None:
            return True

        self.history = self.cache.get(self.key, [])
        self.now = self.timer()

        # Drop requests outside the current window
        while self.history and self.history[-1] <= self.now - self.duration:
            self.history.pop()

        if len(self.history) >= self.num_requests:
            return self.throttle_failure()
        return self.throttle_success()

    def _allow_in_fixed_window(self, team):
        """The rate check of a team's plan: one counter per window.

        A list of request times, as kept for a single user, would hold as
        many entries as the limit allows and be rewritten on every request;
        the limits of plans are too large for that.
        """
        self.now = self.timer()
        self.key = self.team_window_key(team.pk, self.duration, self.now)
        # ``add`` creates the counter, ``incr`` is atomic on a shared cache.
        self.cache.add(self.key, 0, timeout=self.duration * 2)
        try:
            count = self.cache.incr(self.key)
        except ValueError:  # the counter is gone again: no cache, or evicted
            count = 1
        if count > self.num_requests:
            self._fixed_wait = self.duration - (self.now % self.duration)
            return self.throttle_failure()
        self._fixed_wait = None
        return True

    def wait(self):
        """Seconds until the next request is allowed."""
        if getattr(self, "_fixed_wait", None) is not None:
            return self._fixed_wait
        return super().wait()

    def count(self, request, view, team):
        """Count the request and check the monthly quota of the team.

        Raises:
            QuotaExceeded: If the quota is used up. The request is not
                counted then.
        """
        if not metering.enabled():
            return
        surface = self.surface_of(request, view)
        if surface is None:
            return
        quota = metering.count_request(request.user, team, surface)
        if quota is not None:
            raise QuotaExceeded(team, quota)

    def surface_of(self, request, view):
        """Return the surface the request is counted under, or ``None``."""
        return getattr(view, "usage_surface", DEFAULT_SURFACE)

    @staticmethod
    def team_of(request):
        """Return the team of the request's user, looked up once per request."""
        if not hasattr(request, "_usage_team"):
            request._usage_team = metering.team_of(request.user)
        return request._usage_team

    def resolve_rate(self, request):
        """Return ``(rate_string, tier)`` for an authenticated request.

        Priority:
          1. An explicit per-token ``rate_limit`` (admin-set custom/Business
             tier): tier ``"custom"``.
          2. The hourly rate of the plan of the user's team, shared by all
             members: tier ``"plan"``.
          3. The ``enriched`` scope, if the user completed their profile and
             earned the rate-limit bonus: tier ``"enriched"``.
          4. The default ``user`` scope: tier ``"registered"``.

        ``rate_string`` is ``None`` when no rate is configured.
        """
        token = request.auth
        if isinstance(token, APIToken) and token.get_rate_limit() is not None:
            return f"{token.get_rate_limit()}/hour", "custom"
        team = self.team_of(request)
        if team is not None and team.plan.rate_limit_per_hour is not None:
            return f"{team.plan.rate_limit_per_hour}/hour", "plan"
        if self._user_is_enriched(request.user):
            enriched = self.get_rate_for_scope("enriched")
            if enriched:
                return enriched, "enriched"
        return self.get_rate(), "registered"

    def get_rate(self):
        """Return the default rate from DEFAULT_THROTTLE_RATES['user'].

        Reads the setting at request time so that ``override_settings`` in
        tests and runtime changes are respected (the class-level
        ``THROTTLE_RATES`` attribute is evaluated once at import time).
        """
        return self.get_rate_for_scope(self.scope)

    def get_rate_for_scope(self, scope):
        """Return the configured rate string for a DEFAULT_THROTTLE_RATES scope."""
        from rest_framework.settings import api_settings

        rates = api_settings.DEFAULT_THROTTLE_RATES or {}
        return rates.get(scope)

    @staticmethod
    def _user_is_enriched(user):
        """True if the user earned the profile-completion rate-limit bonus.

        Guarded so a missing profile (should not happen — created by signal)
        never breaks throttling on the hot path.
        """
        profile = getattr(user, "profile", None)
        return profile is not None and profile.enriched_at is not None

    def get_cache_key(self, request, view):
        """Return a cache key based on the authenticated user's ID.

        Returns ``None`` for anonymous requests so they are not throttled by
        this class.
        """
        if request.user and request.user.is_authenticated:
            return self.cache_key_for_user(request.user.pk)
        return None

    @staticmethod
    def cache_key_for_user(user_pk):
        """Return the cache key holding a user's REST API + MCP request history.

        Shared with ``MCPUserThrottle`` and the account dashboard, which reads
        the same bucket to show live consumption.
        """
        return f"throttle_user_{user_pk}"

    @staticmethod
    def team_window_key(team_pk, duration, now=None):
        """Return the cache key of a team's request counter for the window at ``now``."""
        now = time.time() if now is None else now
        return f"throttle_team_{team_pk}_{int(now // duration)}"
