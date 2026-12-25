"""Read public rows as export records, according to ``public_spec``.

A record is what a snapshot file holds for one row::

    {"pk": 12, "h": "<hash of v>", "v": {"<column>": <value>, ...}}

``v`` has the exported columns only. Foreign keys to rows that are not
public are already rewritten in it (NULL or the default row), so a replica
never learns that a hidden row exists.
"""

import datetime
import hashlib
import json
from collections import Counter
from collections.abc import Iterable, Iterator
from decimal import Decimal

from django.db.models import Exists, OuterRef, Q

from oldp.apps.snapshots.public_spec import (
    DEFAULT,
    NULL,
    REQUIRE,
    ModelSpec,
    neutral_value,
    spec_for,
)

#: Rows per database query when reading and when writing.
CHUNK_SIZE = 2000


def chunked(values: Iterable, size: int = CHUNK_SIZE) -> Iterator[list]:
    """Yield lists of at most ``size`` items."""
    chunk = []
    for value in values:
        chunk.append(value)
        if len(chunk) >= size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def public_q(spec: ModelSpec, prefix: str = "") -> Q:
    """The condition under which a row of ``spec`` is public.

    Args:
        spec: The model's spec.
        prefix: Lookup path from the queried model to this one, ending in
            ``__``, when the condition is applied through a relation.
    """
    condition = Q(
        **{f"{prefix}{name}": value for name, value in spec.visible_when.items()}
    )
    for relation in spec.relations:
        if relation.rule == REQUIRE:
            condition &= public_q(
                spec_for(relation.target), f"{prefix}{relation.field}__"
            )
    if spec.linked_from:
        linked = Q()
        for label in spec.linked_from:
            linking = spec_for(label)
            link_field = next(
                r.field for r in linking.relations if r.target == spec.label
            )
            rows = linking.model._base_manager.filter(
                public_q(linking), **{link_field: OuterRef(f"{prefix}pk")}
            )
            linked |= Q(Exists(rows))
        condition &= linked
    return condition


def public_queryset(spec: ModelSpec):
    """All public rows of the model."""
    return spec.model._base_manager.filter(public_q(spec))


def public_pks(spec: ModelSpec, pks: Iterable[int]) -> set[int]:
    """Those of ``pks`` that are public rows of the model."""
    found = set()
    for chunk in chunked(pks):
        found.update(
            public_queryset(spec).filter(pk__in=chunk).values_list("pk", flat=True)
        )
    return found


def iter_public_pks(spec: ModelSpec) -> Iterator[int]:
    """All public primary keys of the model, ascending, read in chunks."""
    last = 0
    while True:
        chunk = list(
            public_queryset(spec)
            .filter(pk__gt=last)
            .order_by("pk")
            .values_list("pk", flat=True)[: CHUNK_SIZE * 10]
        )
        if not chunk:
            return
        yield from chunk
        last = chunk[-1]


def exported_fields(spec: ModelSpec) -> list:
    """The model fields that are exported, in the order of the spec."""
    meta = spec.model._meta
    return [meta.get_field(name) for name in spec.fields]


def export_value(model_field, value):
    """Turn the value of a column into what a snapshot holds for it.

    A timestamp is exported as its day, in UTC: ``2026-12-25``. When exactly
    a row was created, changed or processed stays on the exporting server. A
    replica stores the day at midnight UTC, because the column is a
    timestamp there as well.

    Args:
        model_field: The model field of the column.
        value: The value as read from the database.

    Returns:
        A value that JSON can hold.
    """
    if isinstance(value, datetime.datetime):
        if value.tzinfo is not None:
            value = value.astimezone(datetime.timezone.utc)
        return value.date().isoformat()
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def import_value(model_field, value):
    """Turn a value from a snapshot into the Python value of its column.

    The opposite of :func:`export_value`: the day of a timestamp column
    becomes midnight UTC of that day.
    """
    if (
        isinstance(value, str)
        and len(value) == 10
        and model_field.get_internal_type() == "DateTimeField"
    ):
        day = datetime.date.fromisoformat(value)
        return datetime.datetime(
            day.year, day.month, day.day, tzinfo=datetime.timezone.utc
        )
    return model_field.to_python(value)


def row_hash(values: dict) -> str:
    """Hash of a record's values: the same values always give the same hash."""
    text = json.dumps(values, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def make_record(pk: int, values: dict) -> dict:
    """Build the record of a row from its exported values."""
    return {"pk": pk, "h": row_hash(values), "v": values}


class RowReader:
    """Reads rows of exported models and counts what it had to rewrite.

    Attributes:
        dangling: For every relation, how many exported rows pointed to a
            row that is not public, e.g. ``{"cases.Case.court": 3}``.
        placeholders: Labels of the models whose default row was replaced by
            its placeholder.
    """

    def __init__(self):
        self.dangling = Counter()
        self.placeholders = set()

    def _rewrite_relations(self, spec: ModelSpec, rows: list[dict]) -> None:
        """Apply the NULL and DEFAULT rules to the rows, in place."""
        for relation in spec.relations:
            if relation.rule not in (NULL, DEFAULT):
                continue
            column = spec.model._meta.get_field(relation.field).column
            target = spec_for(relation.target)
            targets = {row[column] for row in rows if row[column] is not None}
            if not targets:
                continue
            visible = public_pks(target, targets)
            default_id = getattr(target.model, "DEFAULT_ID", None)
            if target.placeholder is not None:
                # The default row always exists on a replica.
                visible.add(default_id)
            for row in rows:
                if row[column] is None or row[column] in visible:
                    continue
                row[column] = default_id if relation.rule == DEFAULT else None
                self.dangling[f"{spec.label}.{relation.field}"] += 1

    def _records(self, spec: ModelSpec, queryset) -> list[dict]:
        fields = exported_fields(spec)
        columns = [model_field.column for model_field in fields]
        attnames = [model_field.attname for model_field in fields]
        by_column = dict(zip(columns, fields))
        rows = []
        pks = []
        # values_list selects the listed columns only: a withheld column is
        # never read from the database.
        for pk, *values in queryset.values_list("pk", *attnames):
            pks.append(pk)
            rows.append(dict(zip(columns, values)))
        self._rewrite_relations(spec, rows)
        return [
            make_record(
                pk,
                {
                    column: export_value(by_column[column], row[column])
                    for column in columns
                },
            )
            for pk, row in zip(pks, rows)
        ]

    def placeholder_record(self, spec: ModelSpec) -> dict:
        """The record that stands in for a default row that is not public."""
        values = {}
        for model_field in exported_fields(spec):
            if model_field.name in spec.placeholder:
                value = spec.placeholder[model_field.name]
            elif (
                model_field.get_internal_type() == "DateTimeField"
                and not model_field.null
            ):
                # Fixed, so that the placeholder's hash never changes.
                value = datetime.datetime(2000, 1, 1, tzinfo=datetime.timezone.utc)
            else:
                value = neutral_value(model_field)
            values[model_field.column] = export_value(model_field, value)
        self.placeholders.add(spec.label)
        return make_record(spec.model.DEFAULT_ID, values)

    def iter_all(self, spec: ModelSpec) -> Iterator[dict]:
        """Yield the records of all public rows, by ascending primary key.

        The default row of a model with a placeholder is always among them.
        """
        default_id = spec.model.DEFAULT_ID if spec.placeholder is not None else None
        default_seen = False
        last = 0
        while True:
            chunk = self._records(
                spec,
                public_queryset(spec).filter(pk__gt=last).order_by("pk")[:CHUNK_SIZE],
            )
            if not chunk:
                break
            for record in chunk:
                if default_id is not None and not default_seen:
                    if record["pk"] == default_id:
                        default_seen = True
                    elif record["pk"] > default_id:
                        default_seen = True
                        yield self.placeholder_record(spec)
                yield record
            last = chunk[-1]["pk"]
        if default_id is not None and not default_seen:
            yield self.placeholder_record(spec)

    def iter_selected(
        self, spec: ModelSpec, pks: Iterable[int]
    ) -> Iterator[tuple[int, dict | None]]:
        """Yield ``(pk, record)`` for the given rows, ``None`` for a hidden one.

        A row that does not exist, or exists and is not public, gives
        ``None``: the caller writes a tombstone. The default row of a model
        with a placeholder gives the placeholder instead.
        """
        default_id = spec.model.DEFAULT_ID if spec.placeholder is not None else None
        for chunk in chunked(sorted(pks)):
            records = {
                record["pk"]: record
                for record in self._records(
                    spec, public_queryset(spec).filter(pk__in=chunk).order_by("pk")
                )
            }
            for pk in chunk:
                record = records.get(pk)
                if record is None and pk == default_id:
                    record = self.placeholder_record(spec)
                yield pk, record
