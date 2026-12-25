"""The change-capture triggers, on the database the tests run on.

The default test run uses SQLite. The CI job "Test with MariaDB" runs the
same tests against MariaDB, the database the triggers are meant for.
"""

from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings

from oldp.apps.cases.models import Case
from oldp.apps.courts.models import Court
from oldp.apps.laws.models import Law, LawBook
from oldp.apps.references.models import (
    CaseReferenceMarker,
    Reference,
    ReferenceFromCase,
)
from oldp.apps.replication import triggers
from oldp.apps.replication.models import DirtyRow
from oldp.apps.replication.public_spec import EXPORTED

FIXTURES = [
    "locations/countries.json",
    "locations/states.json",
    "locations/cities.json",
    "courts/courts.json",
    "laws/laws.json",
    "cases/cases.json",
]


def dirty(table=None):
    """The dirty entries as ``{(table, pk): (seq, visibility_changed)}``."""
    rows = DirtyRow.objects.all()
    if table:
        rows = rows.filter(tbl=table)
    return {(row.tbl, row.pk_value): (row.seq, row.visibility_changed) for row in rows}


class TriggerInstallationTests(TransactionTestCase):
    """Install, compare with the spec, drop. DDL, so no wrapping transaction."""

    def tearDown(self):
        triggers.drop()

    def test_nothing_is_installed_by_default(self):
        self.assertEqual(triggers.installed(), {})
        self.assertFalse(triggers.is_complete())

    def test_install_matches_the_spec(self):
        changed = triggers.install()

        self.assertEqual(len(changed), 3 * len(EXPORTED))
        self.assertEqual(
            triggers.status(), {"missing": [], "outdated": [], "unexpected": []}
        )
        self.assertTrue(triggers.is_complete())
        # A second run finds nothing to do.
        self.assertEqual(triggers.install(), [])

    def test_missing_outdated_and_unexpected_triggers_are_found(self):
        triggers.install()
        quote = connection.ops.quote_name
        with connection.cursor() as cursor:
            cursor.execute(f"DROP TRIGGER {quote('repl_cases_case_ad')}")
            cursor.execute(f"DROP TRIGGER {quote('repl_courts_court_ai')}")
            if connection.vendor == "sqlite":
                cursor.execute(
                    'CREATE TRIGGER "repl_courts_court_ai" AFTER INSERT ON '
                    '"courts_court" FOR EACH ROW BEGIN SELECT 1; END'
                )
                cursor.execute(
                    'CREATE TRIGGER "repl_old_table_ai" AFTER INSERT ON '
                    '"courts_city" FOR EACH ROW BEGIN SELECT 1; END'
                )
            else:
                cursor.execute(
                    "CREATE TRIGGER `repl_courts_court_ai` AFTER INSERT ON "
                    "`courts_court` FOR EACH ROW SET @replication_test = 1"
                )
                cursor.execute(
                    "CREATE TRIGGER `repl_old_table_ai` AFTER INSERT ON "
                    "`courts_city` FOR EACH ROW SET @replication_test = 1"
                )

        self.assertEqual(
            triggers.status(),
            {
                "missing": ["repl_cases_case_ad"],
                "outdated": ["repl_courts_court_ai"],
                "unexpected": ["repl_old_table_ai"],
            },
        )

        triggers.install()

        self.assertTrue(triggers.is_complete())

    def test_drop_removes_everything(self):
        triggers.install()

        dropped = triggers.drop()

        self.assertEqual(len(dropped), 3 * len(EXPORTED))
        self.assertEqual(triggers.installed(), {})

    def test_command(self):
        out = StringIO()
        with self.assertRaisesMessage(CommandError, "incomplete"):
            call_command("replication_triggers", "status", stdout=out)
        self.assertIn("missing: %d" % (3 * len(EXPORTED)), out.getvalue())

        call_command("replication_triggers", "install", stdout=out)
        out = StringIO()
        call_command("replication_triggers", "status", stdout=out)
        self.assertIn("triggers are in place", out.getvalue())

        out = StringIO()
        call_command("replication_triggers", "drop", stdout=out)
        self.assertIn("triggers dropped", out.getvalue())
        self.assertEqual(triggers.installed(), {})

    def test_migrate_installs_only_when_switched_on(self):
        from django.apps import apps

        from oldp.apps.replication.apps import keep_triggers_current

        config = apps.get_app_config("replication")
        keep_triggers_current(sender=config, using="default")
        self.assertEqual(triggers.installed(), {})

        with override_settings(REPLICATION_CAPTURE_CHANGES=True):
            keep_triggers_current(sender=config, using="default")
        self.assertTrue(triggers.is_complete())


class ChangeCaptureTests(TransactionTestCase):
    """What the triggers record for the ways rows are written."""

    fixtures = FIXTURES

    def setUp(self):
        triggers.install()
        DirtyRow.objects.all().delete()
        self.case = Case.objects.order_by("pk").first()
        self.key = ("cases_case", self.case.pk)

    def tearDown(self):
        triggers.drop()

    def test_save_is_recorded_once_per_row(self):
        self.case.title = "New title"
        self.case.save()
        self.case.title = "Newer title"
        self.case.save()

        self.assertEqual(dirty(), {self.key: (2, False)})

    def test_insert_and_delete(self):
        court = Court.objects.create(
            name="New court", code="NEWC", slug="new-court", state_id=1
        )
        key = ("courts_court", court.pk)
        self.assertEqual(dirty("courts_court"), {key: (1, False)})

        court.delete()

        self.assertEqual(dirty("courts_court"), {key: (2, False)})

    def test_queryset_update_and_bulk_update(self):
        Case.objects.filter(pk=self.case.pk).update(abstract="Changed")
        self.case.file_number = "X 1/99"
        Case.objects.bulk_update([self.case], ["file_number"])

        self.assertEqual(dirty(), {self.key: (2, False)})

    def test_raw_sql(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE cases_case SET ecli = %s WHERE id = %s",
                ["ECLI:DE:TEST:2020:1", self.case.pk],
            )

        self.assertEqual(dirty(), {self.key: (1, False)})

    def test_update_that_changes_nothing_is_not_recorded(self):
        # update_citing_counts writes the count of every cited case anew.
        Case.objects.filter(pk=self.case.pk).update(
            citing_cases_count=self.case.citing_cases_count
        )
        Case.objects.bulk_update([self.case], ["citing_cases_count", "title"])

        self.assertEqual(dirty(), {})

    def test_change_of_a_withheld_column_alone_is_not_recorded(self):
        Case.objects.filter(pk=self.case.pk).update(
            review_note="internal", raw="<html>", source_url="https://example.org/x"
        )

        self.assertEqual(dirty(), {})

    def test_change_in_letter_case_is_recorded(self):
        Case.objects.filter(pk=self.case.pk).update(title="abc")
        DirtyRow.objects.all().delete()

        Case.objects.filter(pk=self.case.pk).update(title="ABC")

        self.assertEqual(dirty(), {self.key: (1, False)})

    def test_null_to_value_is_recorded(self):
        Case.objects.filter(pk=self.case.pk).update(abstract=None)
        DirtyRow.objects.all().delete()

        Case.objects.filter(pk=self.case.pk).update(abstract="Now set")

        self.assertEqual(dirty(), {self.key: (1, False)})

    def test_review_status_change_sets_the_visibility_flag(self):
        Case.objects.filter(pk=self.case.pk).update(review_status="pending")

        self.assertEqual(dirty(), {self.key: (1, True)})

    def test_visibility_flag_survives_later_changes(self):
        Case.objects.filter(pk=self.case.pk).update(review_status="pending")
        Case.objects.filter(pk=self.case.pk).update(title="Later change")

        self.assertEqual(dirty(), {self.key: (2, True)})

    def test_owner_change_sets_the_visibility_flag(self):
        book = LawBook.objects.order_by("pk").first()
        other = LawBook.objects.create(
            title="Other", code="OTH", slug="oth", revision_date="2020-01-01"
        )
        law = Law.objects.filter(book=book).first()
        DirtyRow.objects.all().delete()

        Law.objects.filter(pk=law.pk).update(book=other)

        self.assertEqual(dirty(), {("laws_law", law.pk): (1, True)})

    def test_reference_tables_are_covered(self):
        marker = CaseReferenceMarker.objects.create(
            referenced_by=self.case, text="§ 1 BGB", start=0, end=7
        )
        reference = Reference.objects.create(to="§ 1 BGB")
        link = ReferenceFromCase.objects.create(marker=marker, reference=reference)

        self.assertEqual(
            set(dirty()),
            {
                ("references_casereferencemarker", marker.pk),
                ("references_reference", reference.pk),
                ("references_casereferencemarker_references", link.pk),
            },
        )

    def test_m2m_tables_are_covered(self):
        other = Case.objects.exclude(pk=self.case.pk).first()

        self.case.preceding_cases.add(other)

        # The relation is symmetrical: Django stores one row per direction.
        self.assertEqual(len(dirty("cases_case_preceding_cases")), 2)

    def test_tables_that_are_not_exported_are_not_recorded(self):
        from django.contrib.auth import get_user_model

        get_user_model().objects.create_user("someone", "s@example.com", "pw")

        self.assertEqual(dirty(), {})


class TriggersAreOptionalTests(TestCase):
    fixtures = FIXTURES

    def test_writes_work_without_triggers(self):
        Case.objects.update(title="No capture")

        self.assertEqual(DirtyRow.objects.count(), 0)
