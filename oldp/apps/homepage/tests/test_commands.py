import gzip
import json
import os
import shutil
import tempfile

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings, tag

from oldp.apps.annotations.models import AnnotationLabel, CaseAnnotation
from oldp.apps.cases.models import Case
from oldp.apps.courts.models import Court
from oldp.apps.homepage.management.commands.dump_api_data import (
    build_dump_queryset,
    iter_keyset,
)
from oldp.apps.laws.models import Law, LawBook


@tag("commands")
class HomepageCommandsTestCase(TestCase):
    def test_render_html_pages(self):
        call_command("render_html_pages", *[], **{})


@tag("commands")
class DumpApiDataTestCase(TestCase):
    """Verify the dump_api_data command's snapshot contract.

    The dump must:
    - Always exclude records with review_status != "accepted"
    - Stream-gzip outputs (.jsonl.gz, not .jsonl)
    - Write a manifest.json with snapshot_date, oldp_version, filters, files
    - Iterate records in stable primary-key order
    - Denormalize book.code and book.slug into laws.jsonl.gz as
      ``book_code`` / ``book_slug``
    - Default to latest LawBook revisions only; include older revisions
      when ``--include-lawbook-revisions`` is passed
    """

    fixtures = [
        "locations/countries.json",
        "locations/states.json",
        "locations/cities.json",
        "courts/courts.json",
        "laws/laws.json",
        "cases/cases.json",
    ]

    @classmethod
    def setUpTestData(cls):
        cls.tmp_dir = tempfile.mkdtemp(prefix="dump_api_data_test_")
        cls.dump_subdir = "snapshot"
        cls.dump_path = os.path.join(cls.tmp_dir, cls.dump_subdir)

        # Add at least one non-accepted record per filtered model so we can
        # verify the always-on review_status="accepted" filter.
        cls.pending_court = Court.objects.create(
            name="Pending Court",
            code="PCDUMP",
            slug="pending-court-dump",
            state=Court.objects.first().state,
            review_status="pending",
        )

        accepted_book = LawBook.objects.filter(review_status="accepted").first()
        cls.pending_book = LawBook.objects.create(
            code="PendingBook",
            slug="pending-book-dump",
            title="Pending LawBook",
            revision_date="2024-01-01",
            latest=True,
            order=0,
            review_status="pending",
        )
        cls.pending_law = Law.objects.create(
            book=accepted_book,
            title="Pending Law",
            slug="pending-law-dump",
            section="999",
            order=0,
            review_status="pending",
        )
        cls.pending_case = Case.objects.create(
            title="Pending Case",
            slug="pending-case-dump",
            court=Court.objects.filter(review_status="accepted").first(),
            file_number="pending-dump-1",
            type="Urteil",
            content="",
            review_status="pending",
        )

        # A rejected case (e.g. after a privacy report) with a public
        # annotation, next to an accepted case with one. Only the latter
        # annotation may be dumped.
        cls.rejected_case = Case.objects.create(
            title="Rejected Case",
            slug="rejected-case-dump",
            court=Court.objects.filter(review_status="accepted").first(),
            file_number="rejected-dump-1",
            type="Urteil",
            content="",
            review_status="rejected",
        )
        owner = get_user_model().objects.create_user(username="dump-label-owner")
        label = AnnotationLabel.objects.create(
            name="Dump label", slug="dump-label", owner=owner, private=False
        )
        cls.accepted_case = Case.objects.filter(review_status="accepted").first()
        cls.accepted_annotation = CaseAnnotation.objects.create(
            belongs_to=cls.accepted_case, label=label, value_str="keep"
        )
        cls.rejected_annotation = CaseAnnotation.objects.create(
            belongs_to=cls.rejected_case, label=label, value_str="drop"
        )

        # Older accepted LawBook revision (latest=False) plus a child Law,
        # to exercise the latest-only default and the
        # --include-lawbook-revisions flag.
        cls.historic_book = LawBook.objects.create(
            code="HistoricBook",
            slug="historic-book",
            title="Historic LawBook",
            revision_date="2010-01-01",
            latest=False,
            order=0,
            review_status="accepted",
        )
        cls.historic_law = Law.objects.create(
            book=cls.historic_book,
            title="Historic Law",
            slug="historic-law",
            section="42",
            order=0,
            review_status="accepted",
        )

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(cls.tmp_dir, ignore_errors=True)

    def _read_jsonl_gz(self, name):
        path = os.path.join(self.dump_path, name)
        self.assertTrue(os.path.exists(path), f"Missing dump file: {name}")
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return [json.loads(line) for line in fh]

    def _run_dump(self, **kwargs):
        with override_settings(WORKING_DIR=self.tmp_dir):
            call_command("dump_api_data", self.dump_subdir, override=True, **kwargs)

    def test_dump_produces_gzip_files_and_manifest(self):
        self._run_dump()

        manifest_path = os.path.join(self.dump_path, "manifest.json")
        self.assertTrue(os.path.exists(manifest_path))
        with open(manifest_path, encoding="utf-8") as fh:
            manifest = json.load(fh)

        for key in ("snapshot_date", "oldp_version", "filters", "files"):
            self.assertIn(key, manifest)
        self.assertEqual(manifest["filters"]["review_status"], "accepted")
        self.assertFalse(manifest["filters"]["include_lawbook_revisions"])

        # All declared files exist as .jsonl.gz with row counts matching what's
        # actually written.
        for file_name, info in manifest["files"].items():
            self.assertTrue(file_name.endswith(".jsonl.gz"))
            records = self._read_jsonl_gz(file_name)
            self.assertEqual(len(records), info["row_count"])

        # Plain .jsonl files must not exist (only .jsonl.gz).
        for entry in os.listdir(self.dump_path):
            if entry.endswith(".jsonl"):
                self.fail(f"Found uncompressed file: {entry}")

    def test_dump_filters_to_accepted_only(self):
        self._run_dump()

        # The pending records we created in setUpTestData must not appear in
        # any dump file. (The serialized output does not include the
        # review_status field for unauthenticated callers — by design — so we
        # verify filtering by ID exclusion.)
        court_ids = {r["id"] for r in self._read_jsonl_gz("courts.jsonl.gz")}
        self.assertNotIn(self.pending_court.pk, court_ids)

        book_ids = {r["id"] for r in self._read_jsonl_gz("law_books.jsonl.gz")}
        self.assertNotIn(self.pending_book.pk, book_ids)

        law_ids = {r["id"] for r in self._read_jsonl_gz("laws.jsonl.gz")}
        self.assertNotIn(self.pending_law.pk, law_ids)

        case_ids = {r["id"] for r in self._read_jsonl_gz("cases.jsonl.gz")}
        self.assertNotIn(self.pending_case.pk, case_ids)
        self.assertNotIn(self.rejected_case.pk, case_ids)
        self.assertIn(self.accepted_case.pk, case_ids)

    def test_dump_excludes_annotations_of_non_accepted_cases(self):
        self._run_dump()

        annotations = self._read_jsonl_gz("case_annotations.jsonl.gz")
        ids = {r["id"] for r in annotations}
        self.assertIn(self.accepted_annotation.pk, ids)
        self.assertNotIn(self.rejected_annotation.pk, ids)
        self.assertNotIn(self.rejected_case.pk, {r["belongs_to"] for r in annotations})

    def test_dump_cases_carry_court_and_source_url(self):
        self._run_dump()

        records = self._read_jsonl_gz("cases.jsonl.gz")
        self.assertGreater(len(records), 0)
        for rec in records:
            self.assertIn("source_url", rec)
            self.assertNotIn("review_status", rec)
            self.assertNotIn("review_note", rec)
            self.assertIsInstance(rec["court"], dict)
            self.assertIn("slug", rec["court"])

    def test_case_serialization_needs_no_per_row_queries(self):
        """One query for the cases, one for their courts: no deferred-field
        or court lookups per row.
        """
        # Imported here: importing the viewset at module load closes an
        # import cycle through the DRF renderer settings.
        from oldp.apps.cases.api_views import CaseViewSet

        qs, serializer_cls = build_dump_queryset(CaseViewSet)
        with self.assertNumQueries(2):
            rows = [serializer_cls(instance=c).data for c in iter_keyset(qs, 1000)]
        self.assertGreater(len(rows), 1)

    def test_dump_limit(self):
        self._run_dump(limit=2)

        self.assertEqual(len(self._read_jsonl_gz("cases.jsonl.gz")), 2)

    def test_iter_keyset_batches_cover_all_rows_in_pk_order(self):
        qs = Case.objects.all()
        expected = list(qs.order_by("pk").values_list("pk", flat=True))
        self.assertGreater(len(expected), 2)

        # chunk_size smaller than, equal to and larger than the table.
        for chunk_size in (1, 2, len(expected), len(expected) + 5):
            got = [c.pk for c in iter_keyset(qs.order_by("-pk"), chunk_size)]
            self.assertEqual(got, expected, f"chunk_size={chunk_size}")

        self.assertEqual([c.pk for c in iter_keyset(qs, 2, limit=3)], expected[:3])

    def test_iter_keyset_runs_one_query_per_batch(self):
        qs = Case.objects.all()
        total = qs.count()
        # Full batches plus the final short (or empty) one.
        with self.assertNumQueries(total // 2 + 1):
            list(iter_keyset(qs, 2))

    def test_dump_records_are_pk_ordered(self):
        self._run_dump()

        for file_name in ("cases.jsonl.gz", "laws.jsonl.gz", "courts.jsonl.gz"):
            records = self._read_jsonl_gz(file_name)
            ids = [r["id"] for r in records]
            self.assertEqual(ids, sorted(ids), f"{file_name} not pk-ordered")

    def test_laws_dump_contains_book_code_and_slug(self):
        self._run_dump()

        records = self._read_jsonl_gz("laws.jsonl.gz")
        self.assertGreater(len(records), 0)
        for rec in records:
            self.assertIn("book_code", rec)
            self.assertTrue(rec["book_code"], f"Empty book_code on law {rec['id']}")
            self.assertIn("book_slug", rec)
            self.assertTrue(rec["book_slug"], f"Empty book_slug on law {rec['id']}")

    def test_default_excludes_non_latest_lawbooks(self):
        self._run_dump()

        book_ids = {r["id"] for r in self._read_jsonl_gz("law_books.jsonl.gz")}
        self.assertNotIn(self.historic_book.pk, book_ids)

        law_ids = {r["id"] for r in self._read_jsonl_gz("laws.jsonl.gz")}
        self.assertNotIn(self.historic_law.pk, law_ids)

        # Fixtures contain other latest=False lawbooks; none should appear.
        for rec in self._read_jsonl_gz("law_books.jsonl.gz"):
            self.assertTrue(
                rec.get("latest"),
                f"Non-latest book leaked: id={rec['id']} code={rec.get('code')}",
            )

    def test_include_lawbook_revisions_flag_includes_history(self):
        self._run_dump(include_lawbook_revisions=True)

        book_ids = {r["id"] for r in self._read_jsonl_gz("law_books.jsonl.gz")}
        self.assertIn(self.historic_book.pk, book_ids)

        law_ids = {r["id"] for r in self._read_jsonl_gz("laws.jsonl.gz")}
        self.assertIn(self.historic_law.pk, law_ids)

        manifest_path = os.path.join(self.dump_path, "manifest.json")
        with open(manifest_path, encoding="utf-8") as fh:
            manifest = json.load(fh)
        self.assertTrue(manifest["filters"]["include_lawbook_revisions"])
