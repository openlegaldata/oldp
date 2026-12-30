"""Deltas: what changed on the exporting server arrives on the replica."""

import datetime
from unittest import mock, skipUnless

from django.db import connection
from django.db.models import F

from oldp.apps.cases.models import Case, RelatedCase
from oldp.apps.courts.models import Court
from oldp.apps.laws.models import Law, LawBook
from oldp.apps.references.models import (
    CaseReferenceMarker,
    LawReferenceMarker,
    Reference,
    ReferenceFromCase,
    ReferenceFromLaw,
)
from oldp.apps.snapshots import triggers
from oldp.apps.snapshots.apply import apply_snapshot
from oldp.apps.snapshots.export import (
    confirm_export,
    consistent_read,
    export_delta,
)
from oldp.apps.snapshots.models import DirtyRow, PendingIndex, SnapshotState
from oldp.apps.snapshots.snapshot import SnapshotError, read_manifest
from oldp.apps.snapshots.tests.servers import SyncTestCase, snapshot_text
from oldp.apps.sources.models import Source


def pending_index():
    """The search book-keeping as ``{(model, pk): deleted}``."""
    return {
        (entry.model, entry.pk_value): entry.deleted
        for entry in PendingIndex.objects.all()
    }


def new_case(**fields) -> Case:
    values = {
        "title": "New case",
        "slug": "new-case",
        "court_id": 1168,
        "date": datetime.date(2020, 5, 5),
        "file_number": "I ZR 1/20",
        "content": "<p>Text</p>",
        "review_status": "accepted",
    }
    values.update(fields)
    return Case.objects.create(**values)


class DeltaTests(SyncTestCase):
    def setUp(self):
        super().setUp()
        self.seed()

    def test_delta_without_changes(self):
        manifest, summary = self.sync()

        self.assertEqual(manifest["kind"], "delta")
        self.assertEqual(manifest["sequence"], 1)
        self.assertEqual(manifest["dirty_entries"], 0)
        self.assertEqual(summary["written_total"], 0)
        self.assertEqual(summary["deleted_total"], 0)
        self.assertEqual(summary["alerts"], [])
        self.assertEqual(manifest["parents"]["cases_case"]["count"], 4)
        with self.servers.replica():
            self.assertEqual(SnapshotState.objects.get(role="apply").sequence, 1)

    def test_insert_update_delete(self):
        Case.objects.filter(pk=1).update(title="Changed title")
        created = new_case()
        Case.objects.get(pk=3).delete()

        manifest, summary = self.sync()

        self.assertInSync()
        self.assertEqual(manifest["tables"]["cases_case"]["rows"], 2)
        self.assertEqual(manifest["tables"]["cases_case"]["tombstones"], 1)
        self.assertEqual(summary["written"]["cases_case"], 2)
        self.assertEqual(summary["deleted"]["cases_case"], 1)
        self.assertEqual(summary["search"], "pending")
        self.assertEqual(summary["alerts"], [])
        with self.servers.replica():
            self.assertEqual(Case.objects.get(pk=1).title, "Changed title")
            self.assertEqual(
                pending_index(),
                {
                    ("cases.Case", 1): False,
                    ("cases.Case", created.pk): False,
                    ("cases.Case", 3): True,
                },
            )
        # Confirming emptied the change capture.
        self.assertEqual(DirtyRow.objects.count(), 0)

    def test_sequence_of_deltas(self):
        for number in (1, 2, 3):
            Case.objects.filter(pk=1).update(title=f"Title {number}")
            manifest, _ = self.sync()
            self.assertEqual(manifest["sequence"], number)
            self.assertInSync()

    def test_case_that_is_no_longer_accepted_disappears_with_its_rows(self):
        other = Case.objects.get(pk=1)
        RelatedCase.objects.create(seed_content_id=1888, related_content=other, score=1)
        Case.objects.get(pk=1888).preceding_cases.add(other)
        self.sync()
        with self.servers.replica():
            self.assertEqual(CaseReferenceMarker.objects.count(), 3)
            self.assertEqual(Reference.objects.count(), 4)

        Case.objects.filter(pk=1888).update(review_status="rejected")
        manifest, summary = self.sync()

        self.assertInSync()
        # Only the case itself was touched on the exporting server.
        self.assertEqual(manifest["dirty_entries"], 1)
        self.assertEqual(manifest["tables"]["cases_case"]["tombstones"], 1)
        with self.servers.replica():
            self.assertFalse(Case.objects.filter(pk=1888).exists())
            self.assertEqual(CaseReferenceMarker.objects.count(), 0)
            self.assertEqual(ReferenceFromCase.objects.count(), 0)
            self.assertEqual(RelatedCase.objects.count(), 0)
            self.assertEqual(Case.preceding_cases.through.objects.count(), 0)
            # References were public through the markers of that case only.
            self.assertEqual(Reference.objects.count(), 0)
            self.assertIs(pending_index()[("cases.Case", 1888)], True)
        self.assertEqual(summary["deleted"]["references_reference"], 4)

    def test_case_that_becomes_accepted_arrives_with_its_rows(self):
        Case.objects.filter(pk=1888).update(review_status="pending")
        self.sync()
        with self.servers.replica():
            self.assertEqual(Reference.objects.count(), 0)

        Case.objects.filter(pk=1888).update(review_status="accepted")
        manifest, _ = self.sync()

        self.assertInSync()
        # One change, but markers, links and references travel with the case.
        self.assertEqual(manifest["dirty_entries"], 1)
        self.assertEqual(
            manifest["tables"]["references_casereferencemarker"]["rows"], 3
        )
        self.assertEqual(manifest["tables"]["references_reference"]["rows"], 4)
        with self.servers.replica():
            self.assertEqual(CaseReferenceMarker.objects.count(), 3)
            self.assertEqual(ReferenceFromCase.objects.count(), 4)

    def test_link_to_a_hidden_case_is_cleared_and_restored(self):
        # Reference 4 of case 1888 points to case 1889.
        Case.objects.filter(pk=1889).update(review_status="pending")
        manifest, _ = self.sync()

        self.assertInSync()
        with self.servers.replica():
            reference = Reference.objects.get(pk=4)
            self.assertIsNone(reference.case_id)
            self.assertEqual(reference.to, "CASE ABC")
            # The search document of the citing case lists what it cites.
            self.assertIs(pending_index()[("cases.Case", 1888)], False)

        Case.objects.filter(pk=1889).update(review_status="accepted")
        manifest, _ = self.sync()

        self.assertInSync()
        self.assertEqual(manifest["tables"]["references_reference"]["rows"], 1)
        with self.servers.replica():
            self.assertEqual(Reference.objects.get(pk=4).case_id, 1889)

    def test_court_that_is_hidden_and_shown_again(self):
        Court.objects.filter(pk=1167).update(review_status="pending")
        manifest, _ = self.sync()

        self.assertInSync()
        with self.servers.replica():
            self.assertFalse(Court.objects.filter(pk=1167).exists())
            self.assertEqual(Case.objects.get(pk=3).court_id, Court.DEFAULT_ID)
            self.assertIs(pending_index()[("cases.Case", 3)], False)

        Court.objects.filter(pk=1167).update(review_status="accepted")
        manifest, _ = self.sync()

        self.assertInSync()
        # The case was not touched, but its court is public again.
        self.assertEqual(manifest["tables"]["cases_case"]["rows"], 1)
        with self.servers.replica():
            self.assertEqual(Case.objects.get(pk=3).court_id, 1167)

    def test_source_that_turns_private_and_public_again(self):
        source = Source.objects.create(
            name="Court portal", homepage="https://x.test", private=False
        )
        Case.objects.filter(pk=3).update(source=source)
        self.sync()
        with self.servers.replica():
            self.assertEqual(Case.objects.get(pk=3).source_id, source.pk)

        Source.objects.filter(pk=source.pk).update(private=True)
        directory = self.new_dir()
        export_delta(directory)
        confirm_export(directory)
        with self.servers.replica():
            apply_snapshot(directory)

        # The source is gone, its case is with the default source.
        self.assertNotIn("Court portal", snapshot_text(directory))
        self.assertInSync()
        with self.servers.replica():
            self.assertFalse(Source.objects.filter(pk=source.pk).exists())
            self.assertEqual(Case.objects.get(pk=3).source_id, Source.DEFAULT_ID)

        Source.objects.filter(pk=source.pk).update(private=False)
        self.sync()

        self.assertInSync()
        with self.servers.replica():
            self.assertEqual(Case.objects.get(pk=3).source_id, source.pk)

    def test_law_book_that_is_hidden_and_shown_again(self):
        book = LawBook.objects.get(code="BGB")
        law = Law.objects.filter(book=book).order_by("pk").first()
        marker = LawReferenceMarker.objects.create(
            referenced_by=law, text="§ 1", start=0, end=3
        )
        reference = Reference.objects.create(to="§ 1 GG")
        ReferenceFromLaw.objects.create(marker=marker, reference=reference)
        self.sync()
        self.assertInSync()

        LawBook.objects.filter(pk=book.pk).update(review_status="pending")
        manifest, summary = self.sync()

        self.assertInSync()
        self.assertEqual(manifest["dirty_entries"], 1)
        with self.servers.replica():
            self.assertFalse(LawBook.objects.filter(pk=book.pk).exists())
            self.assertFalse(Law.objects.filter(book_id=book.pk).exists())
            self.assertEqual(LawReferenceMarker.objects.count(), 0)
            self.assertFalse(Reference.objects.filter(pk=reference.pk).exists())
            # References 1-3 of case 1888 point to laws of that book.
            self.assertIsNone(Reference.objects.get(pk=1).law_id)
            self.assertIs(pending_index()[("laws.Law", law.pk)], True)
        self.assertEqual(summary["deleted"]["laws_law"], 8)

        LawBook.objects.filter(pk=book.pk).update(review_status="accepted")
        self.sync()

        self.assertInSync()
        with self.servers.replica():
            self.assertEqual(Law.objects.filter(book_id=book.pk).count(), 8)
            self.assertEqual(LawReferenceMarker.objects.count(), 1)
            self.assertEqual(Reference.objects.get(pk=1).law_id, 2)

    def test_single_law_that_is_not_accepted(self):
        Law.objects.filter(pk=2).update(review_status="pending")

        self.sync()

        self.assertInSync()
        with self.servers.replica():
            self.assertFalse(Law.objects.filter(pk=2).exists())
            self.assertIsNone(Reference.objects.get(pk=1).law_id)

    def test_links_between_laws(self):
        first, second, third = Law.objects.filter(book__code="BGB").order_by("pk")[:3]
        # A link to a row further down in the file, and one further up.
        Law.objects.filter(pk=first.pk).update(previous=third)
        Law.objects.filter(pk=third.pk).update(previous=second)
        self.sync()
        self.assertInSync()
        with self.servers.replica():
            self.assertEqual(Law.objects.get(pk=first.pk).previous_id, third.pk)

        Law.objects.filter(pk=third.pk).update(review_status="rejected")
        self.sync()

        self.assertInSync()
        with self.servers.replica():
            self.assertIsNone(Law.objects.get(pk=first.pk).previous_id)

    def test_new_law_book_revision(self):
        old = LawBook.objects.get(code="BGB")
        LawBook.objects.filter(pk=old.pk).update(latest=False)
        new = LawBook.objects.create(
            title="BGB", code="BGB", slug="bgb", revision_date="2021-01-01"
        )
        Law.objects.create(book=new, title="New", slug="1", content="<p>x</p>")

        self.sync()

        self.assertInSync()
        with self.servers.replica():
            pending = pending_index()
            # The documents of the old revision carry "is latest".
            for pk in Law.objects.filter(book_id=old.pk).values_list("pk", flat=True):
                self.assertIs(pending[("laws.Law", pk)], False)

    def test_references_of_a_case_are_extracted_anew(self):
        # What the reference extraction does: drop the old rows, write new ones.
        case = Case.objects.get(pk=1888)
        CaseReferenceMarker.objects.filter(referenced_by=case).delete()
        Reference.objects.filter(pk__in=[1, 2, 3, 4]).delete()
        marker = CaseReferenceMarker.objects.create(
            referenced_by=case, text="§ 5 BGB", start=1, end=8
        )
        reference = Reference.objects.create(to="§ 5 BGB", law_id=5)
        ReferenceFromCase.objects.create(marker=marker, reference=reference)

        self.sync()

        self.assertInSync()
        with self.servers.replica():
            self.assertEqual(Reference.objects.count(), 1)
            self.assertIs(pending_index()[("cases.Case", 1888)], False)

    def test_slugs_that_move_along_a_chain_of_cases(self):
        # 1 takes the slug of 3, 3 the slug of 1888, 1888 a new one: in the
        # order of the file each row wants a value that is still taken.
        Case.objects.filter(pk=1888).update(slug="a-new-slug")
        Case.objects.filter(pk=3).update(slug="unknown-2018-11-21-15-o-1989317")
        Case.objects.filter(pk=1).update(slug="another-awesome-case")

        _, summary = self.sync()

        self.assertInSync()
        self.assertEqual(summary["written"]["cases_case"], 3)

    def test_two_cases_that_swap_their_slugs(self):
        Case.objects.filter(pk=3).update(slug="temporary")
        Case.objects.filter(pk=1).update(slug="another-awesome-case")
        Case.objects.filter(pk=3).update(slug="foo-case")

        self.sync()

        self.assertInSync()

    def test_bulk_job_that_changes_nothing_exports_nothing(self):
        Case.objects.update(citing_cases_count=F("citing_cases_count"))

        manifest, _ = self.sync()

        self.assertEqual(manifest["dirty_entries"], 0)


class ExportProtocolTests(SyncTestCase):
    def setUp(self):
        super().setUp()
        self.seed()

    def test_unconfirmed_export_blocks_the_next_one(self):
        Case.objects.filter(pk=1).update(title="First change")
        export_delta(self.new_dir())

        with self.assertRaisesMessage(SnapshotError, "written but not confirmed"):
            export_delta(self.new_dir())

    def test_unpublished_delta_is_replaced_by_the_next_one(self):
        Case.objects.filter(pk=1).update(title="First change")
        lost = export_delta(self.new_dir())  # never published
        Case.objects.filter(pk=3).update(title="Second change")

        directory = self.new_dir()
        manifest = export_delta(directory, discard_unpublished=True)
        confirm_export(directory)
        with self.servers.replica():
            apply_snapshot(directory)

        self.assertEqual(lost["sequence"], 1)
        self.assertEqual(manifest["sequence"], 1)
        self.assertNotEqual(lost["export_id"], manifest["export_id"])
        self.assertEqual(manifest["tables"]["cases_case"]["rows"], 2)
        self.assertInSync()

    def test_interrupted_confirmation_is_finished_by_the_next_export(self):
        Case.objects.filter(pk=1).update(title="Exported")
        directory = self.new_dir()
        export_delta(directory)
        with mock.patch(
            "oldp.apps.snapshots.export._remove_exported_entries",
            side_effect=RuntimeError("connection lost"),
        ):
            with self.assertRaises(RuntimeError):
                confirm_export(directory)
        # The position is advanced, the entry of the exported row is left.
        self.assertEqual(SnapshotState.objects.get(role="export").sequence, 1)
        self.assertEqual(DirtyRow.objects.count(), 1)

        manifest = export_delta(self.new_dir())

        self.assertEqual(manifest["sequence"], 2)
        self.assertEqual(manifest["dirty_entries"], 0)
        self.assertEqual(DirtyRow.objects.count(), 0)

    def test_change_after_the_export_stays_for_the_next_delta(self):
        Case.objects.filter(pk=1).update(title="Exported")
        directory = self.new_dir()
        export_delta(directory)
        # Written while the snapshot was on its way.
        Case.objects.filter(pk=1).update(title="Too late for this delta")
        Case.objects.filter(pk=3).update(title="Also late")
        confirm_export(directory)

        self.assertEqual(DirtyRow.objects.count(), 2)
        with self.servers.replica():
            apply_snapshot(directory)
            self.assertEqual(Case.objects.get(pk=1).title, "Exported")

        manifest, _ = self.sync()

        self.assertEqual(manifest["tables"]["cases_case"]["rows"], 2)
        self.assertInSync()

    def test_only_the_last_export_can_be_confirmed(self):
        first = self.new_dir()
        export_delta(first)
        second = self.new_dir()
        export_delta(second, discard_unpublished=True)

        with self.assertRaisesMessage(SnapshotError, "not the snapshot"):
            confirm_export(first)
        confirm_export(second)
        with self.assertRaisesMessage(SnapshotError, "already confirmed"):
            confirm_export(second)

    def test_delta_needs_complete_change_capture(self):
        quote = connection.ops.quote_name
        with connection.cursor() as cursor:
            cursor.execute(f"DROP TRIGGER {quote('snap_cases_case_au')}")

        with self.assertRaisesMessage(SnapshotError, "1 missing"):
            export_delta(self.new_dir())

    def test_rows_the_change_capture_missed(self):
        triggers.drop()
        Case.objects.get(pk=3).delete()  # a removal nobody recorded
        Case.objects.filter(pk=1888).update(title="An update nobody recorded")
        new_case()  # a new row nobody recorded
        triggers.install()

        manifest, summary = self.sync()

        self.assertEqual(manifest["dirty_entries"], 0)
        with self.servers.replica():
            # The list of public rows is the net: the removal still arrives.
            self.assertFalse(Case.objects.filter(pk=3).exists())
        self.assertEqual(summary["unannounced_deletes"], {"cases_case": 1})
        self.assertEqual(len(summary["alerts"]), 3)
        self.assertIn("no delta announced", summary["alerts"][0])
        self.assertIn("1 public rows of cases.Case are missing", summary["alerts"][1])
        self.assertIn("cases_case has 3 rows", summary["alerts"][2])

    def test_manifest_describes_the_snapshot(self):
        Case.objects.filter(pk=1).update(title="Changed")
        directory = self.new_dir()
        export_delta(directory)

        manifest = read_manifest(directory)

        self.assertEqual(manifest["format"], 1)
        self.assertEqual(
            sorted(manifest["migrations"]),
            ["cases", "courts", "laws", "references", "sources", "topics"],
        )
        self.assertIn("rows/cases_case.jsonl.gz", manifest["files"])
        self.assertIn("accepted/cases_case.pks.gz", manifest["files"])
        self.assertEqual(
            len(manifest["files"]["rows/cases_case.jsonl.gz"]["sha256"]), 64
        )
        self.assertEqual(manifest["parents"]["laws_law"]["count"], 914)
        self.assertIn("title", manifest["tables"]["cases_case"]["columns"])
        self.assertNotIn("raw", manifest["tables"]["cases_case"]["columns"])


class ConsistentReadTests(SyncTestCase):
    @skipUnless(connection.vendor == "mysql", "needs a second writer: MariaDB")
    def test_export_does_not_see_writes_made_while_it_reads(self):
        other = connection.copy()
        self.addCleanup(other.close)
        usual = connection.isolation_level

        with consistent_read():
            self.assertEqual(Case.objects.get(pk=1).title, "Foo Case")
            with other.cursor() as cursor:
                cursor.execute("UPDATE cases_case SET title = 'Later' WHERE id = 1")
            other.commit()
            self.assertEqual(Case.objects.get(pk=1).title, "Foo Case")

        self.assertEqual(Case.objects.get(pk=1).title, "Later")
        with connection.cursor() as cursor:
            cursor.execute("SELECT @@transaction_isolation")
            self.assertEqual(
                cursor.fetchone()[0].replace("-", " ").lower(), usual.lower()
            )
