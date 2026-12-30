"""Test helper: an exporting server and a replica in one test database.

The sync involves two databases. The tests keep both in the one test
database and swap the contents of the tables: the side that is not active is
held in memory. Everything the sync reads or writes is swapped, so each side
sees only its own rows, change-capture entries and sequence position.
"""

import gzip
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from django.db import connection
from django.test import TransactionTestCase, override_settings

from oldp.apps.snapshots import triggers
from oldp.apps.snapshots.apply import apply_snapshot
from oldp.apps.snapshots.export import confirm_export, export_delta, export_full
from oldp.apps.snapshots.models import DirtyRow
from oldp.apps.snapshots.public_spec import EXPORTED, exported_tables
from oldp.apps.snapshots.rows import (
    RowReader,
    export_value,
    exported_fields,
    make_record,
)

BOOK_KEEPING_TABLES = [
    "snapshots_rowstate",
    "snapshots_pendingindex",
    "snapshots_state",
    # Last: the triggers write to it while the other tables are swapped.
    "snapshots_dirty",
]

FIXTURES = [
    "locations/countries.json",
    "locations/states.json",
    "locations/cities.json",
    "courts/courts.json",
    "laws/laws.json",
    "laws/empty_bgb.json",
    "cases/cases.json",
    "cases/case_with_references.json",
    "references/markers.json",
]


class TwoServers:
    """Swaps the table contents between the sides ``prod`` and ``replica``."""

    def __init__(self):
        self.tables = [*exported_tables(), *BOOK_KEEPING_TABLES]
        self.current = "prod"
        self.settings = {"SNAPSHOT_MAX_DELETE_SHARE": 1.0}
        # The replica starts as a migrated database without data.
        self.stored = {"replica": {table: ([], []) for table in self.tables}}

    def switch(self, name: str) -> None:
        """Make ``name`` the side whose rows are in the database."""
        if name == self.current:
            return
        quote = connection.ops.quote_name
        with connection.constraint_checks_disabled(), connection.cursor() as cursor:
            saved = {}
            for table in self.tables:
                cursor.execute(f"SELECT * FROM {quote(table)}")
                columns = [column[0] for column in cursor.description]
                saved[table] = (columns, list(cursor.fetchall()))
            self.stored[self.current] = saved
            for table in self.tables:
                cursor.execute(f"DELETE FROM {quote(table)}")
            for table in self.tables:
                if table == "snapshots_dirty":
                    # Entries the triggers made while the tables were swapped.
                    cursor.execute(f"DELETE FROM {quote(table)}")
                columns, rows = self.stored[name][table]
                if rows:
                    cursor.executemany(
                        f"INSERT INTO {quote(table)} "
                        f"({', '.join(map(quote, columns))}) "
                        f"VALUES ({', '.join(['%s'] * len(columns))})",
                        rows,
                    )
        self.current = name

    @contextmanager
    def replica(self):
        """Run a block on the replica side, in replica mode."""
        self.switch("replica")
        try:
            # The fixtures are tiny: one removed case is a quarter of all.
            with override_settings(REPLICA_MODE=True, **self.settings):
                yield
        finally:
            self.switch("prod")


def table_state(spec) -> dict:
    """Hash of the exported columns of every row in a table, as it is."""
    fields = exported_fields(spec)
    state = {}
    rows = spec.model._base_manager.values_list("pk", *(f.attname for f in fields))
    for pk, *values in rows:
        record = make_record(
            pk, {f.column: export_value(f, v) for f, v in zip(fields, values)}
        )
        state[pk] = record["h"]
    return state


def snapshot_text(directory) -> str:
    """Everything a snapshot directory holds, decompressed, as one string."""
    parts = []
    for path in sorted(Path(directory).rglob("*")):
        if path.is_file():
            data = path.read_bytes()
            if path.suffix == ".gz":
                data = gzip.decompress(data)
            parts.append(data.decode("utf-8"))
    return "\n".join(parts)


class SyncTestCase(TransactionTestCase):
    """Base class: prod side with change capture, an empty replica side."""

    fixtures = FIXTURES

    def setUp(self):
        triggers.install()
        DirtyRow.objects.all().delete()
        self.servers = TwoServers()
        self.directory = tempfile.mkdtemp(prefix="snapshot-test-")
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        self._snapshots = 0

    def tearDown(self):
        self.servers.switch("prod")
        triggers.drop()

    def new_dir(self) -> str:
        """A fresh directory name for a snapshot."""
        self._snapshots += 1
        return f"{self.directory}/snapshot-{self._snapshots}"

    def seed(self):
        """Full export on prod, confirmed, applied on the replica."""
        directory = self.new_dir()
        manifest = export_full(directory)
        confirm_export(directory)
        with self.servers.replica():
            summary = apply_snapshot(directory)
        return manifest, summary

    def sync(self, force: bool = False):
        """Delta export on prod, confirmed, applied on the replica."""
        directory = self.new_dir()
        manifest = export_delta(directory)
        confirm_export(directory)
        with self.servers.replica():
            summary = apply_snapshot(directory, force=force)
        return manifest, summary

    def public_state(self) -> dict:
        """What a replica should hold: hashes of all public rows, per table."""
        reader = RowReader()
        return {
            spec.table: {r["pk"]: r["h"] for r in reader.iter_all(spec)}
            for spec in EXPORTED
        }

    def replica_state(self) -> dict:
        """What the replica holds: hashes of all its rows, per table."""
        with self.servers.replica():
            return {spec.table: table_state(spec) for spec in EXPORTED}

    def assertInSync(self):
        """The replica holds exactly the public rows with the public values."""
        expected = self.public_state()
        actual = self.replica_state()
        for table in expected:
            self.assertEqual(
                actual[table], expected[table], f"{table} differs on the replica"
            )
