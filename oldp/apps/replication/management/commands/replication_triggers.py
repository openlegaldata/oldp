"""Inspect, install or remove the change-capture triggers.

    python manage.py replication_triggers status    # exit code 1 if incomplete
    python manage.py replication_triggers install
    python manage.py replication_triggers drop

``drop`` is the kill switch: a broken trigger blocks every write to its
table, ingestion included. While ``REPLICATION_CAPTURE_CHANGES`` is on, the
next ``migrate`` installs the triggers again, so switch that off as well.
Changes made while the triggers are missing are not recorded; a replica then
only learns of removed rows (through the list of public rows in every
delta) until a new full snapshot is made.
"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from oldp.apps.replication import triggers


class Command(BaseCommand):
    help = "Show, install or drop the database triggers of the change capture."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["status", "install", "drop"])

    def handle(self, *args, **options):
        try:
            getattr(self, f"_{options['action']}")()
        except triggers.UnsupportedDatabase as error:
            raise CommandError(str(error)) from error

    def _status(self):
        state = triggers.status()
        total = len(triggers.expected())
        enabled = getattr(settings, "REPLICATION_CAPTURE_CHANGES", False)
        self.stdout.write(f"REPLICATION_CAPTURE_CHANGES: {'on' if enabled else 'off'}")
        for kind, names in state.items():
            self.stdout.write(f"{kind}: {len(names)}")
            for name in names:
                self.stdout.write(f"  {name}")
        if any(state.values()):
            raise CommandError(
                f"Change capture is incomplete ({total} triggers expected)."
            )
        self.stdout.write(self.style.SUCCESS(f"All {total} triggers are in place."))

    def _install(self):
        changed = triggers.install()
        self.stdout.write(
            self.style.SUCCESS(f"{len(changed)} triggers installed or updated.")
        )

    def _drop(self):
        dropped = triggers.drop()
        self.stdout.write(self.style.WARNING(f"{len(dropped)} triggers dropped."))
        if getattr(settings, "REPLICATION_CAPTURE_CHANGES", False):
            self.stdout.write(
                "REPLICATION_CAPTURE_CHANGES is on: the next migrate installs "
                "them again. Switch it off to keep them out."
            )
