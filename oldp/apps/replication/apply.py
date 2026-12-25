"""Apply a snapshot of the public data to the database of a replica.

Runs on a replica only (``REPLICA_MODE``), after the deployment has fetched
a snapshot and verified the signature of its manifest. This module trusts
the manifest and checks everything else against it.

What is refused, before anything is changed:

- a snapshot whose files do not match the hashes in the manifest;
- a snapshot of another format, of other tables or columns, or written at
  another migration state than this database has;
- a delta of another lineage, or one that is not the next in the sequence;
- a full snapshot when one was applied before;
- a delta that would remove more than ``REPLICATION_MAX_DELETE_SHARE`` of
  the cases, laws, law books or courts (``force`` overrides this one).

How it is applied:

1. **Deletes first**: the rows the delta names, then every case, law, law
   book and court that is not in the delta's list of public rows. Rows that
   depend on a deleted row go with it, links to it are cleared.
2. **Writes**, table by table in foreign-key order and in small
   transactions. A row is written only if its hash differs from the one
   stored when it was last received, so applying a snapshot again changes
   nothing.
3. **Book-keeping**: which search documents to refresh (``PendingIndex``),
   data caches, row counts, and the new position in the sequence.

Applying is safe to repeat. A run that was interrupted leaves the position
unchanged; the same snapshot is then applied again and finishes the rest.
"""

import logging
import re
import time
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, connection, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from oldp.api.version import applied_migrations
from oldp.apps.replication.models import (
    DirtyRow,
    PendingIndex,
    ReplicationState,
    RowState,
)
from oldp.apps.replication.public_spec import (
    DEFAULT,
    EXPORTED,
    LINKS,
    REQUIRE,
    ModelSpec,
    exported_apps,
    neutral_value,
    referrers,
    spec_for,
)
from oldp.apps.replication.rows import chunked, exported_fields
from oldp.apps.replication.snapshot import (
    FULL,
    SnapshotError,
    accepted_file,
    read_lines,
    read_manifest,
    read_pks,
    read_records,
    rows_file,
    tombstones_file,
    verify_files,
)

logger = logging.getLogger(__name__)

#: Rows per transaction when writing.
BATCH_SIZE = 500

#: Search documents hold data of other rows. For a changed row of the key
#: model: (model with the documents, model to query, lookup that takes the
#: changed primary keys, field with the primary key of the document's row).
INDEX_DEPENDANTS = {
    "references.CaseReferenceMarker": (
        "cases.Case",
        "references.CaseReferenceMarker",
        "pk__in",
        "referenced_by_id",
    ),
    "references.ReferenceFromCase": (
        "cases.Case",
        "references.ReferenceFromCase",
        "pk__in",
        "marker__referenced_by_id",
    ),
    "references.Reference": (
        "cases.Case",
        "references.ReferenceFromCase",
        "reference_id__in",
        "marker__referenced_by_id",
    ),
    "courts.Court": ("cases.Case", "cases.Case", "court_id__in", "pk"),
    "laws.LawBook": ("laws.Law", "laws.Law", "book_id__in", "pk"),
}

#: Cache keys that hold data derived from the references of a law.
LAW_CITATION_CACHE_KEY = "citing_case_ids:law:%s"
PLATFORM_INFO_CACHE_KEY = "mcp:platform_info:v2"

_PK_PREFIX = re.compile(r'^\{"pk": (\d+),')


def _quote(name: str) -> str:
    return connection.ops.quote_name(name)


def iter_local_pks(spec: ModelSpec) -> Iterator[int]:
    """All primary keys in the model's table, ascending, read in chunks."""
    last = 0
    while True:
        chunk = list(
            spec.model._base_manager.filter(pk__gt=last)
            .order_by("pk")
            .values_list("pk", flat=True)[:20000]
        )
        if not chunk:
            return
        yield from chunk
        last = chunk[-1]


def compare_sorted(local: Iterable[int], wanted: Iterable[int]) -> tuple[list, int]:
    """Compare two ascending lists of primary keys without holding either.

    Returns:
        The keys that are only in ``local``, and the number of keys that are
        only in ``wanted``.
    """
    extra = []
    missing = 0
    wanted = iter(wanted)
    current = next(wanted, None)
    for pk in local:
        while current is not None and current < pk:
            missing += 1
            current = next(wanted, None)
        if current == pk:
            current = next(wanted, None)
        else:
            extra.append(pk)
    while current is not None:
        missing += 1
        current = next(wanted, None)
    return extra, missing


class Applier:
    """Applies one snapshot. Use :func:`apply_snapshot`."""

    def __init__(self, directory, force: bool = False):
        self.directory = directory
        self.force = force
        self.manifest = None
        self.full = False
        self.written = Counter()
        self.unchanged = Counter()
        self.deleted = Counter()
        self.unannounced = Counter()
        self.alerts = []
        self.failed = []
        self.orphan_candidates = defaultdict(set)
        self.touched_references = set()
        self.stale_law_caches = set()

    # ------------------------------------------------------------------
    # Checks
    # ------------------------------------------------------------------

    def _check_server(self) -> None:
        if not getattr(settings, "REPLICA_MODE", False):
            raise SnapshotError(
                "Snapshots are applied on a replica only (REPLICA_MODE). "
                "Applying one deletes every row that is not public."
            )
        if ReplicationState.objects.filter(role=ReplicationState.EXPORT).exists():
            raise SnapshotError(
                "This database exports snapshots; it cannot receive one."
            )

    def _check_manifest(self) -> None:
        manifest = self.manifest
        verify_files(self.directory, manifest)
        local = applied_migrations(exported_apps())
        if manifest.get("migrations") != local:
            raise SnapshotError(
                "The snapshot was written at another migration state "
                f"({manifest.get('migrations')}) than this database has "
                f"({local}). Run the release that matches the snapshot first."
            )
        expected = {
            spec.table: [f.column for f in exported_fields(spec)] for spec in EXPORTED
        }
        found = {
            table: entry.get("columns") for table, entry in manifest["tables"].items()
        }
        if found != expected:
            raise SnapshotError(
                "The snapshot has other tables or columns than this release "
                "exports. Both servers must run the same release."
            )

    def _check_sequence(self) -> ReplicationState | None:
        manifest = self.manifest
        state = ReplicationState.objects.filter(role=ReplicationState.APPLY).first()
        if self.full:
            if manifest["sequence"] != 0:
                raise SnapshotError("A full snapshot must have sequence 0.")
            if state is not None:
                raise SnapshotError(
                    f"This database already holds lineage {state.lineage} "
                    f"#{state.sequence}. A full snapshot goes into a new, "
                    "migrated database."
                )
            return None
        if state is None:
            raise SnapshotError(
                "No full snapshot was applied yet; a delta cannot be the first."
            )
        if manifest["lineage"] != state.lineage:
            raise SnapshotError(
                f"The delta belongs to lineage {manifest['lineage']}, this "
                f"database to {state.lineage}. The replica has to be rebuilt "
                "from the new full snapshot."
            )
        if manifest["sequence"] != state.sequence + 1:
            raise SnapshotError(
                f"The delta is #{manifest['sequence']}, but #{state.sequence + 1} "
                f"is next (the last applied is #{state.sequence})."
            )
        return state

    # ------------------------------------------------------------------
    # Search and row-state book-keeping
    # ------------------------------------------------------------------

    def _note_index(self, label: str, pks: Iterable[int], deleted: bool = False):
        """Remember search documents to refresh. No-op for a full snapshot."""
        if self.full:
            return
        for chunk in chunked(set(pks)):
            PendingIndex.objects.filter(model=label, pk_value__in=chunk).delete()
            PendingIndex.objects.bulk_create(
                PendingIndex(model=label, pk_value=pk, deleted=deleted) for pk in chunk
            )

    def _note_dependants(self, spec: ModelSpec, pks: Iterable[int]) -> None:
        """Remember the search documents that contain data of these rows."""
        rule = INDEX_DEPENDANTS.get(spec.label)
        if rule is None or self.full:
            return
        indexed_label, query_label, lookup, value_field = rule
        model = spec_for(query_label).model
        for chunk in chunked(pks):
            found = set(
                model._base_manager.filter(**{lookup: chunk}).values_list(
                    value_field, flat=True
                )
            )
            self._note_index(indexed_label, found)

    def _forget_row_state(self, spec: ModelSpec, pks: Iterable[int]) -> None:
        for chunk in chunked(pks):
            RowState.objects.filter(tbl=spec.table, pk_value__in=chunk).delete()

    def _touch_references(self, spec: ModelSpec, pks: list[int]) -> None:
        """Remember references whose citing cases may have changed."""
        if self.full:
            return
        if spec.label == "references.Reference":
            self.touched_references.update(pks)
        for relation in spec.relations:
            if relation.rule == LINKS:
                attname = spec.model._meta.get_field(relation.field).attname
                self.touched_references.update(
                    spec.model._base_manager.filter(pk__in=pks).values_list(
                        attname, flat=True
                    )
                )

    # ------------------------------------------------------------------
    # Deletes
    # ------------------------------------------------------------------

    def _delete(self, spec: ModelSpec, pks: Iterable[int]) -> None:
        """Delete rows, with the rows that cannot exist without them."""
        pks = set(pks)
        if spec.placeholder is not None:
            # Other rows fall back to the default row; it always stays.
            pks.discard(spec.model.DEFAULT_ID)
        for chunk in chunked(sorted(pks)):
            with transaction.atomic():
                self._delete_chunk(spec, chunk)

    def _delete_chunk(self, spec: ModelSpec, pks: list[int]) -> None:
        manager = spec.model._base_manager
        pks = list(manager.filter(pk__in=pks).values_list("pk", flat=True))
        if not pks:
            return
        for other, relation in referrers(spec.label):
            model_field = other.model._meta.get_field(relation.field)
            rows = other.model._base_manager.filter(
                **{f"{model_field.attname}__in": pks}
            )
            affected = list(rows.values_list("pk", flat=True))
            if not affected:
                continue
            goes_along = relation.rule in (REQUIRE, LINKS) or (
                relation.rule != DEFAULT and not model_field.null
            )
            if goes_along:
                for chunk in chunked(affected):
                    self._delete_chunk(other, chunk)
                continue
            value = spec.model.DEFAULT_ID if relation.rule == DEFAULT else None
            rows.update(**{model_field.attname: value})
            # The stored hash no longer describes the row.
            self._forget_row_state(other, affected)
            if other.indexed:
                self._note_index(other.label, affected)
            self._note_dependants(other, affected)
            self._touch_references(other, affected)

        self._note_dependants(spec, pks)
        self._touch_references(spec, pks)
        if spec.label == "references.Reference":
            self.stale_law_caches.update(
                manager.filter(pk__in=pks, law_id__isnull=False).values_list(
                    "law_id", flat=True
                )
            )
        for relation in spec.relations:
            if relation.rule == LINKS:
                attname = spec.model._meta.get_field(relation.field).attname
                self.orphan_candidates[relation.target].update(
                    manager.filter(pk__in=pks).values_list(attname, flat=True)
                )
        placeholders = ", ".join(["%s"] * len(pks))
        with connection.cursor() as cursor:
            # Plain SQL: no signals, and nothing Django would cascade to.
            cursor.execute(
                f"DELETE FROM {_quote(spec.table)} WHERE id IN ({placeholders})", pks
            )
        self._forget_row_state(spec, pks)
        if spec.indexed:
            self._note_index(spec.label, pks, deleted=True)
        self.deleted[spec.table] += len(pks)

    def _file_pks(self, spec: ModelSpec) -> Iterator[int]:
        """Primary keys in the rows file of a table, without parsing the rows."""
        name = rows_file(spec.table)
        if name not in self.manifest["files"]:
            return
        for line in read_lines(self.directory, name):
            match = _PK_PREFIX.match(line)
            if match is None:
                raise SnapshotError(f"{name} has a line that is not a record.")
            yield int(match.group(1))

    def _wanted_pks(self, spec: ModelSpec) -> Iterator[int]:
        """Every primary key the table should hold after this snapshot."""
        if spec.parent:
            return read_pks(self.directory, self.manifest, accepted_file(spec.table))
        return self._file_pks(spec)

    def _rows_to_remove(self) -> dict[str, list[int]]:
        """Rows that exist here and must not: per model label."""
        remove = {}
        for spec in EXPORTED:
            if not (self.full or spec.parent):
                continue
            if self.full and not spec.model._base_manager.exists():
                continue
            extra, _ = compare_sorted(iter_local_pks(spec), self._wanted_pks(spec))
            if extra:
                remove[spec.label] = extra
        return remove

    def _check_deletions(self, remove: dict[str, list[int]]) -> None:
        if self.full or self.force:
            return
        share = getattr(settings, "REPLICATION_MAX_DELETE_SHARE", 0.05)
        for label, pks in remove.items():
            total = spec_for(label).model._base_manager.count()
            if len(pks) > share * total:
                raise SnapshotError(
                    f"The delta would remove {len(pks)} of {total} rows of "
                    f"{label}, more than the limit of {share:.0%}. Nothing was "
                    "changed. Check the exporting server; apply with --force "
                    "if the removal is intended."
                )

    def _apply_deletes(self, remove: dict[str, list[int]]) -> None:
        announced = {}
        # Dependent tables first: fewer rows left for the cascade to find.
        for spec in reversed(EXPORTED):
            pks = set(
                read_pks(self.directory, self.manifest, tombstones_file(spec.table))
            )
            announced[spec.label] = pks
            self._delete(spec, pks)
        for label, pks in remove.items():
            spec = spec_for(label)
            unannounced = set(pks) - announced.get(label, set())
            if spec.placeholder is not None:
                unannounced.discard(spec.model.DEFAULT_ID)
            if unannounced and not self.full:
                self.unannounced[spec.table] = len(unannounced)
                self.alerts.append(
                    f"{len(unannounced)} rows of {label} were removed that no "
                    "delta announced (change capture missed them)"
                )
            self._delete(spec, pks)

    def _delete_orphans(self) -> None:
        """Remove rows that were public only through links that are gone."""
        for label, candidates in self.orphan_candidates.items():
            spec = spec_for(label)
            for chunk in chunked(sorted(candidates)):
                linked = set()
                for linking_label in spec.linked_from:
                    linking = spec_for(linking_label)
                    attname = next(
                        linking.model._meta.get_field(r.field).attname
                        for r in linking.relations
                        if r.target == label
                    )
                    linked.update(
                        linking.model._base_manager.filter(
                            **{f"{attname}__in": chunk}
                        ).values_list(attname, flat=True)
                    )
                self._delete(spec, set(chunk) - linked)

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def _prepare(self, spec: ModelSpec) -> dict:
        """SQL and converters for writing the rows of a table."""
        meta = spec.model._meta
        fields = exported_fields(spec)
        withheld = [meta.get_field(name) for name in spec.withheld]
        columns = [f.column for f in fields]
        insert_columns = ["id", *columns, *(f.column for f in withheld)]
        table = _quote(spec.table)
        return {
            "fields": fields,
            "self_columns": [
                meta.get_field(r.field).column
                for r in spec.relations
                if r.target == spec.label
            ],
            "neutral": [
                f.get_db_prep_save(neutral_value(f), connection) for f in withheld
            ],
            "insert": (
                f"INSERT INTO {table} ({', '.join(map(_quote, insert_columns))}) "
                f"VALUES ({', '.join(['%s'] * len(insert_columns))})"
            ),
            "update": (
                f"UPDATE {table} SET "
                f"{', '.join(f'{_quote(c)} = %s' for c in columns)} WHERE id = %s"
            ),
        }

    def _write_batch(self, spec: ModelSpec, plan: dict, records: list[dict]) -> list:
        """Write records in one transaction. Returns the deferred self-links."""
        pks = [record["pk"] for record in records]
        existing = set(
            spec.model._base_manager.filter(pk__in=pks).values_list("pk", flat=True)
        )
        inserts, updates, deferred, settled = [], [], [], []
        for record in records:
            values = []
            later = []
            for model_field in plan["fields"]:
                value = record["v"][model_field.column]
                if value is not None and model_field.column in plan["self_columns"]:
                    # May point to a row further down in the file.
                    later.append((model_field.column, value))
                    value = None
                values.append(
                    model_field.get_db_prep_save(
                        model_field.to_python(value), connection
                    )
                )
            if later:
                deferred.append((record["pk"], record["h"], later))
            else:
                settled.append(record)
            if record["pk"] in existing:
                updates.append([*values, record["pk"]])
            else:
                inserts.append([record["pk"], *values, *plan["neutral"]])
        with transaction.atomic():
            with connection.cursor() as cursor:
                if inserts:
                    cursor.executemany(plan["insert"], inserts)
                if updates:
                    cursor.executemany(plan["update"], updates)
            self._store_row_state(spec, [(r["pk"], r["h"]) for r in settled])
            # A row whose self-link is still to come keeps no hash, so an
            # interrupted run writes it again.
            self._forget_row_state(spec, [pk for pk, _, _ in deferred])
            if spec.indexed:
                self._note_index(spec.label, pks)
            self._note_dependants(spec, pks)
            self._touch_references(spec, pks)
        self.written[spec.table] += len(records)
        return deferred

    def _store_row_state(self, spec: ModelSpec, states: list[tuple[int, str]]):
        if not states:
            return
        RowState.objects.filter(
            tbl=spec.table, pk_value__in=[pk for pk, _ in states]
        ).delete()
        RowState.objects.bulk_create(
            RowState(tbl=spec.table, pk_value=pk, row_hash=row_hash)
            for pk, row_hash in states
        )

    def _write_safely(self, spec, plan, records, parked) -> list:
        """Write a batch; on a constraint error fall back to single rows."""
        try:
            return self._write_batch(spec, plan, records)
        except IntegrityError:
            deferred = []
            for record in records:
                try:
                    deferred += self._write_batch(spec, plan, [record])
                except IntegrityError as error:
                    parked.append((record, str(error)))
            return deferred

    def _write_table(self, spec: ModelSpec) -> None:
        plan = self._prepare(spec)
        parked, deferred = [], []
        for batch in chunked(
            read_records(self.directory, self.manifest, spec.table), BATCH_SIZE
        ):
            known = dict(
                RowState.objects.filter(
                    tbl=spec.table, pk_value__in=[r["pk"] for r in batch]
                ).values_list("pk_value", "row_hash")
            )
            changed = [r for r in batch if known.get(r["pk"]) != r["h"]]
            self.unchanged[spec.table] += len(batch) - len(changed)
            if changed:
                deferred += self._write_safely(spec, plan, changed, parked)
        deferred += self._write_parked(spec, plan, parked)
        self._write_self_links(spec, deferred)

    def _write_parked(self, spec: ModelSpec, plan: dict, parked: list) -> list:
        """Write the rows that hit a unique constraint in their batch.

        A row can collide with a row further down in the file that gives up
        the value it wants (a slug that moved from one case to another).
        Once the file is through, such rows go in; chains of them need
        several rounds. What is left are rows that block each other, e.g.
        two cases that swapped slugs: those get placeholder values first.
        """
        deferred = []
        while parked:
            still = []
            for record, _ in parked:
                try:
                    deferred += self._write_batch(spec, plan, [record])
                except IntegrityError as error:
                    still.append((record, str(error)))
            if len(still) == len(parked):
                break
            parked = still
        if not parked:
            return deferred
        try:
            with transaction.atomic():
                self._vacate_unique_values(spec, [r["pk"] for r, _ in parked])
                deferred += self._write_batch(spec, plan, [r for r, _ in parked])
        except IntegrityError:
            for record, error in parked:
                self.failed.append(f"{spec.table} #{record['pk']}: {error}")
        return deferred

    def _vacate_unique_values(self, spec: ModelSpec, pks: list[int]) -> None:
        """Give rows a placeholder in one text column of each unique key."""
        meta = spec.model._meta
        groups = [[f.name] for f in meta.concrete_fields if f.unique]
        groups += [list(group) for group in meta.unique_together]
        groups += [list(c.fields) for c in meta.total_unique_constraints]
        table = _quote(spec.table)
        with connection.cursor() as cursor:
            for group in groups:
                for name in group:
                    model_field = meta.get_field(name)
                    if (
                        model_field.get_internal_type() in ("CharField", "SlugField")
                        and (model_field.max_length or 0) >= 24
                    ):
                        cursor.executemany(
                            f"UPDATE {table} SET {_quote(model_field.column)} = %s "
                            "WHERE id = %s",
                            [(f"~{pk}~", pk) for pk in pks],
                        )
                        break

    def _write_self_links(self, spec: ModelSpec, deferred: list) -> None:
        """Second pass: links between rows of the same table."""
        table = _quote(spec.table)
        for batch in chunked(deferred, BATCH_SIZE):
            done = []
            for pk, row_hash, links in batch:
                assignments = ", ".join(f"{_quote(column)} = %s" for column, _ in links)
                try:
                    with transaction.atomic():
                        with connection.cursor() as cursor:
                            cursor.execute(
                                f"UPDATE {table} SET {assignments} WHERE id = %s",
                                [*(value for _, value in links), pk],
                            )
                    done.append((pk, row_hash))
                except IntegrityError as error:
                    self.failed.append(f"{spec.table} #{pk}: {error}")
            with transaction.atomic():
                self._store_row_state(spec, done)

    # ------------------------------------------------------------------
    # After the data
    # ------------------------------------------------------------------

    def _check_counts(self) -> dict:
        counts = {}
        for spec in EXPORTED:
            if not (self.full or spec.parent):
                continue
            local = spec.model._base_manager.count()
            counts[spec.table] = local
            if self.full:
                wanted = self.manifest["tables"][spec.table]["rows"]
            else:
                wanted = self.manifest["parents"][spec.table]["count"]
            if spec.parent:
                _, missing = compare_sorted(
                    iter_local_pks(spec), self._wanted_pks(spec)
                )
                if missing:
                    self.alerts.append(
                        f"{missing} public rows of {spec.label} are missing "
                        "here (a delta did not carry them)"
                    )
            if local != wanted:
                self.alerts.append(
                    f"{spec.table} has {local} rows, the snapshot says {wanted}"
                )
        return counts

    def _clear_caches(self) -> None:
        for chunk in chunked(self.touched_references):
            self.stale_law_caches.update(
                spec_for("references.Reference")
                .model._base_manager.filter(pk__in=chunk, law_id__isnull=False)
                .values_list("law_id", flat=True)
            )
        keys = [LAW_CITATION_CACHE_KEY % pk for pk in self.stale_law_caches]
        keys.append(PLATFORM_INFO_CACHE_KEY)
        try:
            for chunk in chunked(keys):
                cache.delete_many(chunk)
        except Exception:  # the cache is never a reason to fail a sync
            logger.warning("Could not clear data caches", exc_info=True)

    def _save_state(self, summary: dict) -> None:
        manifest = self.manifest
        ReplicationState.objects.update_or_create(
            role=ReplicationState.APPLY,
            defaults={
                "lineage": manifest["lineage"],
                "sequence": manifest["sequence"],
                "snapshot_time": parse_datetime(manifest["snapshot_time"]),
                "finished_at": timezone.now(),
                "details": {
                    "kind": manifest["kind"],
                    "export_id": manifest.get("export_id"),
                    # What the exporting server runs: the release to follow.
                    "source": {
                        key: manifest.get(key)
                        for key in ("oldp_version", "git_sha", "image_digest")
                    },
                    "written": summary["written_total"],
                    "deleted": summary["deleted_total"],
                    "alerts": summary["alerts"],
                },
            },
        )

    def run(self) -> dict:
        """Check and apply the snapshot.

        Returns:
            A summary: counts per table, alerts, and what the search step
            has to do.

        Raises:
            SnapshotError: If the snapshot is refused, or rows could not be
                written. The position in the sequence is then unchanged.
        """
        started = time.monotonic()
        self._check_server()
        self.manifest = read_manifest(self.directory)
        self.full = self.manifest["kind"] == FULL
        self._check_manifest()
        self._check_sequence()
        remove = self._rows_to_remove()
        self._check_deletions(remove)

        self._apply_deletes(remove)
        for spec in EXPORTED:
            self._write_table(spec)
        self._delete_orphans()
        if self.failed:
            raise SnapshotError(
                f"{len(self.failed)} rows could not be written; the snapshot "
                "is not marked as applied. First: " + "; ".join(self.failed[:5])
            )

        counts = self._check_counts()
        if self.full:
            PendingIndex.objects.all().delete()
        # Triggers are not meant to be installed on a replica; if they are,
        # their entries describe this apply run and nothing else.
        DirtyRow.objects.all().delete()
        self._clear_caches()
        summary = {
            "kind": self.manifest["kind"],
            "lineage": self.manifest["lineage"],
            "sequence": self.manifest["sequence"],
            "snapshot_time": self.manifest["snapshot_time"],
            "written": dict(self.written),
            "unchanged": dict(self.unchanged),
            "deleted": dict(self.deleted),
            "unannounced_deletes": dict(self.unannounced),
            "written_total": sum(self.written.values()),
            "deleted_total": sum(self.deleted.values()),
            "row_counts": counts,
            "alerts": self.alerts,
            # full: build the search index anew; pending: work off PendingIndex.
            "search": "full" if self.full else "pending",
            "pending_index": PendingIndex.objects.count(),
            "seconds": round(time.monotonic() - started, 1),
        }
        self._save_state(summary)
        logger.info(
            "Applied %s snapshot %s #%s: %d written, %d deleted, %d alerts",
            summary["kind"],
            summary["lineage"],
            summary["sequence"],
            summary["written_total"],
            summary["deleted_total"],
            len(self.alerts),
        )
        return summary


def apply_snapshot(directory, force: bool = False) -> dict:
    """Apply the snapshot in ``directory`` to this replica's database.

    Args:
        directory: A snapshot directory whose manifest signature was
            verified by the caller.
        force: Apply although the delta removes more rows than
            ``REPLICATION_MAX_DELETE_SHARE`` allows.

    Returns:
        The summary of :meth:`Applier.run`.

    Raises:
        SnapshotError: If the snapshot is refused or could not be applied.
    """
    return Applier(directory, force=force).run()
