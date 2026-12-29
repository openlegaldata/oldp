"""The querysets that load search hits must stay lean.

Haystack loads the database row of every hit on a result page through
``SearchIndex.read_queryset`` (``load_all`` and ``result.object``). Its
default is ``index_queryset``, which is built for reindexing: full rows
and, for cases, a prefetch of all reference markers and references.
"""

from django.test import TestCase, tag

from oldp.apps.cases.models import Case
from oldp.apps.cases.search_indexes import CaseIndex
from oldp.apps.laws.models import Law
from oldp.apps.laws.search_indexes import LawIndex


@tag("search")
class CaseIndexReadQuerysetTestCase(TestCase):
    fixtures = [
        "locations/countries.json",
        "locations/states.json",
        "locations/cities.json",
        "courts/courts.json",
        "cases/cases.json",
    ]

    def test_defers_content_and_has_no_prefetch(self):
        qs = CaseIndex().read_queryset()

        deferred, is_defer = qs.query.deferred_loading
        self.assertTrue(is_defer)
        self.assertIn("content", deferred)
        self.assertIn("raw", deferred)
        self.assertEqual(qs._prefetch_related_lookups, ())

    def test_loads_a_page_of_hits_in_one_query(self):
        pks = list(Case.get_queryset().values_list("pk", flat=True)[:5])
        self.assertTrue(pks)

        with self.assertNumQueries(1):
            objects = CaseIndex().read_queryset().in_bulk(pks)
            # What the result lists render.
            for case in objects.values():
                case.get_title()
                case.file_number
                case.date

        self.assertEqual(set(objects), set(pks))

    def test_drops_cases_that_are_not_accepted(self):
        case = Case.get_queryset().first()
        Case.objects.filter(pk=case.pk).update(review_status="rejected")

        self.assertNotIn(case.pk, CaseIndex().read_queryset().in_bulk([case.pk]))

    def test_index_queryset_still_prefetches_for_reindexing(self):
        self.assertTrue(CaseIndex().index_queryset()._prefetch_related_lookups)


@tag("search")
class LawIndexReadQuerysetTestCase(TestCase):
    fixtures = ["laws/laws.json"]

    def test_defers_content(self):
        deferred, is_defer = LawIndex().read_queryset().query.deferred_loading

        self.assertTrue(is_defer)
        self.assertIn("content", deferred)

    def test_loads_a_page_of_hits_in_one_query(self):
        pks = list(
            Law.objects.filter(review_status="accepted").values_list("pk", flat=True)[
                :5
            ]
        )
        self.assertTrue(pks)

        with self.assertNumQueries(1):
            objects = LawIndex().read_queryset().in_bulk(pks)
            for law in objects.values():
                law.get_title()

        self.assertEqual(set(objects), set(pks))
