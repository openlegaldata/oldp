"""``Case.source_url`` is internal: writable on create, never read back.

The field holds the address the ingestor fetched a decision from. It must not
appear in API responses (for anyone, staff and the creating token included),
in MCP tool results or in the data dumps. On the website the case page links
to it for staff only.
"""

import gzip
import json
import os
import shutil
import tempfile
from datetime import date

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from rest_framework.test import APIClient, APITestCase

from oldp.apps.accounts.models import (
    APIToken,
    APITokenPermission,
    APITokenPermissionGroup,
)
from oldp.apps.cases.mcp import CaseTools
from oldp.apps.cases.models import Case
from oldp.apps.cases.serializers import (
    CASE_API_FIELDS,
    CASE_API_LIST_FIELDS,
    CaseCreateSerializer,
)
from oldp.apps.courts.models import Court

User = get_user_model()

SOURCE_URL = "https://portal.example.org/internal/doc-4711.pdf"
MARKER = "doc-4711"

FIXTURES = [
    "locations/countries.json",
    "locations/states.json",
    "locations/cities.json",
    "courts/courts.json",
]
NO_CACHE = {"default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}}


def _make_case(**kwargs):
    court = Court.objects.filter(review_status="accepted").exclude(pk=Court.DEFAULT_ID)[
        0
    ]
    return Case.objects.create(
        court=court,
        file_number="SRC 1/24",
        date=date(2024, 2, 1),
        type="Urteil",
        content="<p>Decision text about tort law.</p>",
        source_url=SOURCE_URL,
        review_status="accepted",
        **kwargs,
    )


class CaseSourceUrlFieldsTestCase(TestCase):
    def test_not_in_read_fields(self):
        self.assertNotIn("source_url", CASE_API_FIELDS)
        self.assertNotIn("source_url", CASE_API_LIST_FIELDS)

    def test_still_writable_on_create(self):
        self.assertIn("source_url", CaseCreateSerializer().fields)


@override_settings(CACHES=NO_CACHE)
class CaseSourceUrlAPITestCase(APITestCase):
    fixtures = FIXTURES

    def setUp(self):
        read_perm, _ = APITokenPermission.objects.get_or_create(
            resource="cases", action="read"
        )
        group = APITokenPermissionGroup.objects.create(name="cases_read_src")
        group.permissions.add(read_perm)

        self.owner = User.objects.create_user(username="owner", password="pass")
        self.owner_token = APIToken.objects.create(
            user=self.owner, name="Owner", permission_group=group
        )
        self.staff = User.objects.create_user(
            username="staff", password="pass", is_staff=True
        )
        self.staff_token = APIToken.objects.create(
            user=self.staff, name="Staff", permission_group=group
        )
        self.case = _make_case(created_by_token=self.owner_token)
        self.client = APIClient()

    def _assert_hidden(self, path):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        self.assertNotIn(MARKER, response.content.decode(), path)
        return response

    def _check_all_endpoints(self):
        detail = self._assert_hidden(f"/api/cases/{self.case.pk}/")
        self.assertNotIn("source_url", detail.data)
        listing = self._assert_hidden("/api/cases/")
        self.assertIn(self.case.pk, [r["id"] for r in listing.data["results"]])
        for row in listing.data["results"]:
            self.assertNotIn("source_url", row)

    def test_hidden_for_anonymous(self):
        self._check_all_endpoints()

    def test_hidden_for_creating_token(self):
        self.client.force_authenticate(user=self.owner, token=self.owner_token)
        self._check_all_endpoints()
        mine = self._assert_hidden("/api/me/cases/")
        self.assertIn(self.case.pk, [r["id"] for r in mine.data["results"]])

    def test_hidden_for_staff(self):
        self.client.force_authenticate(user=self.staff, token=self.staff_token)
        self._check_all_endpoints()


@override_settings(CACHES=NO_CACHE)
class CaseSourceUrlMCPTestCase(TestCase):
    fixtures = FIXTURES

    def test_get_case_and_filter_cases_do_not_return_it(self):
        case = _make_case()
        tools = CaseTools()

        by_id = tools.get_case(case_id=case.pk)
        self.assertEqual(by_id["id"], case.pk)
        self.assertNotIn(MARKER, json.dumps(by_id, default=str))

        filtered = tools.filter_cases(court_id=case.court_id)
        self.assertNotIn(MARKER, json.dumps(filtered, default=str))


@override_settings(CACHES=NO_CACHE)
class CaseSourceUrlPageTestCase(TestCase):
    """The case page links to the source for staff only."""

    fixtures = FIXTURES

    def setUp(self):
        self.case = _make_case()
        self.url = self.case.get_absolute_url()

    def test_anonymous_page_has_no_source_link(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(MARKER, response.content.decode())

    def test_logged_in_user_page_has_no_source_link(self):
        self.client.force_login(User.objects.create_user("reader", password="x"))
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(MARKER, response.content.decode())

    def test_staff_page_keeps_source_link(self):
        self.client.force_login(
            User.objects.create_user("staff-page", password="x", is_staff=True)
        )
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertIn(f'href="{SOURCE_URL}"', response.content.decode())
        self.assertIn("<label>Source: </label>", response.content.decode())

    def test_staff_page_without_source_url_has_no_empty_link(self):
        Case.objects.filter(pk=self.case.pk).update(source_url="")
        self.client.force_login(
            User.objects.create_user("staff-page2", password="x", is_staff=True)
        )
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("<label>Source: </label>", response.content.decode())


class CaseSourceUrlDumpTestCase(TestCase):
    fixtures = FIXTURES

    def test_dump_does_not_contain_it(self):
        case = _make_case()
        tmp_dir = tempfile.mkdtemp(prefix="dump_source_url_")
        self.addCleanup(shutil.rmtree, tmp_dir, ignore_errors=True)

        with override_settings(WORKING_DIR=tmp_dir):
            call_command("dump_api_data", "snapshot", override=True)

        path = os.path.join(tmp_dir, "snapshot", "cases.jsonl.gz")
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            raw = fh.read()
        rows = [json.loads(line) for line in raw.splitlines()]
        self.assertIn(case.pk, [r["id"] for r in rows])
        self.assertNotIn(MARKER, raw)
        for row in rows:
            self.assertNotIn("source_url", row)
