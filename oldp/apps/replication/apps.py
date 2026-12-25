import logging

from django.apps import AppConfig
from django.conf import settings
from django.db.models.signals import post_migrate

logger = logging.getLogger(__name__)


def keep_triggers_current(sender, using, **kwargs):
    """Install or update the change-capture triggers after ``migrate``.

    Runs after all migrations, so the triggers always fit the tables as they
    are now, also when a later release exports another column. Does nothing
    unless ``REPLICATION_CAPTURE_CHANGES`` is on.
    """
    if not getattr(settings, "REPLICATION_CAPTURE_CHANGES", False):
        return
    from django.db import connections

    from oldp.apps.replication import triggers

    changed = triggers.install(connections[using])
    if changed:
        logger.info("Change capture: %d triggers installed or updated", len(changed))


class ReplicationConfig(AppConfig):
    """Export of the public data and its import on a replica (docs/replication.md)."""

    name = "oldp.apps.replication"
    verbose_name = "Replication"

    def ready(self):
        # ``sender=self``: once per migrate run, after this app's own tables
        # exist. All other apps are migrated by then as well.
        post_migrate.connect(
            keep_triggers_current,
            sender=self,
            dispatch_uid="replication.keep_triggers_current",
        )
