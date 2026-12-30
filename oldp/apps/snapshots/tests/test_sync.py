"""Export on one server, apply on another: the whole way of the data."""

import datetime
import gzip
from pathlib import Path

from oldp.apps.cases.models import Case
from oldp.apps.courts.models import Court
from oldp.apps.snapshots.apply import apply_snapshot
from oldp.apps.snapshots.export import confirm_export, export_full
from oldp.apps.snapshots.models import PendingIndex, RowState, SnapshotState
from oldp.apps.snapshots.tests.servers import SyncTestCase, snapshot_text
from oldp.apps.sources.models import Source

UTC = datetime.timezone.utc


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
            state = SnapshotState.objects.get(role="apply")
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

    def test_timestamps_arrive_as_the_day_only(self):
        moment = datetime.datetime(2026, 3, 14, 23, 59, 58, 123456, tzinfo=UTC)
        Case.objects.filter(pk=1).update(
            created_date=moment, updated_date=moment, references_extracted_at=moment
        )

        self.seed()

        text = gzip.decompress(
            next(Path(self.directory).rglob("cases_case.jsonl.gz")).read_bytes()
        ).decode()
        self.assertIn('"created_date": "2026-03-14"', text)
        self.assertIn('"updated_date": "2026-03-14"', text)
        self.assertIn('"references_extracted_at": "2026-03-14"', text)
        self.assertNotIn("23:59", text)
        self.assertNotIn("123456", text)
        day = datetime.datetime(2026, 3, 14, tzinfo=UTC)
        with self.servers.replica():
            case = Case.objects.get(pk=1)
            self.assertEqual(case.created_date, day)
            self.assertEqual(case.updated_date, day)
            self.assertEqual(case.references_extracted_at, day)
        self.assertInSync()

    def test_the_day_of_a_timestamp_is_the_day_in_utc(self):
        berlin = datetime.timezone(datetime.timedelta(hours=1))
        late = datetime.datetime(2026, 3, 15, 0, 30, tzinfo=berlin)  # 14th, 23:30 UTC
        Case.objects.filter(pk=1).update(updated_date=late)

        self.seed()

        with self.servers.replica():
            self.assertEqual(
                Case.objects.get(pk=1).updated_date,
                datetime.datetime(2026, 3, 14, tzinfo=UTC),
            )

    def test_change_of_the_time_alone_changes_nothing_on_the_replica(self):
        morning = datetime.datetime(2026, 3, 14, 8, 0, tzinfo=UTC)
        Case.objects.filter(pk=1).update(updated_date=morning)
        self.seed()

        Case.objects.filter(pk=1).update(updated_date=morning.replace(hour=20))
        _, summary = self.sync()

        self.assertEqual(summary["written"].get("cases_case", 0), 0)
        self.assertInSync()

    def test_wikipedia_title_of_a_court_is_not_exported(self):
        Court.objects.filter(pk=1167).update(wikipedia_title="Internal lookup key")

        self.seed()

        text = gzip.decompress(
            next(Path(self.directory).rglob("courts_court.jsonl.gz")).read_bytes()
        ).decode()
        self.assertNotIn("wikipedia_title", text)
        self.assertNotIn("Internal lookup key", text)
        with self.servers.replica():
            self.assertFalse(Court.objects.get(pk=1167).wikipedia_title)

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

    def test_cases_of_a_private_source_go_to_the_default_source(self):
        private = Source.objects.create(
            name="Internal crawler", homepage="https://internal.test", private=True
        )
        Case.objects.filter(pk=3).update(source=private)

        manifest, _ = self.seed()

        text = snapshot_text(self.directory)
        self.assertNotIn("Internal crawler", text)
        self.assertNotIn("internal.test", text)
        self.assertEqual(manifest["dangling"], {"cases.Case.source": 1})
        self.assertInSync()
        with self.servers.replica():
            self.assertFalse(Source.objects.filter(pk=private.pk).exists())
            self.assertEqual(Case.objects.get(pk=3).source_id, Source.DEFAULT_ID)
            self.assertEqual(Source.objects.get(pk=Source.DEFAULT_ID).name, "unknown")

    def test_a_new_source_is_private_until_it_is_released(self):
        # ``private`` is True by default: a source reaches a replica only
        # after somebody has cleared the flag.
        new = Source.objects.create(name="New portal", homepage="https://new.test")
        Case.objects.filter(pk=3).update(source=new)

        self.seed()

        self.assertNotIn("New portal", snapshot_text(self.directory))
        with self.servers.replica():
            self.assertEqual(Case.objects.get(pk=3).source_id, Source.DEFAULT_ID)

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
