from django.apps import AppConfig
from django.core import checks


class UsageConfig(AppConfig):
    """Teams, usage plans, request counting and quotas (docs/usage.md)."""

    name = "oldp.apps.usage"
    verbose_name = "Usage"

    def ready(self):
        from oldp.apps.usage.checks import check_counter_store

        checks.register(check_counter_store)
