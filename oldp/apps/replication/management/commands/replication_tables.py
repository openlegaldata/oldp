"""Print the database tables of one group, one per line.

    python manage.py replication_tables content   # filled by snapshots
    python manage.py replication_tables backup    # accounts, tokens, usage, ...
    python manage.py replication_tables local     # everything the replica writes
    python manage.py replication_tables unused    # empty on a replica

A deployment of a replica uses the lists for the rights of its database
users (the serving user only reads ``content``) and for its backups
(``backup`` often and encrypted, ``content`` as a baseline). They come from
``oldp/apps/replication/public_spec.py``, where a test makes sure that every
table is in exactly one group. See docs/replication.md.
"""

from django.core.management.base import BaseCommand, CommandError

from oldp.apps.replication.describe import unclassified_models
from oldp.apps.replication.public_spec import TABLE_KINDS, tables


class Command(BaseCommand):
    help = "Print the tables of one group: " + ", ".join(TABLE_KINDS) + "."

    def add_arguments(self, parser):
        parser.add_argument("kind", choices=sorted(TABLE_KINDS))

    def handle(self, *args, **options):
        unclassified = unclassified_models()
        if unclassified:
            raise CommandError(
                "Not classified in public_spec.py: " + ", ".join(unclassified)
            )
        for table in tables(options["kind"]):
            self.stdout.write(table)
