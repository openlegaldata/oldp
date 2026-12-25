"""Logic of ``oldp.apps.search.reindex`` that needs no Elasticsearch.

The operations themselves are tested against a real cluster in
``test_search_index_es``.
"""

from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase

from oldp.apps.search.reindex import SearchIndexer, SearchIndexError


class StubBackend:
    """Fails with ``error`` while ``accept`` says no to the batch."""

    def __init__(self, accept, error="429 Too Many Requests"):
        self.accept = accept
        self.error = error
        self.calls = []
        self.sent = []

    def update(self, index, batch):
        self.calls.append(len(batch))
        if not self.accept(batch, len(self.calls)):
            raise RuntimeError(self.error)
        self.sent.extend(batch)


def indexer_with(backend, **options) -> SearchIndexer:
    indexer = SearchIndexer(alias="oldp", log=lambda line: None, **options)
    indexer._backend = backend
    indexer.sleeps = []
    indexer.sleep = indexer.sleeps.append
    return indexer


class UpdateRetryTests(SimpleTestCase):
    def test_batch_is_sent_once_when_all_is_well(self):
        backend = StubBackend(lambda batch, call: True)
        indexer = indexer_with(backend)

        indexer._update(None, [1, 2, 3])

        self.assertEqual(backend.calls, [3])
        self.assertEqual(indexer.sleeps, [])

    def test_busy_cluster_is_given_time(self):
        backend = StubBackend(lambda batch, call: call > 3)
        indexer = indexer_with(backend)

        indexer._update(None, [1, 2, 3])

        self.assertEqual(backend.sent, [1, 2, 3])
        self.assertEqual(indexer.sleeps, [5, 10, 20])

    def test_batch_that_is_too_large_is_halved(self):
        backend = StubBackend(lambda batch, call: len(batch) <= 2, "Data too large")
        indexer = indexer_with(backend)

        indexer._update(None, [1, 2, 3, 4, 5])

        self.assertEqual(sorted(backend.sent), [1, 2, 3, 4, 5])
        # Waits grow to a minute and stay there.
        self.assertEqual(indexer.sleeps[:7], [5, 10, 20, 40, 60, 60, 60])

    def test_single_document_that_never_lands(self):
        backend = StubBackend(lambda batch, call: False)
        indexer = indexer_with(backend)

        with self.assertRaisesMessage(SearchIndexError, "single document"):
            indexer._update(None, [1])

    def test_other_errors_are_not_retried(self):
        backend = StubBackend(lambda batch, call: False, "mapper_parsing_exception")
        indexer = indexer_with(backend)

        with self.assertRaisesMessage(RuntimeError, "mapper_parsing_exception"):
            indexer._update(None, [1, 2])
        self.assertEqual(backend.calls, [2])


class RefusalTests(SimpleTestCase):
    def indexer(self, aliases=None, indices=(), index=None) -> SearchIndexer:
        aliases = aliases or {}
        es = SimpleNamespace(
            indices=SimpleNamespace(
                exists_alias=lambda name: name in aliases,
                get_alias=lambda name: {target: {} for target in aliases[name]},
                exists=lambda index: index in indices or index in aliases,
                delete=mock.Mock(),
                update_aliases=mock.Mock(),
                close=mock.Mock(),
            )
        )
        indexer = SearchIndexer(index=index, alias="oldp", log=lambda line: None)
        indexer._backend = SimpleNamespace(conn=es, setup=mock.Mock())
        return indexer

    def test_alias_targets(self):
        self.assertEqual(self.indexer().alias_targets(), [])
        self.assertIsNone(self.indexer(indices=["oldp"]).alias_targets())
        self.assertEqual(
            self.indexer(aliases={"oldp": ["oldp_2", "oldp_1"]}).alias_targets(),
            ["oldp_1", "oldp_2"],
        )

    def test_build_refuses_the_alias_and_foreign_names(self):
        with self.assertRaisesMessage(SearchIndexError, "not the alias"):
            self.indexer().build()
        with self.assertRaisesMessage(
            SearchIndexError, "must be named 'oldp_<suffix>'"
        ):
            self.indexer(index="other_1").build()
        with self.assertRaisesMessage(SearchIndexError, "already exists"):
            self.indexer(indices=["oldp_1"], index="oldp_1").build()

    def test_drop_refuses_the_live_index_and_foreign_names(self):
        indexer = self.indexer(aliases={"oldp": ["oldp_1"]}, indices=["oldp_1"])

        with self.assertRaisesMessage(SearchIndexError, "is live"):
            indexer.drop("oldp_1")
        with self.assertRaisesMessage(SearchIndexError, "is live"):
            indexer.drop("oldp")
        with self.assertRaisesMessage(SearchIndexError, "not a 'oldp_*' index"):
            indexer.drop("users")
        indexer.es.indices.delete.assert_not_called()

        indexer.drop("oldp_0")
        indexer.es.indices.delete.assert_called_once_with(index="oldp_0")

    def test_swap_needs_an_existing_concrete_index(self):
        indexer = self.indexer(aliases={"oldp": ["oldp_1"]}, indices=["oldp_1"])

        with self.assertRaisesMessage(SearchIndexError, "not an existing concrete"):
            indexer.swap("oldp_2")
        with self.assertRaisesMessage(SearchIndexError, "not an existing concrete"):
            indexer.swap("oldp")
        indexer.es.indices.update_aliases.assert_not_called()

    def test_first_swap_needs_confirmation(self):
        indexer = self.indexer(indices=["oldp", "oldp_1"])

        with self.assertRaisesMessage(SearchIndexError, "--migrate"):
            indexer.swap("oldp_1")
        indexer.swap("oldp_1", migrate=True)

        indexer.es.indices.update_aliases.assert_called_once_with(
            body={
                "actions": [
                    {"add": {"index": "oldp_1", "alias": "oldp"}},
                    {"remove_index": {"index": "oldp"}},
                ]
            }
        )

    def test_swap_moves_the_alias_and_closes_the_old_index(self):
        indexer = self.indexer(
            aliases={"oldp": ["oldp_1"]}, indices=["oldp_1", "oldp_2"]
        )

        indexer.swap("oldp_2")

        indexer.es.indices.update_aliases.assert_called_once_with(
            body={
                "actions": [
                    {"remove": {"index": "oldp_1", "alias": "oldp"}},
                    {"add": {"index": "oldp_2", "alias": "oldp"}},
                ]
            }
        )
        indexer.es.indices.close.assert_called_once_with(index="oldp_1")

    def test_refresh_checks_the_duty_cycle(self):
        with self.assertRaisesMessage(SearchIndexError, "duty"):
            self.indexer().refresh(["case"], duty=0)
