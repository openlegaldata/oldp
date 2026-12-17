"""Tests for unassigned citations in the UI and for suggested matches."""

import datetime
import re

from django.contrib.admin.sites import site
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse

from oldp.apps.accounts.gdpr import build_export_payload
from oldp.apps.cases.models import Case
from oldp.apps.cases.processing.processing_steps.extract_refs import ProcessingStep
from oldp.apps.courts.models import Country, Court, State
from oldp.apps.laws.models import Law, LawBook
from oldp.apps.references import views
from oldp.apps.references.citation_text import citation_kind
from oldp.apps.references.models import (
    CaseReferenceMarker,
    CitationSuggestion,
    Reference,
    ReferenceFromCase,
)
from oldp.apps.references.services import suggestions

DATE = datetime.date(2022, 8, 9)
User = get_user_model()


class CitationKindTestCase(SimpleTestCase):
    def test_kinds(self):
        for text, kind in (
            ("§ 45 Abs. 10 Satz 1 BezVwG", "law"),
            ("Art.\xa03 Abs. 1 VvB", "law"),
            ("3\xa0S 680/96", "case"),
            ("2 A 20.07", "case"),
            ("VI ZR 1244/20", "case"),
            ("B 12 R 11/18 R", "case"),
            ("BVerfGE\xa096, 231", "reporter"),
            ("NVwZ-RR\xa01998, 253", "reporter"),
            ("BFH/NV 2009, 1977", "reporter"),
            ("DÖV 2001, 12", "reporter"),
        ):
            with self.subTest(text=text):
                self.assertEqual(citation_kind(text), kind)


class CitationTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        country, _ = Country.objects.get_or_create(
            code="DE", defaults={"name": "Germany"}
        )
        state, _ = State.objects.get_or_create(
            pk=1, defaults={"name": "Test", "country": country, "slug": "test"}
        )
        cls.courts = [
            Court.objects.create(
                name=f"Court {code}",
                slug=f"court-{code.lower()}",
                code=code,
                state=state,
                review_status="accepted",
            )
            for code in ("AAA", "BBB")
        ]
        book = LawBook.objects.create(
            code="BGB", title="BGB", slug="bgb", revision_date=DATE
        )
        cls.law = Law.objects.create(
            book=book, section="§ 823", slug="823", review_status="accepted"
        )
        cls.user = User.objects.create_user("user", "user@example.com", "pw")
        cls.staff = User.objects.create_superuser("staff", "staff@example.com", "pw")
        cls.source = cls.case("9 Z 1/23")
        cls.target = cls.case("VI ZR 1244/20")
        cls.ref = cls.cite(cls.source, "VI\xa0ZR 1244/20")

    def setUp(self):
        cache.clear()

    @classmethod
    def case(cls, file_number, court=0, **kwargs):
        kwargs.setdefault("review_status", "accepted")
        return Case.objects.create(
            court=cls.courts[court],
            file_number=file_number,
            slug=f"{court}-{file_number}".replace(" ", "-").replace("/", "-"),
            date=DATE,
            content="<p>Text</p>",
            **kwargs,
        )

    @staticmethod
    def cite(case, text, refs=1):
        marker = CaseReferenceMarker.objects.create(referenced_by=case, text=text)
        for _ in range(refs):
            ref = Reference(to=text)
            ref.set_to_hash()
            ref.save()
            ReferenceFromCase.objects.create(marker=marker, reference=ref)
        return ref

    def suggestion(self, **kwargs):
        values = {
            "citation": "VI ZR 1244/20",
            "source_case": self.source,
            "target_case": self.target,
            "created_by": self.user,
        }
        return CitationSuggestion.objects.create(**{**values, **kwargs})

    def info_url(self, ref=None):
        return reverse("references:info", args=[(ref or self.ref).pk])

    def suggest_url(self, ref=None):
        return reverse("references:suggest", args=[(ref or self.ref).pk])


class CasePageTestCase(CitationTestCase):
    def test_unassigned_citation_has_no_link(self):
        html = self.client.get(self.source.get_absolute_url()).content.decode()
        self.assertIn(f'data-reference-id="{self.ref.pk}"', html)
        self.assertIn('data-citation-kind="case"', html)
        self.assertNotIn("/search/?q=", html)
        self.assertNotIn(self.info_url(), html)
        self.assertNotIn(self.suggest_url(), html)

    def test_assigned_citation_is_a_link(self):
        Reference.objects.filter(pk=self.ref.pk).update(case=self.target)
        html = self.client.get(self.source.get_absolute_url()).content.decode()
        self.assertIn(
            f'<a href="{self.target.get_absolute_url()}" class="reference-link">', html
        )
        self.assertNotIn("data-reference-id", html)

    def _selected_tab(self):
        html = self.client.get(self.source.get_absolute_url()).content.decode()
        return re.search(
            r'aria-controls="references-(\w+)" aria-selected="true"', html
        ).group(1)

    def test_unassigned_tab_is_open_without_assigned_references(self):
        self.assertEqual(self._selected_tab(), "unassigned")

    def test_tabs(self):
        assigned = self.cite(self.source, "8 Z 8/23")
        Reference.objects.filter(pk=assigned.pk).update(case=self.target)
        self.assertEqual(self._selected_tab(), "assigned")
        html = self.client.get(self.source.get_absolute_url()).content.decode()
        _, first, second = re.split(r'<div id="references-\w+"', html)
        self.assertIn(self.target.get_absolute_url(), first)
        self.assertNotIn("data-reference-id", first)
        self.assertIn(f'data-reference-id="{self.ref.pk}"', second)


class ReferenceCountTestCase(CitationTestCase):
    def counts(self):
        cache.clear()
        html = self.client.get(self.source.get_absolute_url()).content.decode()
        return re.findall(r'class="badge badge-secondary">(\d+x)<', html)

    def test_count_is_shown_for_repeated_citations_only(self):
        self.assertEqual(self.counts(), [])
        self.cite(self.source, "VI\xa0ZR 1244/20")
        self.assertEqual(self.counts(), ["2x"])

    def test_spacing_does_not_split_the_count(self):
        self.cite(self.source, "VI ZR 1244/20")
        self.assertEqual(self.counts(), ["2x"])


class CitationInfoTestCase(CitationTestCase):
    def test_matches_and_citing_count(self):
        self.cite(self.case("8 Z 2/23"), "VI\xa0ZR 1244/20", refs=2)
        self.cite(self.case("8 Z 3/23", review_status="pending"), "VI\xa0ZR 1244/20")
        data = self.client.get(self.info_url()).json()
        self.assertEqual(
            data["matches"],
            [
                {
                    "title": self.target.get_title(),
                    "url": self.target.get_absolute_url(),
                }
            ],
        )
        self.assertIn("1", data["citing"])
        self.assertTrue(data["can_suggest"])

    def test_not_found_for_assigned_or_hidden(self):
        hidden = self.cite(self.case("8 Z 3/23", review_status="pending"), "1 K 1/20")
        self.assertEqual(self.client.get(self.info_url(hidden)).status_code, 404)
        Reference.objects.filter(pk=self.ref.pk).update(case=self.target)
        self.assertEqual(self.client.get(self.info_url()).status_code, 404)

    def test_enumeration_has_no_single_target(self):
        ref = self.cite(self.source, "§§ 3, 5 AsylG", refs=2)
        data = self.client.get(self.info_url(ref)).json()
        self.assertFalse(data["can_suggest"])
        self.assertEqual(data["matches"], [])


class SuggestViewTestCase(CitationTestCase):
    def test_login_required(self):
        response = self.client.get(self.suggest_url())
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])

    def test_choose_offered_match(self):
        self.client.force_login(self.user)
        self.assertContains(self.client.get(self.suggest_url()), "VI ZR 1244/20")
        response = self.client.post(
            self.suggest_url(), {"choice": f"case:{self.target.pk}", "comment": "Hi"}
        )
        self.assertTemplateUsed(response, "references/suggest_thanks.html")
        suggestion = CitationSuggestion.objects.get()
        self.assertEqual(suggestion.target, self.target)
        self.assertEqual(suggestion.source, self.source)
        self.assertEqual(suggestion.citation, "VI ZR 1244/20")
        self.assertEqual(suggestion.status, "pending")
        self.ref.refresh_from_db()
        self.assertFalse(self.ref.is_assigned())

    def test_typed_targets(self):
        self.client.force_login(self.user)
        for typed, target in (
            (f"https://example.com{self.target.get_absolute_url()}", self.target),
            ("https://example.com/law/bgb/823", self.law),
            ("§ 823 BGB", self.law),
            ("VI ZR 1244/20", self.target),
            # Looser spellings
            (f"example.com{self.target.get_absolute_url()}?x=1", self.target),
            ("823 BGB", self.law),
            ("bgb 823", self.law),
            ("BGB § 823", self.law),
            ("§ 823 bgb", self.law),
            ("AAA VI ZR 1244/20", self.target),
            ("AAA, Urteil vom 9. März 2021 - VI ZR 1244/20", self.target),
        ):
            with self.subTest(typed=typed):
                CitationSuggestion.objects.all().delete()
                self.client.post(self.suggest_url(), {"target": typed})
                self.assertEqual(CitationSuggestion.objects.get().target, target)

    def test_second_suggestion_replaces_the_first(self):
        self.client.force_login(self.user)
        for typed, target in (
            ("§ 823 BGB", self.law),
            ("VI ZR 1244/20", self.target),
        ):
            self.client.post(self.suggest_url(), {"target": typed})
            self.assertEqual(CitationSuggestion.objects.get().target, target)

    def test_part_of_a_file_number_does_not_match(self):
        self.case("4 W 69/26")
        for typed in ("14 W 69/26", "III 4 W 69/26", "3 4 W 69/26"):
            with self.subTest(typed=typed):
                self.assertEqual(suggestions.find_targets(typed), [])

    def test_ambiguous_target_has_to_be_chosen(self):
        self.case("1 K 10/20", court=0)
        other = self.case("1 K 10/20", court=1)
        self.client.force_login(self.user)
        response = self.client.post(self.suggest_url(), {"target": "1 K 10/20"})
        self.assertEqual(len(response.context["form"].matches), 2)
        self.assertFalse(CitationSuggestion.objects.exists())
        self.client.post(
            self.suggest_url(), {"target": "1 K 10/20", "choice": f"case:{other.pk}"}
        )
        self.assertEqual(CitationSuggestion.objects.get().target, other)

    def test_invalid_input(self):
        self.client.force_login(self.user)
        self.case("5 K 5/20", review_status="pending")
        for data in ({}, {"target": "9 X 9/99"}, {"target": "5 K 5/20"}):
            with self.subTest(data=data):
                response = self.client.post(self.suggest_url(), data)
                self.assertTrue(response.context["form"].errors)
        self.assertFalse(CitationSuggestion.objects.exists())

    def test_limit_of_open_suggestions(self):
        self.suggestion(citation="1 K 1/20")
        self.client.force_login(self.user)
        limit, views.MAX_PENDING_SUGGESTIONS = views.MAX_PENDING_SUGGESTIONS, 1
        self.addCleanup(setattr, views, "MAX_PENDING_SUGGESTIONS", limit)
        response = self.client.post(
            self.suggest_url(), {"choice": f"case:{self.target.pk}"}
        )
        self.assertTrue(response.context["form"].errors)
        self.assertEqual(CitationSuggestion.objects.count(), 1)


class ReviewTestCase(CitationTestCase):
    def setUp(self):
        super().setUp()
        self.elsewhere = self.cite(self.case("8 Z 2/23"), "VI ZR\xa01244/20")

    def test_accept_in_document(self):
        self.client.get(self.source.get_absolute_url())  # fill the page cache
        linked = suggestions.accept(self.suggestion(), self.staff, "document")
        self.ref.refresh_from_db()
        self.elsewhere.refresh_from_db()
        self.assertEqual(linked, 1)
        self.assertEqual(self.ref.case, self.target)
        self.assertFalse(self.elsewhere.is_assigned())
        html = self.client.get(self.source.get_absolute_url()).content.decode()
        self.assertIn(f'<a href="{self.target.get_absolute_url()}"', html)

    def test_accept_everywhere(self):
        linked = suggestions.accept(self.suggestion(), self.staff, "everywhere")
        self.elsewhere.refresh_from_db()
        self.assertEqual(linked, 2)
        self.assertEqual(self.elsewhere.case, self.target)

    def test_accept_law_sets_slugs(self):
        suggestion = self.suggestion(target_case=None, target_law=self.law)
        suggestions.accept(suggestion, self.staff, "document")
        self.ref.refresh_from_db()
        self.assertEqual(
            (self.ref.law, self.ref.law_book_slug, self.ref.law_section_slug),
            (self.law, "bgb", "823"),
        )

    def test_accepted_suggestion_survives_extraction(self):
        content = "<p>Vgl. VI ZR 1244/20 und 7 K 7/07.</p>"
        Case.objects.filter(pk=self.source.pk).update(content=content)
        self.source.refresh_from_db()
        other = self.case("8 Z 9/23")
        Case.objects.filter(pk=other.pk).update(content=content)
        other.refresh_from_db()

        suggestions.accept(self.suggestion(), self.staff, "document")
        for case, expected in ((self.source, {self.target, None}), (other, {None})):
            ProcessingStep().process(case)
            refs = Reference.objects.filter(casereferencemarker__referenced_by=case)
            self.assertEqual({ref.case for ref in refs}, expected)

    def test_reject(self):
        suggestion = self.suggestion()
        suggestions.reject(suggestion, self.staff)
        self.assertEqual(suggestion.status, "rejected")
        self.ref.refresh_from_db()
        self.assertFalse(self.ref.is_assigned())

    def test_admin_actions(self):
        self.client.force_login(self.staff)
        url = reverse("admin:references_citationsuggestion_changelist")
        suggestion = self.suggestion()
        self.assertContains(self.client.get(url), "VI ZR 1244/20")
        self.client.post(
            url, {"action": "accept_in_document", "_selected_action": [suggestion.pk]}
        )
        suggestion.refresh_from_db()
        self.assertEqual(suggestion.status, "accepted")
        self.assertEqual(suggestion.reviewed_by, self.staff)

        # Reviewed suggestions are not changed again.
        self.client.post(url, {"action": "reject", "_selected_action": [suggestion.pk]})
        suggestion.refresh_from_db()
        self.assertEqual(suggestion.status, "accepted")

    def test_admin_actions_need_change_permission(self):
        request = RequestFactory().get("/")
        request.user = self.user
        model_admin = site._registry[CitationSuggestion]
        self.assertEqual(model_admin.get_actions(request), {})

    def test_account_data(self):
        self.suggestion()
        exported = build_export_payload(self.user)["citation_suggestions"]
        self.assertEqual(exported[0]["citation"], "VI ZR 1244/20")
        self.user.delete()
        self.assertIsNone(CitationSuggestion.objects.get().created_by)
