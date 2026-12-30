"""Move the request counters to the database (docs/usage.md).

    python manage.py flush_usage

Run it every few minutes (cron). It is safe to run at any time, more than
once and while requests are served: a batch of counters is added exactly
once. If it does not run, nothing is lost as long as the counter store
keeps its keys, and the monthly quota is enforced all the same.
"""

from django.core.management.base import BaseCommand

from oldp.apps.usage import metering


class Command(BaseCommand):
    help = "Add the request counters to the usage table."

    def handle(self, *args, **options):
        result = metering.flush()
        repeated = (
            f", {result['repeated']} batch(es) were already written"
            if result["repeated"]
            else ""
        )
        self.stdout.write(
            f"{result['requests']} request(s) in {result['batches']} batch(es) "
            f"written{repeated}."
        )
