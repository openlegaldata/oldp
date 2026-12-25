"""System checks of the request counting."""

import importlib.util

from django.conf import settings
from django.core.checks import Error


def check_counter_store(app_configs, **kwargs):
    """Refuse a counter store that cannot work.

    Without the check a missing Redis client would only show as an error in
    the log on every request, while nothing is counted.
    """
    url = getattr(settings, "USAGE_REDIS_URL", "") or ""
    if url and importlib.util.find_spec("redis") is None:
        return [
            Error(
                "USAGE_REDIS_URL is set, but the Python package 'redis' is "
                "not installed.",
                hint="Install oldp with the extra 'redis'.",
                id="oldp.usage.E001",
            )
        ]
    return []
