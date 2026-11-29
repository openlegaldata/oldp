"""Tests for the court filters of the cases API (``court`` and ``court_id``)."""

from django.test import override_settings
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from oldp.apps.cases.models import Case
from oldp.apps.courts.models import Court


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}},
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    },
)
class CaseAPICourtFilterTestCase(APITestCase):
    """``court_id`` filters like ``court`` instead of being ignored."""

    fixtures = [
        "locations/countries.json",
        "locations/states.json",
        "locations/cities.json",
        "courts/courts.json",
    ]

    def setUp(self):
        self.client = APIClient()
        courts = Court.objects.exclude(pk=Court.DEFAULT_ID).order_by("pk")
        self.court, self.other_court = courts[0], courts[1]
        for i, court in enumerate((self.court, self.court, self.other_court)):
            Case.objects.create(
                court=court,
                file_number=f"COURT-FILTER/{i}",
                date="2025-01-01",
                content="<p>Test case</p>",
                review_status="accepted",
            )

    def _count(self, params):
        response = self.client.get("/api/cases/", params)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data["count"]

    def test_court_filter(self):
        self.assertEqual(self._count({"court": self.court.pk}), 2)

    def test_court_id_filter(self):
        """Regression: ``court_id`` was silently ignored and returned all cases."""
        self.assertEqual(self._count({"court_id": self.court.pk}), 2)
        self.assertEqual(self._count({"court_id": self.other_court.pk}), 1)

    def test_court_id_matches_court(self):
        self.assertEqual(
            self._count({"court_id": self.court.pk}),
            self._count({"court": self.court.pk}),
        )

    def test_court_id_nonexistent(self):
        self.assertEqual(self._count({"court_id": 999999}), 0)
