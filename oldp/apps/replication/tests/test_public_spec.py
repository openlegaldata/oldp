"""Every model and every field must be classified in ``public_spec``.

A new model or a new column fails here until somebody decides, in a reviewed
change to ``public_spec.py``, whether it is exported to replicas, withheld,
or local to each server.
"""

from django.apps import apps
from django.test import SimpleTestCase

from oldp.apps.replication import public_spec
from oldp.apps.replication.public_spec import (
    ALWAYS,
    DEFAULT,
    EXPORTED,
    LINKS,
    NULL,
    REPLICA_LOCAL,
    REQUIRE,
    WITHHELD,
)

# Fields that must never be exported, whatever else changes. The list
# repeats what ``public_spec`` says on purpose: moving one of these into
# ``fields`` has to fail a test, not only pass a review.
NEVER_EXPORTED = {
    "cases.Case": {
        "raw",
        "review_note",
        "review_date",
        "source_url",
        "source_file",
        "court_raw",
        "pdf_url",
        "preceding_cases_raw",
        "following_cases_raw",
        "created_by_token",
    },
    "laws.Law": {"created_by_token"},
    "laws.LawBook": {"created_by_token"},
    "courts.Court": {"created_by_token"},
}

# Models that must never be exported.
NEVER_EXPORTED_MODELS = {
    "auth.User",
    "account.EmailAddress",
    "accounts.UserProfile",
    "accounts.APIToken",
    "authtoken.Token",
    "oauth2_provider.AccessToken",
    "oauth2_provider.RefreshToken",
    "oauth2_provider.Application",
    "sessions.Session",
    "admin.LogEntry",
    "search.SearchQuery",
    "references.CitationSuggestion",
    "annotations.AnnotationLabel",
    "annotations.CaseAnnotation",
    "annotations.CaseMarker",
    "socialaccount.SocialAccount",
    "socialaccount.SocialToken",
}


def all_models():
    return [
        model
        for model in apps.get_models(include_auto_created=True)
        if not model._meta.proxy
    ]


class ModelClassificationTests(SimpleTestCase):
    def setUp(self):
        self.exported = {spec.label for spec in EXPORTED}

    def test_every_model_is_classified_exactly_once(self):
        for model in all_models():
            label = model._meta.label
            with self.subTest(model=label):
                classes = [
                    label in self.exported,
                    label in REPLICA_LOCAL,
                    label in WITHHELD,
                ]
                self.assertEqual(
                    sum(classes),
                    1,
                    f"{label} must be in exactly one of EXPORTED, REPLICA_LOCAL "
                    "and WITHHELD of oldp/apps/replication/public_spec.py",
                )

    def test_no_entry_for_a_model_that_does_not_exist(self):
        existing = {model._meta.label for model in all_models()}

        for label in [*self.exported, *REPLICA_LOCAL, *WITHHELD]:
            with self.subTest(model=label):
                self.assertIn(label, existing)

    def test_models_with_personal_data_are_not_exported(self):
        self.assertFalse(self.exported & NEVER_EXPORTED_MODELS)

    def test_every_entry_has_a_reason(self):
        for label, (reason, in_backup) in REPLICA_LOCAL.items():
            with self.subTest(model=label):
                self.assertTrue(reason.strip())
                self.assertIsInstance(in_backup, bool)
        for label, reason in WITHHELD.items():
            with self.subTest(model=label):
                self.assertTrue(reason.strip())

    def test_user_data_is_in_the_identity_backup(self):
        for label in (
            "auth.User",
            "account.EmailAddress",
            "accounts.APIToken",
            "oauth2_provider.Application",
            "oauth2_provider.RefreshToken",
            "sessions.Session",
        ):
            with self.subTest(model=label):
                self.assertTrue(REPLICA_LOCAL[label][1])

    def test_teams_and_counted_requests_are_in_the_identity_backup(self):
        for label in ("usage.Team", "usage.UsagePlan", "usage.UsageDaily"):
            with self.subTest(model=label):
                self.assertTrue(REPLICA_LOCAL[label][1])

    def test_table_groups_cover_every_table_once(self):
        from django.db import connection

        content = set(public_spec.tables("content"))
        local = set(public_spec.tables("local"))
        unused = set(public_spec.tables("unused"))
        backup = set(public_spec.tables("backup"))
        self.assertFalse(content & local)
        self.assertFalse(content & unused)
        self.assertFalse(local & unused)
        self.assertTrue(backup <= local)
        every_table = set(connection.introspection.django_table_names())
        self.assertEqual(content | local | unused, every_table)

    def test_content_group_holds_the_snapshot_position(self):
        content = public_spec.tables("content")
        self.assertIn("replication_state", content)
        self.assertIn("replication_rowstate", content)
        self.assertIn("cases_case", content)
        self.assertNotIn("auth_user", content)
        self.assertNotIn("replication_dirty", content)

    def test_backup_group_holds_accounts_and_nothing_public(self):
        backup = public_spec.tables("backup")
        for table in (
            "auth_user",
            "accounts_userprofile",
            "accounts_apitoken",
            "oauth2_provider_refreshtoken",
            "django_session",
            "usage_usagedaily",
            # Rows of user and group permissions point to these.
            "auth_permission",
            "django_content_type",
        ):
            with self.subTest(table=table):
                self.assertIn(table, backup)
        self.assertNotIn("cases_case", backup)
        self.assertNotIn("replication_state", backup)

    def test_unknown_group_is_refused(self):
        with self.assertRaises(KeyError):
            public_spec.tables("everything")

    def test_command_prints_one_table_per_line(self):
        import io

        from django.core.management import call_command

        out = io.StringIO()
        call_command("replication_tables", "backup", stdout=out)
        self.assertEqual(out.getvalue().split(), public_spec.tables("backup"))

    def test_tables_are_unique(self):
        tables = public_spec.exported_tables()

        self.assertEqual(len(tables), len(set(tables)))


class FieldClassificationTests(SimpleTestCase):
    def test_every_field_is_exported_or_withheld(self):
        for spec in EXPORTED:
            meta = spec.model._meta
            for model_field in meta.concrete_fields:
                if model_field.primary_key:
                    continue
                name = model_field.name
                with self.subTest(model=spec.label, field=name):
                    self.assertEqual(
                        (name in spec.fields) + (name in spec.withheld),
                        1,
                        f"{spec.label}.{name} must be either in fields or in "
                        "withheld of its entry in public_spec.EXPORTED",
                    )

    def test_no_entry_for_a_field_that_does_not_exist(self):
        for spec in EXPORTED:
            names = {f.name for f in spec.model._meta.concrete_fields}
            for name in [*spec.fields, *spec.withheld, *spec.visible_when]:
                with self.subTest(model=spec.label, field=name):
                    self.assertIn(name, names)

    def test_primary_key_is_a_single_integer_named_id(self):
        # Change capture, tombstones and row states are keyed by it.
        for spec in EXPORTED:
            with self.subTest(model=spec.label):
                pk = spec.model._meta.pk
                self.assertEqual(pk.column, "id")
                self.assertIn(pk.get_internal_type(), ("AutoField", "BigAutoField"))

    def test_sensitive_fields_stay_withheld(self):
        for label, names in NEVER_EXPORTED.items():
            spec = public_spec.spec_for(label)
            for name in names:
                with self.subTest(model=label, field=name):
                    self.assertNotIn(name, spec.fields)
                    self.assertIn(name, spec.withheld)
                    self.assertTrue(spec.withheld[name].strip())

    def test_visibility_columns_are_exported(self):
        # A replica must be able to tell that a row is accepted.
        for spec in EXPORTED:
            for name in spec.visible_when:
                with self.subTest(model=spec.label, field=name):
                    self.assertIn(name, spec.fields)

    def test_withheld_fields_have_a_neutral_value(self):
        for spec in EXPORTED:
            for name in spec.withheld:
                model_field = spec.model._meta.get_field(name)
                with self.subTest(model=spec.label, field=name):
                    value = public_spec.neutral_value(model_field)
                    if not model_field.null:
                        self.assertIsNotNone(value)


class RelationTests(SimpleTestCase):
    def test_every_exported_foreign_key_has_a_rule(self):
        for spec in EXPORTED:
            meta = spec.model._meta
            foreign_keys = {
                name for name in spec.fields if meta.get_field(name).is_relation
            }
            with self.subTest(model=spec.label):
                self.assertEqual(
                    foreign_keys, {relation.field for relation in spec.relations}
                )

    def test_rules_fit_the_fields(self):
        order = [spec.label for spec in EXPORTED]
        for spec in EXPORTED:
            for relation in spec.relations:
                model_field = spec.model._meta.get_field(relation.field)
                target = public_spec.spec_for(relation.target)
                with self.subTest(model=spec.label, field=relation.field):
                    self.assertEqual(
                        model_field.related_model._meta.label, relation.target
                    )
                    self.assertIn(
                        relation.rule, (ALWAYS, REQUIRE, NULL, DEFAULT, LINKS)
                    )
                    # Parents are applied before the rows that point to them.
                    self.assertLessEqual(
                        order.index(relation.target), order.index(spec.label)
                    )
                    if relation.rule == NULL:
                        self.assertTrue(model_field.null)
                    if relation.rule == DEFAULT:
                        self.assertIsNotNone(target.model.DEFAULT_ID)
                        self.assertIsNotNone(target.placeholder)
                    if relation.rule == ALWAYS:
                        # Only a model without hidden rows can be relied on.
                        self.assertEqual(dict(target.visible_when), {})
                        self.assertFalse(target.linked_from)
                        self.assertFalse(
                            [r for r in target.relations if r.rule == REQUIRE]
                        )
                    if relation.rule == LINKS:
                        self.assertIn(spec.label, target.linked_from)

    def test_linked_from_matches_the_links_relations(self):
        for spec in EXPORTED:
            linking = {
                other.label
                for other, relation in public_spec.referrers(spec.label)
                if relation.rule == LINKS
            }
            with self.subTest(model=spec.label):
                self.assertEqual(set(spec.linked_from), linking)

    def test_placeholders_use_exported_fields(self):
        for spec in EXPORTED:
            if spec.placeholder is None:
                continue
            with self.subTest(model=spec.label):
                self.assertLessEqual(set(spec.placeholder), set(spec.fields))
                self.assertIsNotNone(spec.model.DEFAULT_ID)

    def test_parents(self):
        parents = {spec.label for spec in EXPORTED if spec.parent}

        self.assertEqual(
            parents, {"cases.Case", "laws.Law", "laws.LawBook", "courts.Court"}
        )

    def test_exported_apps(self):
        self.assertEqual(
            public_spec.exported_apps(),
            ["cases", "courts", "laws", "references", "sources", "topics"],
        )


class DocumentTests(SimpleTestCase):
    def test_document_matches_the_spec(self):
        from pathlib import Path

        from django.conf import settings

        from oldp.apps.replication.describe import describe_spec

        path = Path(settings.BASE_DIR) / "docs" / "replication-fields.md"
        if not (path.parent / "index.rst").is_file():
            self.skipTest("the docs folder is not part of this installation")

        self.assertEqual(
            path.read_text(encoding="utf-8"),
            describe_spec(),
            "docs/replication-fields.md is out of date. Run: "
            "python manage.py replication_spec > docs/replication-fields.md",
        )

    def test_command_refuses_while_a_model_is_unclassified(self):
        from unittest import mock

        from django.core.management import call_command
        from django.core.management.base import CommandError

        with mock.patch(
            "oldp.apps.replication.management.commands.replication_spec"
            ".unclassified_models",
            return_value=["new.Model"],
        ):
            with self.assertRaisesMessage(CommandError, "new.Model"):
                call_command("replication_spec")
