"""Print where the sync stands on this server, as JSON.

    python manage.py replication_status

Reads only. On the exporting server: the last confirmed snapshot, an export
that waits for its confirmation, the state of the triggers and the number of
recorded changes. On a replica: the snapshot applied last and the search
documents that wait for a refresh.
"""

from django.core.management.base import BaseCommand

from oldp.apps.replication.management.commands._common import write_summary
from oldp.apps.replication.status import replication_status


class Command(BaseCommand):
    help = "Show the state of the public-data sync on this server."

    def handle(self, *args, **options):
        write_summary(self, replication_status(), None)
