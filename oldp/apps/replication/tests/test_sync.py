"""Export on one server, apply on another: the whole way of the data."""

import gzip
from pathlib import Path

from oldp.apps.cases.models import Case
from oldp.apps.courts.models import Court
from oldp.apps.replication.apply import apply_snapshot
from oldp.apps.replication.export import confirm_export, export_full
from oldp.apps.replication.models import PendingIndex, ReplicationState, RowState
from oldp.apps.replication.tests.servers import SyncTestCase
from oldp.apps.sources.models import Source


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


class SeedTests(SyncTestCase):
    def test_full_snapshot_round_trip(self):
        manifest, summary = self.seed()

        self.assertInSync()
        self.assertEqual(manifest["kind"], "full")
        self.assertEqual(manifest["sequence"], 0)
        self.assertEqual(summary["search"], "full")
        self.assertEqual(summary["alerts"], [])
        with self.servers.replica():
            # Case 2 of the fixtures is pending.
            self.assertEqual(
                set(Case.objects.values_list("pk", flat=True)), {1, 3, 1888, 1889}
            )
            state = ReplicationState.objects.get(role="apply")
            self.assertEqual(state.lineage, manifest["lineage"])
            self.assertEqual(state.sequence, 0)
            self.assertEqual(PendingIndex.objects.count(), 0)
            self.assertEqual(RowState.objects.filter(tbl="cases_case").count(), 4)

    def test_withheld_content_is_not_in_the_snapshot(self):
        secret = "SECRET-7f3a"
        Case.objects.filter(pk=1).update(
            raw=f"{secret} raw",
            review_note=f"{secret} note",
            source_url=f"https://example.org/{secret}",
            court_raw=f"{secret} court",
            pdf_url=f"https://example.org/{secret}.pdf",
            preceding_cases_raw=f"{secret} preceding",
            following_cases_raw=f"{secret} following",
        )
        # A case that is not accepted, with the marker in every text column.
        Case.objects.filter(pk=2).update(
            title=f"{secret} title", content=f"{secret} content", abstract=secret
        )
        Court.objects.filter(pk=2000).update(
            review_status="pending", description=f"{secret} court"
        )
        Source.objects.filter(pk=1).update(private=True, name=f"{secret} source")

        directory = self.new_dir()
        export_full(directory)

        self.assertNotIn(secret, snapshot_text(directory))

    def test_replica_holds_the_public_values_only(self):
        Case.objects.filter(pk=1).update(raw="<html>raw</html>", review_note="note")
        Court.objects.filter(pk=1167).update(image="courts/bverfg.png")

        self.seed()

        state = self.replica_state()
        self.assertEqual(len(state["cases_case"]), 4)
        self.assertEqual(len(state["laws_law"]), 914)
        self.assertEqual(len(state["references_reference"]), 4)
        with self.servers.replica():
            case = Case.objects.get(pk=1)
            self.assertIsNone(case.raw)
            self.assertEqual(case.review_note, "")
            self.assertFalse(case.source_url)
            self.assertIsNone(case.created_by_token_id)
            self.assertEqual(case.review_status, "accepted")
            self.assertFalse(Court.objects.get(pk=1167).image)

    def test_hidden_court_and_private_source_are_replaced(self):
        Court.objects.filter(pk=1167).update(review_status="pending")
        Source.objects.filter(pk=1).update(private=True, name="Internal crawler")

        manifest, _ = self.seed()

        self.assertInSync()
        self.assertEqual(manifest["dangling"], {"cases.Case.court": 1})
        self.assertEqual(manifest["placeholders"], ["sources.Source"])
        with self.servers.replica():
            self.assertFalse(Court.objects.filter(pk=1167).exists())
            self.assertEqual(Case.objects.get(pk=3).court_id, Court.DEFAULT_ID)
            source = Source.objects.get(pk=1)
            self.assertEqual(source.name, "unknown")
            self.assertTrue(source.private)

    def test_default_court_is_exported_even_if_not_accepted(self):
        Court.objects.filter(pk=1).update(
            review_status="rejected", name="Internal name", description="internal"
        )

        manifest, _ = self.seed()

        self.assertIn("courts.Court", manifest["placeholders"])
        with self.servers.replica():
            court = Court.objects.get(pk=1)
            self.assertEqual(court.name, "Unknown court")
            self.assertEqual(court.code, "unknown")
            self.assertEqual(Case.objects.get(pk=1).court_id, 1)

    def test_rows_that_exist_before_the_seed(self):
        # A migrated database can hold default rows, and rows of its own.
        directory = self.new_dir()
        export_full(directory)
        confirm_export(directory)

        with self.servers.replica():
            Source.objects.create(pk=1, name="Stale name", homepage="")
            Source.objects.create(pk=77, name="Not in the snapshot", homepage="")
            summary = apply_snapshot(directory)

        self.assertEqual(summary["deleted"], {"sources_source": 1})
        self.assertInSync()
