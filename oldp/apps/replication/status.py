"""Where the sync stands on this server, for monitoring and for scripts."""

from django.db.models import F

from oldp.api.version import applied_migrations
from oldp.apps.replication.models import DirtyRow, PendingIndex, ReplicationState
from oldp.apps.replication.public_spec import exported_apps


def data_state() -> dict | None:
    """How current the data of a replica is.

    Returns:
        Lineage, sequence number and time of the snapshot applied last, and
        when it was applied. ``None`` on a server that never applied one:
        there the data is the original, not a copy.
    """
    state = ReplicationState.objects.filter(role=ReplicationState.APPLY).first()
    if state is None:
        return None
    return {
        "lineage": state.lineage,
        "sequence": state.sequence,
        "snapshot_time": state.snapshot_time.isoformat(),
        "applied_at": state.finished_at.isoformat(),
    }


def _state(role: str) -> dict | None:
    state = ReplicationState.objects.filter(role=role).first()
    if state is None:
        return None
    return {
        "lineage": state.lineage,
        "sequence": state.sequence,
        "snapshot_time": state.snapshot_time.isoformat(),
        "finished_at": state.finished_at.isoformat(),
        "details": state.details,
    }


def replication_status() -> dict:
    """Everything ``manage.py replication_status`` reports."""
    from oldp.apps.replication import triggers

    try:
        trigger_state = triggers.status()
        trigger_state["complete"] = not any(trigger_state.values())
    except triggers.UnsupportedDatabase as error:
        trigger_state = {"complete": False, "error": str(error)}
    export = _state(ReplicationState.EXPORT)
    pending = (export or {}).get("details", {}).get("pending")
    if export is not None and export["sequence"] < 0:
        # Only a pending export so far, no confirmed snapshot.
        export = None
    return {
        "export": export,
        "unconfirmed_export": pending,
        "apply": _state(ReplicationState.APPLY),
        "triggers": trigger_state,
        "dirty_entries": DirtyRow.objects.count(),
        "dirty_entries_claimed": DirtyRow.objects.filter(exported_seq=F("seq")).count(),
        "pending_index": {
            "changed": PendingIndex.objects.filter(deleted=False).count(),
            "deleted": PendingIndex.objects.filter(deleted=True).count(),
        },
        # The same value a manifest carries. A snapshot is applied only
        # where the two are equal, so a deployment can compare them before
        # it tries, and upgrade first when they differ.
        "migrations": applied_migrations(exported_apps()),
    }
