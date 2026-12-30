"""What the apply step refuses, and that it can be repeated."""

import gzip
import json
from io import StringIO
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.urls import reverse
from django.utils.dateparse import parse_datetime

import oldp
from oldp.apps.cases.models import Case
from oldp.apps.snapshots import triggers
from oldp.apps.snapshots.apply import apply_snapshot, compare_sorted
from oldp.apps.snapshots.export import confirm_export, export_delta, export_full
from oldp.apps.snapshots.models import (
    DirtyRow,
    PendingIndex,
    RowState,
    SnapshotState,
)
from oldp.apps.snapshots.snapshot import SnapshotError
from oldp.apps.snapshots.status import snapshot_status
from oldp.apps.snapshots.tests.servers import SyncTestCase
from oldp.utils.replica_testing import replica_overrides


def edit_manifest(directory, **changes):
    path = Path(directory) / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest.update(changes)
    path.write_text(json.dumps(manifest))


class ApplyRefusalTests(SyncTestCase):
    def exported_delta(self, confirm=True) -> str:
        directory = self.new_dir()
        export_delta(directory)
        if confirm:
            confirm_export(directory)
        return directory

    def assertRefused(self, directory, message, **options):
        with self.servers.replica():
            before = Case.objects.count()
            state = SnapshotState.objects.filter(role="apply").first()
            with self.assertRaisesMessage(SnapshotError, message):
                apply_snapshot(directory, **options)
            # Refused means untouched.
            self.assertEqual(Case.objects.count(), before)
            after = SnapshotState.objects.filter(role="apply").first()
            self.assertEqual(after and after.sequence, state and state.sequence)

    def test_only_on_a_replica(self):
        directory = self.new_dir()
        export_full(directory)
        confirm_export(directory)
        self.servers.switch("replica")

        with self.assertRaisesMessage(SnapshotError, "replica only"):
            apply_snapshot(directory)

    def test_never_into_a_database_that_exports(self):
        directory = self.new_dir()
        export_full(directory)
        confirm_export(directory)

        # Still on the exporting side, with replica mode switched on by mistake.
        with override_settings(REPLICA_MODE=True):
            with self.assertRaisesMessage(SnapshotError, "exports snapshots"):
                apply_snapshot(directory)
        self.assertEqual(Case.objects.count(), 5)

    def test_delta_before_a_full_snapshot(self):
        directory = self.new_dir()
        export_full(directory)
        confirm_export(directory)

        self.assertRefused(self.exported_delta(), "cannot be the first")

    def test_full_snapshot_twice(self):
        directory = self.new_dir()
        export_full(directory)
        confirm_export(directory)
        with self.servers.replica():
            apply_snapshot(directory)

        self.assertRefused(directory, "already holds lineage")

    def test_gap_in_the_sequence(self):
        self.seed()
        self.exported_delta()  # 1 never reaches the replica

        self.assertRefused(self.exported_delta(), "#1 is next")

    def test_delta_that_was_applied_before(self):
        self.seed()
        directory = self.exported_delta()
        with self.servers.replica():
            apply_snapshot(directory)

        self.assertRefused(directory, "#2 is next")

    def test_other_lineage(self):
        self.seed()
        directory = self.exported_delta()
        edit_manifest(directory, lineage="11111111-2222-3333-4444-555555555555")

        self.assertRefused(directory, "has to be rebuilt")

    def test_file_that_was_changed(self):
        self.seed()
        Case.objects.filter(pk=1).update(title="Changed")
        directory = self.exported_delta()
        path = Path(directory) / "rows/cases_case.jsonl.gz"
        record = json.loads(gzip.decompress(path.read_bytes()))
        record["v"]["title"] = "Tampered"
        path.write_bytes(gzip.compress(json.dumps(record).encode()))

        self.assertRefused(directory, "does not match the hash")

    def test_file_that_is_missing_or_extra(self):
        self.seed()
        Case.objects.filter(pk=1).update(title="Changed")
        directory = self.exported_delta()
        extra = Path(directory) / "rows/auth_user.jsonl.gz"
        extra.write_bytes(gzip.compress(b"{}"))

        self.assertRefused(directory, "not listed in the manifest")

        extra.unlink()
        (Path(directory) / "rows/cases_case.jsonl.gz").unlink()

        self.assertRefused(directory, "missing")

    def test_file_name_that_leaves_the_directory(self):
        self.seed()
        directory = self.exported_delta()
        manifest = json.loads((Path(directory) / "manifest.json").read_text())
        manifest["files"]["../outside.gz"] = {
            "sha256": "0" * 64,
            "bytes": 1,
            "lines": 1,
        }
        edit_manifest(directory, files=manifest["files"])

        self.assertRefused(directory, "leaves the snapshot directory")

    def test_other_migration_state(self):
        self.seed()
        directory = self.exported_delta()
        manifest = json.loads((Path(directory) / "manifest.json").read_text())
        manifest["migrations"]["cases"] = "9999_from_the_future"
        edit_manifest(directory, migrations=manifest["migrations"])

        self.assertRefused(directory, "another migration state")

    def test_other_columns(self):
        self.seed()
        directory = self.exported_delta()
        manifest = json.loads((Path(directory) / "manifest.json").read_text())
        manifest["tables"]["cases_case"]["columns"].append("raw")
        edit_manifest(directory, tables=manifest["tables"])

        self.assertRefused(directory, "other tables or columns")

    def test_other_format(self):
        self.seed()
        directory = self.exported_delta()
        edit_manifest(directory, format=99)

        self.assertRefused(directory, "format 99")

    def test_mass_deletion_needs_force(self):
        self.seed()
        self.servers.settings = {"SNAPSHOT_MAX_DELETE_SHARE": 0.3}
        Case.objects.filter(pk=1).update(review_status="pending")
        self.sync()  # one of four cases: within the limit

        Case.objects.filter(pk__in=[3, 1888]).update(review_status="pending")
        directory = self.exported_delta()

        self.assertRefused(directory, "would remove 2 of 3 rows of cases.Case")
        with self.servers.replica():
            summary = apply_snapshot(directory, force=True)
        self.assertEqual(summary["deleted"]["cases_case"], 2)
        self.assertInSync()


class ApplyRepeatTests(SyncTestCase):
    def test_applying_again_after_an_interruption_changes_nothing(self):
        self.seed()
        Case.objects.filter(pk=1).update(title="Changed")
        Case.objects.get(pk=3).delete()
        directory = self.new_dir()
        export_delta(directory)
        confirm_export(directory)
        with self.servers.replica():
            first = apply_snapshot(directory)
            # As if the run had died before it recorded its position.
            SnapshotState.objects.filter(role="apply").update(sequence=0)
            second = apply_snapshot(directory)

        self.assertEqual(first["written_total"], 1)
        self.assertEqual(second["written_total"], 0)
        self.assertEqual(second["unchanged"]["cases_case"], 1)
        self.assertEqual(second["deleted_total"], 0)
        self.assertEqual(second["alerts"], [])
        self.assertInSync()

    def test_row_that_was_changed_on_the_replica_is_not_trusted(self):
        self.seed()
        with self.servers.replica():
            Case.objects.filter(pk=1).update(title="Edited by hand")
            # The hash of the row is forgotten with it.
            RowState.objects.filter(tbl="cases_case", pk_value=1).delete()
        Case.objects.filter(pk=1).update(abstract="Changed upstream")

        self.sync()

        self.assertInSync()

    def test_dirty_entries_on_a_replica_are_dropped(self):
        self.seed()
        Case.objects.filter(pk=1).update(title="Changed")

        self.sync()

        with self.servers.replica():
            self.assertEqual(DirtyRow.objects.count(), 0)

    def test_data_caches_are_cleared(self):
        self.seed()
        with self.settings(**replica_overrides()):
            cache.set("citing_case_ids:law:2", [1888])
            cache.set("citing_case_ids:law:777", [1])
            cache.set("mcp:platform_info:v2", {"cases": 4})
            # Reference 1 of case 1888 cites law 2.
            Case.objects.filter(pk=1888).update(review_status="pending")

            self.sync()

            self.assertIsNone(cache.get("citing_case_ids:law:2"))
            self.assertIsNone(cache.get("mcp:platform_info:v2"))
            # Other entries stay: the cache is not flushed.
            self.assertEqual(cache.get("citing_case_ids:law:777"), [1])

    def test_pending_index_survives_the_next_delta(self):
        self.seed()
        Case.objects.filter(pk=1).update(title="First")
        self.sync()
        Case.objects.filter(pk=3).update(title="Second")
        self.sync()

        with self.servers.replica():
            self.assertEqual(
                set(PendingIndex.objects.values_list("pk_value", flat=True)), {1, 3}
            )


class CommandTests(SyncTestCase):
    def test_commands_from_seed_to_delta(self):
        seed = self.new_dir()
        out = StringIO()
        with self.assertRaisesMessage(CommandError, "Pass --full"):
            call_command("export_public_snapshot", seed, stdout=out)
        call_command("export_public_snapshot", seed, "--full", stdout=out)
        self.assertEqual(json.loads(out.getvalue())["sequence"], 0)
        call_command("snapshot_confirm", seed, stdout=StringIO())
        with self.assertRaisesMessage(CommandError, "--new-lineage"):
            call_command("export_public_snapshot", self.new_dir(), "--full")

        Case.objects.filter(pk=1).update(title="Changed")
        delta = self.new_dir()
        summary_file = f"{self.directory}/export.json"
        call_command(
            "export_public_delta", delta, summary_file=summary_file, stdout=StringIO()
        )
        self.assertEqual(
            json.loads(Path(summary_file).read_text())["rows"], {"cases_case": 1}
        )
        call_command("snapshot_confirm", delta, stdout=StringIO())

        with self.servers.replica():
            out = StringIO()
            call_command("apply_public_snapshot", seed, stdout=out)
            self.assertEqual(json.loads(out.getvalue())["search"], "full")
            out = StringIO()
            call_command("apply_public_snapshot", delta, stdout=out)
            self.assertEqual(json.loads(out.getvalue())["written_total"], 1)
            with self.assertRaisesMessage(CommandError, "is next"):
                call_command("apply_public_snapshot", delta, stdout=StringIO())
        self.assertInSync()

    def test_delta_without_a_confirmed_seed(self):
        with self.assertRaisesMessage(CommandError, "No confirmed full snapshot"):
            call_command("export_public_delta", self.new_dir())

        seed = self.new_dir()
        call_command("export_public_snapshot", seed, "--full", stdout=StringIO())

        with self.assertRaisesMessage(CommandError, "No confirmed full snapshot"):
            call_command("export_public_delta", self.new_dir())

    def test_export_into_a_directory_with_files(self):
        directory = self.new_dir()
        Path(directory).mkdir()
        (Path(directory) / "left-over").write_text("x")

        with self.assertRaisesMessage(CommandError, "is not empty"):
            call_command("export_public_snapshot", directory, "--full")

    def test_trial_export_without_triggers(self):
        triggers.drop()

        with self.assertRaisesMessage(CommandError, "do not match the spec"):
            call_command("export_public_snapshot", self.new_dir(), "--full")
        out = StringIO()
        call_command(
            "export_public_snapshot",
            self.new_dir(),
            "--full",
            "--allow-missing-triggers",
            stdout=out,
        )
        self.assertEqual(json.loads(out.getvalue())["parents"]["cases_case"], 4)

    def test_alerts_give_exit_code_3(self):
        self.seed()
        triggers.drop()
        Case.objects.get(pk=3).delete()
        triggers.install()
        delta = self.new_dir()
        export_delta(delta)
        confirm_export(delta)

        with self.servers.replica():
            out = StringIO()
            with self.assertRaises(SystemExit) as raised:
                call_command("apply_public_snapshot", delta, stdout=out)
            self.assertEqual(raised.exception.code, 3)
            self.assertEqual(len(json.loads(out.getvalue())["alerts"]), 1)
            # Applied all the same.
            self.assertEqual(SnapshotState.objects.get(role="apply").sequence, 1)

    def test_new_lineage(self):
        first, _ = self.seed()
        directory = self.new_dir()

        second = export_full(directory, new_lineage=True)

        self.assertNotEqual(first["lineage"], second["lineage"])
        self.assertEqual(second["sequence"], 0)


class CompareSortedTests(SyncTestCase):
    fixtures = []

    def test_compare_sorted(self):
        self.assertEqual(compare_sorted([1, 2, 3], [1, 2, 3]), ([], 0))
        self.assertEqual(compare_sorted([1, 2, 3, 9], [2, 4, 5]), ([1, 3, 9], 2))
        self.assertEqual(compare_sorted([], [1, 2]), ([], 2))
        self.assertEqual(compare_sorted([1, 2], []), ([1, 2], 0))


class StatusTests(SyncTestCase):
    def test_status_on_both_sides(self):
        out = StringIO()
        call_command("snapshot_status", stdout=out)
        status = json.loads(out.getvalue())
        self.assertIsNone(status["export"])
        self.assertIsNone(status["apply"])
        self.assertTrue(status["triggers"]["complete"])

        self.seed()
        Case.objects.filter(pk=1).update(title="Changed")
        directory = self.new_dir()
        manifest = export_delta(directory)

        status = snapshot_status()
        # What a deployment compares before it applies a snapshot.
        self.assertEqual(status["migrations"], manifest["migrations"])
        self.assertIn("cases", status["migrations"])
        self.assertEqual(status["export"]["sequence"], 0)
        self.assertEqual(status["unconfirmed_export"]["sequence"], 1)
        self.assertEqual(
            status["unconfirmed_export"]["export_id"], manifest["export_id"]
        )
        self.assertEqual(status["dirty_entries"], 1)
        self.assertEqual(status["dirty_entries_claimed"], 1)

        confirm_export(directory)
        with self.servers.replica():
            apply_snapshot(directory)
            status = snapshot_status()
            self.assertIsNone(status["export"])
            self.assertEqual(status["apply"]["sequence"], 1)
            self.assertEqual(
                status["apply"]["details"]["source"]["oldp_version"], oldp.__version__
            )
            self.assertEqual(status["pending_index"], {"changed": 1, "deleted": 0})

    def test_version_endpoint_tells_how_current_a_replica_is(self):
        url = reverse("api-version")
        self.client.force_login(
            get_user_model().objects.create_superuser("root", "root@example.com")
        )
        self.assertIsNone(self.client.get(url).json()["data"])

        manifest, _ = self.seed()

        with self.servers.replica():
            data = self.client.get(url).json()["data"]
        self.assertEqual(data["lineage"], manifest["lineage"])
        self.assertEqual(data["sequence"], 0)
        self.assertEqual(
            parse_datetime(data["snapshot_time"]),
            parse_datetime(manifest["snapshot_time"]),
        )
        self.assertIn("applied_at", data)
        # The exporting server does not publish where its export stands.
        self.assertIsNone(self.client.get(url).json()["data"])
