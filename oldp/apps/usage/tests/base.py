"""Shared set-up of the usage tests."""

from django.contrib.auth import get_user_model
from django.core.cache import cache

from oldp.apps.usage import teams
from oldp.apps.usage.store import get_store

User = get_user_model()

LOCMEM_CACHE = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "usage-tests",
    }
}


def rest_framework(user="1000/hour", enriched="2000/hour", anon="1000/day"):
    """REST framework settings with the throttles of a real server."""
    return {
        "DEFAULT_AUTHENTICATION_CLASSES": (
            "oldp.apps.accounts.authentication.CombinedTokenAuthentication",
            "rest_framework.authentication.SessionAuthentication",
        ),
        "DEFAULT_THROTTLE_CLASSES": (
            "rest_framework.throttling.AnonRateThrottle",
            "oldp.api.throttling.TokenUserRateThrottle",
        ),
        "DEFAULT_THROTTLE_RATES": {"anon": anon, "user": user, "enriched": enriched},
        "DEFAULT_RENDERER_CLASSES": ("rest_framework.renderers.JSONRenderer",),
        "EXCEPTION_HANDLER": "oldp.api.exceptions.full_details_exception_handler",
    }


class UsageTestMixin:
    """Empty counters and cache around every test, and helpers for teams."""

    def setUp(self):
        super().setUp()
        cache.clear()
        get_store().clear()
        self.addCleanup(get_store().clear)
        self.addCleanup(cache.clear)

    def make_team(self, name="Example Firm", plan="standard", **limits):
        plan = teams.create_plan(plan, **limits)
        return teams.create_team(name, plan)

    def make_user(self, email, team=None):
        user = User.objects.create_user(username=email, email=email, password="pw")
        if team is not None:
            teams.assign(user, team)
        return user
