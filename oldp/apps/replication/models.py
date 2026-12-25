"""Book-keeping tables of the public-data sync (docs/replication.md).

None of these tables holds content. ``DirtyRow`` is filled by database
triggers on the exporting server, ``RowState`` and ``PendingIndex`` are
filled by the apply step on a replica, and ``ReplicationState`` remembers on
both sides where the sequence of deltas stands.
"""

from django.db import models


class DirtyRow(models.Model):
    """A row of an exported table that changed since it was last exported.

    Written by the triggers that ``oldp.apps.replication.triggers`` installs,
    never by application code: one entry per table and primary key, however
    often the row changes.

    ``seq`` counts the changes of the entry. The exporter copies it to
    ``exported_seq`` before it reads the data; an entry whose two values
    still agree after the export has not changed in between and is removed.
    """

    pk = models.CompositePrimaryKey("tbl", "pk_value")
    tbl = models.CharField(max_length=64, help_text="Database table of the row")
    pk_value = models.BigIntegerField(help_text="Primary key of the row")
    seq = models.BigIntegerField(default=1, help_text="Number of recorded changes")
    exported_seq = models.BigIntegerField(
        null=True, help_text="Value of seq when an export last claimed the entry"
    )
    visibility_changed = models.BooleanField(
        default=False,
        help_text="A column that decides whether the row is public has changed",
    )

    class Meta:
        db_table = "replication_dirty"

    def __str__(self):
        return f"{self.tbl}#{self.pk_value}"


class RowState(models.Model):
    """Hash of a row as a replica last received it.

    The apply step writes a row only if its hash differs from the one stored
    here. That makes applying a snapshot twice a no-op and tells the search
    step which documents really changed.
    """

    pk = models.CompositePrimaryKey("tbl", "pk_value")
    tbl = models.CharField(max_length=64)
    pk_value = models.BigIntegerField()
    row_hash = models.CharField(max_length=32)

    class Meta:
        db_table = "replication_rowstate"


class PendingIndex(models.Model):
    """A search document that the apply step changed and the index lacks.

    The apply step adds entries, the search step (``search_index sync``)
    works them off and removes them. An entry survives a failed search step.
    """

    pk = models.CompositePrimaryKey("model", "pk_value")
    model = models.CharField(max_length=100, help_text="Model label, e.g. cases.Case")
    pk_value = models.BigIntegerField()
    deleted = models.BooleanField(
        default=False, help_text="The row is gone; remove its document"
    )

    class Meta:
        db_table = "replication_pendingindex"


class ReplicationState(models.Model):
    """Where the sequence of snapshots stands on this server.

    One row per role. ``export`` is kept by the server that produces
    snapshots: the last one it confirmed as published. ``apply`` is kept by
    a replica: the last one it applied.
    """

    EXPORT = "export"
    APPLY = "apply"

    role = models.CharField(max_length=10, primary_key=True)
    lineage = models.CharField(
        max_length=36, help_text="Id of the full snapshot the deltas continue"
    )
    sequence = models.BigIntegerField(
        help_text="Number of the last snapshot: 0 for the full one, then 1, 2, ..."
    )
    snapshot_time = models.DateTimeField(
        help_text="When the data of that snapshot was read on the exporting server"
    )
    finished_at = models.DateTimeField(help_text="When this server finished the step")
    details = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "replication_state"

    def __str__(self):
        return f"{self.role}: {self.lineage} #{self.sequence}"
