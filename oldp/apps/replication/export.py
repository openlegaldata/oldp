"""Write snapshots of the public data: one full, then deltas.

The exporting server runs, in this order::

    export_public_snapshot <dir> --full     # once: the seed, sequence 0
    replication_confirm <dir>               # after <dir> was published
    export_public_delta <dir>               # from then on: sequence 1, 2, ...
    replication_confirm <dir>

Nothing in the database changes for good until an export is *confirmed*.
An export that fails is simply run again. An export that was written but not
confirmed blocks the next one, because only the caller knows what happened
to it: if it was published, confirm it; if not, export again with
``discard_unpublished``, and the new snapshot covers the same changes under
the same sequence number. Publishing two different snapshots under one
number would leave replicas that took the first one behind for good.

How a delta finds its rows: the triggers (``triggers``) keep one entry per
changed row in ``replication_dirty``, with a counter ``seq`` that every
further change increases. An export first copies ``seq`` to
``exported_seq`` on all entries (the claim), then reads those entries and
the rows they name in one consistent read. Confirming removes the entries
whose two values still agree. An entry that changed after the claim keeps a
higher ``seq`` and stays for the next delta.
"""

import contextlib
import json
import logging
import uuid
from collections import defaultdict

from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone

import oldp
from oldp.api.version import applied_migrations, git_sha, image_digest
from oldp.apps.replication import triggers
from oldp.apps.replication.models import DirtyRow, ReplicationState
from oldp.apps.replication.public_spec import (
    DEFAULT,
    EXPORTED,
    LINKS,
    NULL,
    REQUIRE,
    exported_apps,
    referrers,
    spec_for,
    spec_for_table,
)
from oldp.apps.replication.rows import (
    RowReader,
    chunked,
    exported_fields,
    iter_public_pks,
    public_pks,
    public_queryset,
)
from oldp.apps.replication.snapshot import (
    DELTA,
    FULL,
    SnapshotError,
    SnapshotWriter,
    accepted_file,
    read_manifest,
    rows_file,
    tombstones_file,
)

logger = logging.getLogger(__name__)


def _check_triggers(allow_missing: bool = False) -> None:
    """Refuse to export from a database whose change capture is incomplete."""
    try:
        complete = triggers.is_complete()
    except triggers.UnsupportedDatabase as error:
        if allow_missing:
            return
        raise SnapshotError(str(error)) from error
    if complete or allow_missing:
        return
    state = triggers.status()
    raise SnapshotError(
        "The change-capture triggers do not match the spec "
        f"({len(state['missing'])} missing, {len(state['outdated'])} outdated, "
        f"{len(state['unexpected'])} unexpected). Changes made now would be "
        "missing from every later delta. Set REPLICATION_CAPTURE_CHANGES and "
        "run migrate, or run 'manage.py replication_triggers install'."
    )


def _dirty_keys(queryset) -> dict[str, list[int]]:
    keys = defaultdict(list)
    for table, pk in queryset.values_list("tbl", "pk_value").iterator():
        keys[table].append(pk)
    return keys


def claim_dirty_entries() -> None:
    """Mark all dirty entries as about to be exported.

    In small statements: the triggers of concurrent writes wait for the row
    locks of an entry that is being claimed.
    """
    unclaimed = DirtyRow.objects.exclude(exported_seq=F("seq"))
    for table, pks in _dirty_keys(unclaimed).items():
        for chunk in chunked(pks):
            DirtyRow.objects.filter(tbl=table, pk_value__in=chunk).update(
                exported_seq=F("seq")
            )


def _remove_exported_entries() -> int:
    """Delete the dirty entries that did not change since they were claimed."""
    removed = 0
    exported = DirtyRow.objects.filter(exported_seq=F("seq"))
    for table, pks in _dirty_keys(exported).items():
        for chunk in chunked(pks):
            # The condition again: an entry may have changed in between.
            removed += DirtyRow.objects.filter(
                tbl=table, pk_value__in=chunk, exported_seq=F("seq")
            ).delete()[0]
    return removed


@contextlib.contextmanager
def consistent_read():
    """One transaction in which every read sees the same state of the data.

    MariaDB: ``REPEATABLE READ``, where the first read fixes the state for
    the rest of the transaction. The isolation level of the connection is
    put back afterwards. SQLite (tests) has one writer at a time anyway.
    """
    usual = getattr(connection, "isolation_level", None)
    if connection.vendor == "mysql":
        with connection.cursor() as cursor:
            cursor.execute("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    try:
        with transaction.atomic():
            yield
    finally:
        if connection.vendor == "mysql" and usual:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SET SESSION TRANSACTION ISOLATION LEVEL {usual.upper()}"
                )


def _export_state() -> ReplicationState | None:
    return ReplicationState.objects.filter(role=ReplicationState.EXPORT).first()


def _remember_pending(manifest: dict) -> None:
    """Note the export that waits for its confirmation."""
    pending = {
        key: manifest[key]
        for key in ("export_id", "kind", "lineage", "sequence", "snapshot_time")
    }
    state = _export_state()
    if state is None:
        # No confirmed snapshot yet: sequence -1 says so.
        ReplicationState.objects.create(
            role=ReplicationState.EXPORT,
            lineage="",
            sequence=-1,
            snapshot_time=timezone.now(),
            finished_at=timezone.now(),
            details={"pending": pending},
        )
        return
    state.details = {**state.details, "pending": pending}
    state.save(update_fields=["details"])


def _prepare_export(state, discard_unpublished: bool) -> None:
    """Finish what the last confirmation left, and mind an unconfirmed export."""
    details = state.details if state else {}
    if details.get("cleanup"):
        # A confirmation was interrupted after it had advanced the sequence.
        _remove_exported_entries()
        state.details = {k: v for k, v in details.items() if k != "cleanup"}
        state.save(update_fields=["details"])
    pending = details.get("pending")
    if pending and not discard_unpublished:
        raise SnapshotError(
            f"The {pending['kind']} snapshot #{pending['sequence']} "
            f"(export {pending['export_id']}) was written but not confirmed. "
            "If it was published, run 'replication_confirm' on it. If it was "
            "not, export again with --discard-unpublished."
        )


def _base_manifest(kind: str, lineage: str, sequence: int, snapshot_time) -> dict:
    return {
        "kind": kind,
        "export_id": str(uuid.uuid4()),
        "lineage": lineage,
        "sequence": sequence,
        "snapshot_time": snapshot_time.isoformat(),
        "created_at": timezone.now().isoformat(),
        "oldp_version": oldp.__version__,
        "git_sha": git_sha(),
        "image_digest": image_digest(),
        # A snapshot fits only a database with the same tables.
        "migrations": applied_migrations(exported_apps()),
    }


def _write_accepted_lists(writer: SnapshotWriter) -> dict:
    """Write all public primary keys of the parent models. Returns the counts."""
    parents = {}
    for spec in EXPORTED:
        if not spec.parent:
            continue
        out = writer.open(accepted_file(spec.table))
        default_id = spec.model.DEFAULT_ID if spec.placeholder is not None else None
        for pk in iter_public_pks(spec):
            if default_id is not None and pk >= default_id:
                if pk > default_id:
                    out.write(str(default_id))
                default_id = None
            out.write(str(pk))
        if default_id is not None:
            # The placeholder row: a replica must keep it.
            out.write(str(default_id))
        parents[spec.table] = {"model": spec.label, "count": writer.close(out)}
    return parents


def _finish(writer, manifest, reader, tables, parents) -> dict:
    for spec in EXPORTED:
        # The apply step refuses a snapshot with other columns than it knows.
        tables[spec.table]["columns"] = [f.column for f in exported_fields(spec)]
    manifest.update(
        tables=tables,
        parents=parents,
        dangling=dict(sorted(reader.dangling.items())),
        placeholders=sorted(reader.placeholders),
    )
    manifest = writer.write_manifest(manifest)
    _remember_pending(manifest)
    logger.info(
        "Wrote %s snapshot %s #%s: %d rows, %d tombstones",
        manifest["kind"],
        manifest["lineage"],
        manifest["sequence"],
        sum(table["rows"] for table in tables.values()),
        sum(table["tombstones"] for table in tables.values()),
    )
    return manifest


def export_full(
    directory,
    new_lineage: bool = False,
    allow_missing_triggers: bool = False,
    discard_unpublished: bool = False,
) -> dict:
    """Write a full snapshot: every public row, sequence 0 of a new lineage.

    Args:
        directory: An empty or new directory.
        new_lineage: Required when this server already published a
            snapshot. A new full snapshot starts a new lineage, and existing
            replicas cannot continue from it: they have to be rebuilt.
        allow_missing_triggers: Export although the change capture is not
            in place. Deltas after such a snapshot would be incomplete.
        discard_unpublished: An earlier export was written and never
            published; replace it.

    Returns:
        The manifest.

    Raises:
        SnapshotError: If the export must not run.
    """
    _check_triggers(allow_missing_triggers)
    state = _export_state()
    if state is not None and state.sequence >= 0 and not new_lineage:
        raise SnapshotError(
            f"This server already published lineage {state.lineage} up to "
            f"#{state.sequence}. A new full snapshot starts a new lineage and "
            "every replica has to be rebuilt from it. Pass --new-lineage if "
            "that is intended."
        )
    _prepare_export(state, discard_unpublished)
    writer = SnapshotWriter(directory)
    claim_dirty_entries()
    reader = RowReader()
    tables = {}
    with consistent_read():
        snapshot_time = timezone.now()
        # The first read fixes the state. Everything recorded up to here is
        # part of this snapshot; later changes show up as new dirty entries.
        DirtyRow.objects.filter(exported_seq=F("seq")).count()
        manifest = _base_manifest(FULL, str(uuid.uuid4()), 0, snapshot_time)
        for spec in EXPORTED:
            out = writer.open(rows_file(spec.table))
            for record in reader.iter_all(spec):
                out.write(json.dumps(record, ensure_ascii=False))
            tables[spec.table] = {
                "model": spec.label,
                "rows": writer.close(out),
                "tombstones": 0,
            }
        parents = _write_accepted_lists(writer)
    return _finish(writer, manifest, reader, tables, parents)


def _select_rows(dirty) -> dict[str, set[int]]:
    """Decide which rows a delta has to look at.

    Starts from the dirty entries and adds the rows that changed for a
    replica although nobody touched them:

    - Rows that depend on a row which became public: its markers, its
      related rows, the laws of a book, and so on down.
    - Rows that point to a row which became public and were exported with
      NULL or the default in its place while it was hidden.
    - The references of exported marker links. A reference is public
      through its links, and may never have been exported before.

    Args:
        dirty: Iterable of ``(table, pk, visibility_changed)``.

    Returns:
        Primary keys per model label.
    """
    selected = defaultdict(set)
    pending = defaultdict(set)
    for table, pk, visibility_changed in dirty:
        spec = spec_for_table(table)
        if spec is None:
            continue  # a table that is no longer exported
        selected[spec.label].add(pk)
        if visibility_changed:
            pending[spec.label].add(pk)

    expanded = defaultdict(set)
    while pending:
        label, pks = pending.popitem()
        pks -= expanded[label]
        if not pks:
            continue
        expanded[label] |= pks
        visible = public_pks(spec_for(label), pks)
        if not visible:
            continue  # hidden now: tombstones, the replica removes the rest
        for other, relation in referrers(label):
            if relation.rule not in (REQUIRE, NULL, DEFAULT):
                continue
            column = other.model._meta.get_field(relation.field).attname
            found = set()
            for chunk in chunked(visible):
                found.update(
                    other.model._base_manager.filter(
                        **{f"{column}__in": chunk}
                    ).values_list("pk", flat=True)
                )
            selected[other.label] |= found
            if relation.rule == REQUIRE:
                pending[other.label] |= found - expanded[other.label]

    for spec in EXPORTED:
        for relation in spec.relations:
            if relation.rule != LINKS or not selected.get(spec.label):
                continue
            column = spec.model._meta.get_field(relation.field).attname
            for chunk in chunked(selected[spec.label]):
                selected[relation.target].update(
                    public_queryset(spec)
                    .filter(pk__in=chunk)
                    .values_list(column, flat=True)
                )
    return selected


def export_delta(directory, discard_unpublished: bool = False) -> dict:
    """Write a delta: what changed since the last confirmed snapshot.

    A delta is written even when nothing changed. It still carries the
    lists of public rows, and a replica can tell from it that it is current.

    Args:
        directory: An empty or new directory.
        discard_unpublished: An earlier export was written and never
            published; replace it. The new delta gets the same sequence
            number and covers the same changes, and those made since.

    Returns:
        The manifest.

    Raises:
        SnapshotError: If there is no confirmed snapshot to continue from,
            or the change capture is incomplete.
    """
    _check_triggers()
    state = _export_state()
    if state is None or state.sequence < 0:
        raise SnapshotError(
            "No confirmed full snapshot to continue from. Run "
            "'export_public_snapshot --full', publish it, then "
            "'replication_confirm'."
        )
    _prepare_export(state, discard_unpublished)
    writer = SnapshotWriter(directory)
    claim_dirty_entries()
    reader = RowReader()
    tables = {}
    with consistent_read():
        snapshot_time = timezone.now()
        dirty = list(
            DirtyRow.objects.filter(exported_seq=F("seq")).values_list(
                "tbl", "pk_value", "visibility_changed"
            )
        )
        manifest = _base_manifest(
            DELTA, state.lineage, state.sequence + 1, snapshot_time
        )
        selected = _select_rows(dirty)
        for spec in EXPORTED:
            rows = writer.open(rows_file(spec.table))
            tombstones = writer.open(tombstones_file(spec.table))
            for pk, record in reader.iter_selected(spec, selected.get(spec.label, ())):
                if record is None:
                    tombstones.write(str(pk))
                else:
                    rows.write(json.dumps(record, ensure_ascii=False))
            tables[spec.table] = {
                "model": spec.label,
                "rows": writer.close(rows),
                "tombstones": writer.close(tombstones),
            }
        parents = _write_accepted_lists(writer)
    manifest["dirty_entries"] = len(dirty)
    return _finish(writer, manifest, reader, tables, parents)


def confirm_export(directory) -> ReplicationState:
    """Record that the snapshot in ``directory`` was published.

    Removes the dirty entries the snapshot covered and makes its sequence
    number the one the next delta continues from. Call it only after the
    snapshot is where replicas fetch it; until then nothing is lost by not
    calling it.

    Raises:
        SnapshotError: If the directory does not hold the snapshot that was
            exported last. Confirming an older one would drop changes that
            only the newer one has.
    """
    manifest = read_manifest(directory)
    state = _export_state()
    pending = (state.details if state else {}).get("pending")
    if not pending or pending["export_id"] != manifest.get("export_id"):
        raise SnapshotError(
            "This is not the snapshot that was exported last, or it is "
            "already confirmed. Nothing was changed."
        )
    # The position first, in one step. The entries are removed after it; if
    # that is interrupted, the next export finishes it before it claims.
    state.lineage = manifest["lineage"]
    state.sequence = manifest["sequence"]
    state.snapshot_time = manifest["snapshot_time"]
    state.finished_at = timezone.now()
    state.details = {"cleanup": True}
    state.save()
    removed = _remove_exported_entries()
    state.details = {"dirty_entries_removed": removed}
    state.save(update_fields=["details"])
    logger.info(
        "Confirmed snapshot %s #%s, %d dirty entries removed",
        state.lineage,
        state.sequence,
        removed,
    )
    return state
