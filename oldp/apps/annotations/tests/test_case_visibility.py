"""Annotations and markers follow the review status of their case.

``/api/case_annotations/`` and ``/api/case_markers/`` used to filter by label
privacy only (markers not even by that). An annotation on a pending or
rejected case stayed readable after the case itself had left the API.
"""

from datetime import date

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APIClient, APITestCase

from oldp.apps.accounts.models import APIToken
from oldp.apps.annotations.models import AnnotationLabel, CaseAnnotation, CaseMarker
from oldp.apps.cases.models import Case
from oldp.apps.courts.models import Court

User = get_user_model()

ENDPOINTS = {
    "/api/case_annotations/": "annotations",
    "/api/case_markers/": "markers",
}


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}}
)
class CaseContentVisibilityTestCase(APITestCase):
    fixtures = [
        "locations/countries.json",
        "locations/states.json",
        "locations/cities.json",
        "courts/courts.json",
    ]

    def setUp(self):
        court = Court.objects.exclude(pk=Court.DEFAULT_ID).first()

        self.label_owner = User.objects.create_user("label-owner", password="x")
        self.creator = User.objects.create_user("case-creator", password="x")
        self.other = User.objects.create_user("other", password="x")
        self.staff = User.objects.create_user("staff", password="x", is_staff=True)
        creator_token = APIToken.objects.create(user=self.creator, name="creator")

        def make_case(number, status, token=None):
            return Case.objects.create(
                court=court,
                file_number=f"VIS {number}/24",
                date=date(2024, 1, number),
                review_status=status,
                created_by_token=token,
            )

        self.cases = {
            "accepted": make_case(1, "accepted"),
            "pending": make_case(2, "pending", creator_token),
            "rejected": make_case(3, "rejected"),
        }
        public = AnnotationLabel.objects.create(
            name="Public", slug="public", owner=self.label_owner, private=False
        )
        private = AnnotationLabel.objects.create(
            name="Private", slug="private", owner=self.label_owner, private=True
        )

        # One public-label item per case, plus a private-label item on the
        # accepted case, for both models.
        self.items = {"annotations": {}, "markers": {}}
        for status, case in self.cases.items():
            self.items["annotations"][status] = CaseAnnotation.objects.create(
                belongs_to=case, label=public, value_str=status
            )
            self.items["markers"][status] = CaseMarker.objects.create(
                belongs_to=case, label=public, value_str=status, start=0, end=1
            )
        self.items["annotations"]["private"] = CaseAnnotation.objects.create(
            belongs_to=self.cases["accepted"], label=private, value_str="private"
        )
        self.items["markers"]["private"] = CaseMarker.objects.create(
            belongs_to=self.cases["accepted"],
            label=private,
            value_str="private",
            start=2,
            end=3,
        )

        self.client = APIClient()

    def _visible(self, path):
        """Keys of ``self.items`` the current client can list at ``path``."""
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        ids = {row["id"] for row in response.data["results"]}
        return {
            key for key, item in self.items[ENDPOINTS[path]].items() if item.pk in ids
        }

    def _assert_visible(self, expected):
        for path, kind in ENDPOINTS.items():
            self.assertEqual(self._visible(path), expected, path)
            for key, item in self.items[kind].items():
                status = self.client.get(f"{path}{item.pk}/").status_code
                self.assertEqual(
                    status, 200 if key in expected else 404, f"{path} {key}"
                )

    def test_anonymous_sees_public_items_of_accepted_cases_only(self):
        self._assert_visible({"accepted"})

    def test_other_user_sees_public_items_of_accepted_cases_only(self):
        self.client.force_authenticate(user=self.other)
        self._assert_visible({"accepted"})

    def test_case_creator_also_sees_items_of_own_pending_case(self):
        self.client.force_authenticate(user=self.creator)
        self._assert_visible({"accepted", "pending"})

    def test_label_owner_sees_own_private_items_but_not_hidden_cases(self):
        self.client.force_authenticate(user=self.label_owner)
        self._assert_visible({"accepted", "private"})

    def test_staff_sees_everything(self):
        self.client.force_authenticate(user=self.staff)
        self._assert_visible({"accepted", "pending", "rejected", "private"})

    def test_filter_by_case_does_not_reveal_a_rejected_case(self):
        rejected = self.cases["rejected"]
        for path in ENDPOINTS:
            response = self.client.get(path, {"belongs_to": rejected.pk})
            # Either an empty page or a rejected filter value; never rows.
            if response.status_code == 200:
                self.assertEqual(response.data["results"], [], path)
            else:
                self.assertEqual(response.status_code, 400, path)
