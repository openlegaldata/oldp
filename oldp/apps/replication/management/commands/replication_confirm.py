"""Record that an exported snapshot was published.

    python manage.py replication_confirm /path/to/snapshot-dir

Run it after the snapshot is where replicas fetch it, never before. It
removes the change-capture entries the snapshot covered and sets the
sequence number the next delta continues from. Without it nothing is lost:
the next export covers the same changes again.
"""

from django.core.management.base import BaseCommand, CommandError

from oldp.apps.replication.export import confirm_export
from oldp.apps.replication.snapshot import SnapshotError


class Command(BaseCommand):
    help = "Confirm that the snapshot exported last was published."

    def add_arguments(self, parser):
        parser.add_argument("directory", help="Directory of the published snapshot")

    def handle(self, *args, **options):
        try:
            state = confirm_export(options["directory"])
        except SnapshotError as error:
            raise CommandError(str(error)) from error
        self.stdout.write(
            self.style.SUCCESS(f"Confirmed {state.lineage} #{state.sequence}.")
        )
