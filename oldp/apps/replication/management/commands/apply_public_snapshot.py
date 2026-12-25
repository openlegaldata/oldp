"""Apply a snapshot of the public data on a replica.

    python manage.py apply_public_snapshot /path/to/snapshot-dir

Verify the signature of ``manifest.json`` before calling this; the command
checks the files against the manifest, not the manifest itself.

Exit codes: 0 applied; 1 refused or failed, the position in the sequence is
unchanged; 3 applied, but with alerts (rows the change capture missed, row
counts that differ). The summary is printed as JSON in every case but 1.
See docs/replication.md.
"""

import sys

from django.core.management.base import BaseCommand, CommandError

from oldp.apps.replication.apply import apply_snapshot
from oldp.apps.replication.management.commands._common import write_summary
from oldp.apps.replication.snapshot import SnapshotError

EXIT_ALERTS = 3


class Command(BaseCommand):
    help = "Apply a verified snapshot of the public data (replica only)."

    def add_arguments(self, parser):
        parser.add_argument("directory", help="Directory of the verified snapshot")
        parser.add_argument(
            "--force",
            action="store_true",
            help="Apply although the delta removes more rows than the limit.",
        )
        parser.add_argument("--summary-file", help="Also write the result here")

    def handle(self, *args, **options):
        try:
            summary = apply_snapshot(options["directory"], force=options["force"])
        except SnapshotError as error:
            raise CommandError(str(error)) from error
        write_summary(self, summary, options["summary_file"])
        if summary["alerts"]:
            sys.exit(EXIT_ALERTS)
