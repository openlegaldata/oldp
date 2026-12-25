"""Write a delta: the public data that changed since the last snapshot.

    python manage.py export_public_delta /path/to/new-dir

Continues the last *confirmed* snapshot. After the directory has been signed
and published, run ``replication_confirm`` on it. A delta that was not
confirmed is covered again by the next run. See docs/replication.md.
"""

from django.core.management.base import BaseCommand, CommandError

from oldp.apps.replication.export import export_delta
from oldp.apps.replication.management.commands._common import (
    manifest_summary,
    write_summary,
)
from oldp.apps.replication.snapshot import SnapshotError


class Command(BaseCommand):
    help = "Export the changes of the public data since the last snapshot."

    def add_arguments(self, parser):
        parser.add_argument("directory", help="New or empty directory to write to")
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
        try:
            manifest = export_delta(
                options["directory"],
                discard_unpublished=options["discard_unpublished"],
            )
        except SnapshotError as error:
            raise CommandError(str(error)) from error
        write_summary(self, manifest_summary(manifest), options["summary_file"])
