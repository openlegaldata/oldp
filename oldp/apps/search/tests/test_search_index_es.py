r"""``manage.py search_index`` against a real Elasticsearch.

Builds an index next to the live one, swaps an alias onto it, rolls back,
reconciles and works off the pending documents of a replica.

Skipped under the default mock backend (MOCK_ES_TESTS=True). Runs in the CI
``test-es`` job and locally via:

    DJANGO_MOCK_ES_TESTS="False" DJANGO_CONFIGURATION=TestConfiguration \
        .venv/bin/python manage.py test \
        oldp.apps.search.tests.test_search_index_es --tag es
"""

import datetime
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from oldp.apps.cases.models import Case
from oldp.apps.laws.models import Law
from oldp.apps.replication.models import PendingIndex
from oldp.apps.search.reindex import SearchIndexer, SearchIndexError
from oldp.utils.test_utils import real_es_test

# Not the index the other search tests use.
ALIAS = "oldp_reindextest"
FIRST = f"{ALIAS}_1"
SECOND = f"{ALIAS}_2"


class SearchIndexRealESTest(TestCase):
    fixtures = [
        "locations/countries.json",
        "locations/states.json",
        "locations/cities.json",
        "courts/courts.json",
        "laws/laws.json",
        "cases/cases.json",
    ]

    def indexer(self, index=None) -> SearchIndexer:
        self.lines = []
        return SearchIndexer(
            index=index, alias=ALIAS, batch_size=200, log=self.lines.append
        )

    def clean(self):
        es = self.indexer().es
        es.indices.delete(index=f"{ALIAS}*", ignore=(404,), expand_wildcards="all")

    def count(self, index, label):
        indexer = self.indexer(index)
        indexer.es.indices.refresh(index=index)
        return len(indexer.indexed_pks(label))

    def build(self, name):
        self.indexer(name).build()

    @real_es_test
    def test_build_verify_swap_rollback_drop(self):
        self.clean()
        self.addCleanup(self.clean)
        accepted_cases = Case.objects.filter(review_status="accepted").count()
        self.assertEqual(self.indexer().alias_targets(), [])

        self.build(FIRST)

        self.assertEqual(self.count(FIRST, "case"), accepted_cases)
        self.assertEqual(self.count(FIRST, "law"), Law.objects.count())
        self.indexer(FIRST).verify(tolerance=0)
        self.assertIn("german_legal", " ".join(self.lines))

        self.indexer().swap(FIRST)
        self.assertEqual(self.indexer().alias_targets(), [FIRST])
        # The alias answers queries like the index it points at.
        self.assertEqual(self.count(ALIAS, "case"), accepted_cases)

        # A second build, with one case gone meanwhile.
        Case.objects.filter(pk=3).delete()
        self.build(SECOND)
        self.indexer(SECOND).verify(tolerance=0)
        self.indexer().swap(SECOND)
        self.assertEqual(self.indexer().alias_targets(), [SECOND])
        self.assertEqual(self.count(ALIAS, "case"), accepted_cases - 1)
        status = self.indexer().status()
        self.assertEqual(
            {row["index"]: row["status"] for row in status["indices"]},
            {FIRST: "close", SECOND: "open"},
        )

        with self.assertRaisesMessage(SearchIndexError, "is live"):
            self.indexer().drop(SECOND)
        with self.assertRaisesMessage(SearchIndexError, "already exists"):
            self.build(SECOND)

        self.indexer().rollback(FIRST)
        self.assertEqual(self.indexer().alias_targets(), [FIRST])
        self.assertEqual(self.count(ALIAS, "case"), accepted_cases)

        self.indexer().drop(SECOND)
        self.assertEqual(
            [row["index"] for row in self.indexer().status()["indices"]], [FIRST]
        )

    @real_es_test
    def test_reconcile_catchup_and_verify_find_differences(self):
        self.clean()
        self.addCleanup(self.clean)
        self.build(FIRST)
        self.indexer().swap(FIRST)
        before = datetime.datetime.now(datetime.UTC)

        Case.objects.filter(pk=1).delete()  # an orphan document stays
        with self.assertRaisesMessage(SearchIndexError, "do not match"):
            self.indexer().verify(tolerance=0)
        # Within the tolerance of a server that ingests while it verifies.
        self.indexer().verify(tolerance=1)
        Case.objects.filter(pk=2).update(review_status="accepted")  # no document

        result = self.indexer().reconcile()

        self.assertEqual(result["case"], {"removed": 1, "added": 1})
        self.indexer().verify(tolerance=0)

        # catchup: rows saved since a point in time, also ones that left.
        case = Case.objects.get(pk=3)
        case.review_status = "rejected"
        case.save()
        self.indexer().catchup(before)
        self.assertNotIn(3, self.indexer().indexed_pks("case"))
        self.indexer().verify(tolerance=0)

    @real_es_test
    def test_sync_works_off_the_pending_documents(self):
        self.clean()
        self.addCleanup(self.clean)
        self.build(FIRST)
        self.indexer().swap(FIRST)
        law = Law.objects.order_by("pk").first()
        Case.objects.filter(pk=1).update(slug="changed-by-a-delta")
        Case.objects.filter(pk=3).delete()
        Law.objects.filter(pk=law.pk).delete()
        PendingIndex.objects.bulk_create(
            [
                PendingIndex(model="cases.Case", pk_value=1, deleted=False),
                PendingIndex(model="cases.Case", pk_value=3, deleted=True),
                # Marked as changed, but the row is gone: the document goes.
                PendingIndex(model="laws.Law", pk_value=law.pk, deleted=False),
            ]
        )

        result = self.indexer().sync()

        self.assertEqual(result["case"], {"sent": 1, "removed": 1})
        self.assertEqual(result["law"], {"sent": 0, "removed": 1})
        self.assertEqual(PendingIndex.objects.count(), 0)
        self.indexer().verify(tolerance=0)
        document = self.indexer().es.get(index=ALIAS, id="cases.case.1")
        self.assertEqual(document["_source"]["slug"], "changed-by-a-delta")
        # Nothing pending: nothing to do.
        self.assertEqual(
            self.indexer().sync(),
            {"law": {"sent": 0, "removed": 0}, "case": {"sent": 0, "removed": 0}},
        )

    @real_es_test
    def test_first_swap_replaces_a_concrete_index(self):
        self.clean()
        self.addCleanup(self.clean)
        # A server that was set up before aliases: the name is an index.
        legacy = self.indexer(ALIAS)
        legacy.backend.setup()
        self.assertIsNone(self.indexer().alias_targets())
        self.build(FIRST)

        with self.assertRaisesMessage(SearchIndexError, "--migrate"):
            self.indexer().swap(FIRST)
        self.indexer().swap(FIRST, migrate=True)

        self.assertEqual(self.indexer().alias_targets(), [FIRST])

    @real_es_test
    def test_command(self):
        self.clean()
        self.addCleanup(self.clean)
        out = StringIO()
        call_command("search_index", "--alias", ALIAS, "build", stdout=out)
        name = out.getvalue().strip().splitlines()[-1]
        self.assertRegex(name, rf"^{ALIAS}_\d{{12}}$")

        call_command(
            "search_index", "--alias", ALIAS, "verify", "--index", name, stdout=out
        )
        call_command(
            "search_index", "--alias", ALIAS, "swap", "--index", name, stdout=out
        )
        out = StringIO()
        call_command("search_index", "--alias", ALIAS, "status", stdout=out)
        self.assertIn(f"alias '{ALIAS}' -> {name}", out.getvalue())
        call_command("search_index", "--alias", ALIAS, "sync", stdout=out)
        call_command("search_index", "--alias", ALIAS, "reconcile", stdout=out)

        with self.assertRaisesMessage(CommandError, "is live"):
            call_command("search_index", "--alias", ALIAS, "drop", "--index", name)
        with self.assertRaisesMessage(CommandError, "not the alias"):
            call_command("search_index", "--alias", ALIAS, "build", "--index", ALIAS)
        with self.assertRaisesMessage(CommandError, "must be named"):
            call_command("search_index", "--alias", ALIAS, "build", "--index", "x")
