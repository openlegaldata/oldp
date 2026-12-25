"""Change capture: database triggers that record which rows changed.

The export of deltas (docs/replication.md) must learn of every change to an
exported table, whichever code made it: ``save()``, ``bulk_update``, a
queryset ``update()``, raw SQL or a one-off script. Timestamps cannot tell
(bulk writes skip ``auto_now``, the reference tables have none, a deleted
row leaves nothing to select). So each exported table gets three triggers
that note the primary key of a changed row in ``replication_dirty``.

The triggers are generated from ``public_spec`` and kept deliberately
simple: each one is a single ``INSERT`` into the dirty table.

- Insert and delete record the row.
- Update records the row only if an **exported** column changed. Jobs that
  rewrite a column with the value it already has (``update_citing_counts``
  does that for every cited case) would otherwise mark their whole table as
  changed on every run. A change to a withheld column alone is of no
  interest to a replica either.
- Update also sets ``visibility_changed`` when a column changed that decides
  whether the row is public (``review_status``, an owning foreign key).

Supported: MariaDB/MySQL, and SQLite for development and tests.

A broken trigger blocks every write to its table. ``manage.py
replication_triggers drop`` is the kill switch.
"""

import logging
import re

from django.db import connection as default_connection

from oldp.apps.replication.public_spec import EXPORTED, ModelSpec
from oldp.apps.replication.rows import exported_fields

logger = logging.getLogger(__name__)

PREFIX = "repl_"
DIRTY_TABLE = "replication_dirty"
EVENTS = {"ai": "INSERT", "au": "UPDATE", "ad": "DELETE"}
_TEXT_TYPES = ("CharField", "TextField", "SlugField", "URLField", "EmailField")


class UnsupportedDatabase(Exception):
    """The database has no trigger dialect implemented here."""


def trigger_name(spec: ModelSpec, event: str) -> str:
    """Name of the trigger of a table for ``ai``, ``au`` or ``ad``."""
    return f"{PREFIX}{spec.table}_{event}"


def _dialect(connection) -> str:
    if connection.vendor in ("mysql", "sqlite"):
        return connection.vendor
    raise UnsupportedDatabase(
        f"Change capture is not implemented for {connection.vendor} databases."
    )


def _same(column: str, text: bool, dialect: str) -> str:
    """SQL that is true when the column has the same value before and after."""
    if dialect == "sqlite":
        return f'OLD."{column}" IS NEW."{column}"'
    if text:
        # The table's collation ignores case and trailing spaces; a change
        # in those is still a change.
        return f"BINARY OLD.`{column}` <=> BINARY NEW.`{column}`"
    return f"OLD.`{column}` <=> NEW.`{column}`"


def _comparisons(spec: ModelSpec, names, dialect: str) -> list[str]:
    meta = spec.model._meta
    comparisons = []
    for name in names:
        model_field = meta.get_field(name)
        text = model_field.get_internal_type() in _TEXT_TYPES
        comparisons.append(_same(model_field.column, text, dialect))
    return comparisons


def statements(spec: ModelSpec, connection=None) -> dict[str, str]:
    """The ``CREATE TRIGGER`` statements of one table, by trigger name."""
    connection = connection or default_connection
    dialect = _dialect(connection)
    table = spec.table
    exported = _comparisons(spec, spec.fields, dialect)
    visibility = _comparisons(spec, spec.visibility_fields(), dialect)
    changed = f"NOT ({' AND '.join(exported)})"

    if dialect == "mysql":
        flag = f"NOT ({' AND '.join(visibility)})" if visibility else "0"
        insert = (
            f"INSERT INTO `{DIRTY_TABLE}` (`tbl`, `pk_value`, `seq`, "
            "`visibility_changed`) "
        )
        bump = " ON DUPLICATE KEY UPDATE `seq` = `seq` + 1"
        bodies = {
            "ai": f"{insert}VALUES ('{table}', NEW.`id`, 1, 0){bump}",
            "au": (
                f"{insert}SELECT '{table}', NEW.`id`, 1, {flag} FROM DUAL "
                f"WHERE {changed}{bump}, `visibility_changed` = "
                "`visibility_changed` OR VALUES(`visibility_changed`)"
            ),
            "ad": f"{insert}VALUES ('{table}', OLD.`id`, 1, 0){bump}",
        }
        return {
            trigger_name(spec, event): (
                f"CREATE OR REPLACE TRIGGER `{trigger_name(spec, event)}` "
                f"AFTER {EVENTS[event]} ON `{table}` FOR EACH ROW {body}"
            )
            for event, body in bodies.items()
        }

    flag = f"NOT ({' AND '.join(visibility)})" if visibility else "0"
    insert = (
        f'INSERT INTO "{DIRTY_TABLE}" ("tbl", "pk_value", "seq", "visibility_changed") '
    )
    bump = ' ON CONFLICT("tbl", "pk_value") DO UPDATE SET "seq" = "seq" + 1'
    bodies = {
        "ai": ("", f"{insert}VALUES ('{table}', NEW.\"id\", 1, 0){bump}"),
        "au": (
            f" WHEN {changed}",
            f"{insert}VALUES ('{table}', NEW.\"id\", 1, {flag}){bump}, "
            '"visibility_changed" = "visibility_changed" OR '
            'excluded."visibility_changed"',
        ),
        "ad": ("", f"{insert}VALUES ('{table}', OLD.\"id\", 1, 0){bump}"),
    }
    return {
        trigger_name(spec, event): (
            f'CREATE TRIGGER "{trigger_name(spec, event)}" '
            f'AFTER {EVENTS[event]} ON "{table}" FOR EACH ROW{when} '
            f"BEGIN {body}; END"
        )
        for event, (when, body) in bodies.items()
    }


def expected(connection=None) -> dict[str, str]:
    """All trigger statements the spec asks for, by trigger name."""
    connection = connection or default_connection
    result = {}
    for spec in EXPORTED:
        # Fails early for a spec that names a field the model lacks.
        exported_fields(spec)
        result.update(statements(spec, connection))
    return result


def _normalize(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).strip().lower()


def _body(statement: str) -> str:
    """The part of a statement that the database reports back."""
    return _normalize(statement.split(" FOR EACH ROW", 1)[1])


def installed(connection=None) -> dict[str, str]:
    """The triggers of this module found in the database: name to body."""
    connection = connection or default_connection
    dialect = _dialect(connection)
    with connection.cursor() as cursor:
        if dialect == "mysql":
            cursor.execute(
                "SELECT TRIGGER_NAME, ACTION_STATEMENT "
                "FROM information_schema.TRIGGERS "
                "WHERE TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME LIKE %s",
                [PREFIX.replace("_", r"\_") + "%"],
            )
            return {name: _normalize(body) for name, body in cursor.fetchall()}
        cursor.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type = 'trigger' AND name LIKE %s ESCAPE '\\'",
            [PREFIX.replace("_", r"\_") + "%"],
        )
        return {name: _body(sql) for name, sql in cursor.fetchall()}


def status(connection=None) -> dict[str, list[str]]:
    """Compare the installed triggers with the spec.

    Returns:
        ``missing`` (in the spec, not in the database), ``outdated`` (the
        installed body differs from the spec's) and ``unexpected`` (in the
        database, not in the spec), each a sorted list of trigger names.
        All three empty means the change capture is complete.
    """
    connection = connection or default_connection
    wanted = {name: _body(sql) for name, sql in expected(connection).items()}
    found = installed(connection)
    return {
        "missing": sorted(set(wanted) - set(found)),
        "outdated": sorted(
            name for name in set(wanted) & set(found) if wanted[name] != found[name]
        ),
        "unexpected": sorted(set(found) - set(wanted)),
    }


def is_complete(connection=None) -> bool:
    """Whether every trigger of the spec is installed and up to date."""
    return not any(status(connection).values())


def drop(connection=None) -> list[str]:
    """Remove all triggers of this module. Returns the names removed."""
    connection = connection or default_connection
    names = sorted(installed(connection))
    quote = connection.ops.quote_name
    with connection.cursor() as cursor:
        for name in names:
            cursor.execute(f"DROP TRIGGER IF EXISTS {quote(name)}")
    if names:
        logger.warning("Dropped %d change-capture triggers", len(names))
    return names


def install(connection=None) -> list[str]:
    """Create or replace the triggers so that they match the spec.

    Triggers that the spec no longer asks for are removed. On MariaDB a
    trigger is replaced in one statement, so no write goes unrecorded while
    this runs.

    Returns:
        The names of the triggers that were created, replaced or removed.
    """
    connection = connection or default_connection
    dialect = _dialect(connection)
    wanted = expected(connection)
    state = status(connection)
    changed = state["missing"] + state["outdated"]
    quote = connection.ops.quote_name
    with connection.cursor() as cursor:
        for name in state["unexpected"]:
            cursor.execute(f"DROP TRIGGER IF EXISTS {quote(name)}")
        for name in changed:
            if dialect == "sqlite":
                cursor.execute(f"DROP TRIGGER IF EXISTS {quote(name)}")
            cursor.execute(wanted[name])
    done = sorted(changed + state["unexpected"])
    if done:
        logger.info("Installed or removed %d change-capture triggers", len(done))
    return done
