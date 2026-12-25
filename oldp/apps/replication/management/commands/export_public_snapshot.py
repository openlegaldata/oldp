"""Write a full snapshot of the public data: the seed of a replica.

    python manage.py export_public_snapshot /path/to/new-dir --full

Reads only. The snapshot holds every public row with the fields that
``oldp/apps/replication/public_spec.py`` lists, and nothing else.

After the directory has been signed and published, run
``replication_confirm`` on it. Deltas continue from a confirmed snapshot.
See docs/replication.md.
"""

from django.core.management.base import BaseCommand, CommandError

from oldp.apps.replication.export import export_full
from oldp.apps.replication.management.commands._common import (
    manifest_summary,
    write_summary,
)
from oldp.apps.replication.snapshot import SnapshotError


class Command(BaseCommand):
    help = "Export a full snapshot of the public data for replicas."

    def add_arguments(self, parser):
        parser.add_argument("directory", help="New or empty directory to write to")
        parser.add_argument(
            "--full",
            action="store_true",
            help="Required: confirms that a full snapshot is meant.",
        )
        parser.add_argument(
            "--new-lineage",
            action="store_true",
            help=(
                "Start a new lineage although snapshots were published "
                "before. Existing replicas must then be rebuilt."
            ),
        )
        parser.add_argument(
            "--allow-missing-triggers",
            action="store_true",
            help=(
                "Export although the change capture is not installed. For a "
                "trial export only: deltas after it would be incomplete."
            ),
        )
        parser.add_argument(
            "--discard-unpublished",
            action="store_true",
            help=(
                "Replace an earlier export that was written but never "
                "published. Never use it for one that replicas could fetch."
            ),
        )
        parser.add_argument("--summary-file", help="Also write the result here")

    def handle(self, *args, **options):
        if not options["full"]:
            raise CommandError(
                "Pass --full. For the changes since the last snapshot use "
                "export_public_delta."
            )
        try:
            manifest = export_full(
                options["directory"],
                new_lineage=options["new_lineage"],
                allow_missing_triggers=options["allow_missing_triggers"],
                discard_unpublished=options["discard_unpublished"],
            )
        except SnapshotError as error:
            raise CommandError(str(error)) from error
        write_summary(self, manifest_summary(manifest), options["summary_file"])
