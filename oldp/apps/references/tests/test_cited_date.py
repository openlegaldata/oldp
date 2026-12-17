"""Tests for reading the decision date in front of a file number."""

import datetime

from django.test import SimpleTestCase

from oldp.apps.references.cited_date import (
    cited_date_before,
    cited_date_before_offset,
)


class CitedDateTestCase(SimpleTestCase):
    def test_formats(self):
        expected = datetime.date(2022, 8, 9)
        for text in (
            "BGH, Urteil vom 9. August 2022 - ",
            "BGH, Urt. v. 09.08.2022 – ",
            "(BGH 9.\xa0August 2022\xa0‒ ",
            "BGH, Urteil vom 9.8.2022, Az.: ",
            "BGH, Beschluss vom 9. Aug. 2022 (",
        ):
            with self.subTest(text=text):
                self.assertEqual(cited_date_before(text), expected)

    def test_march_spellings(self):
        for month in ("März", "Mrz."):
            self.assertEqual(
                cited_date_before(f"vom 1. {month} 2020 - "), datetime.date(2020, 3, 1)
            )

    def test_date_of_another_citation_is_ignored(self):
        self.assertIsNone(
            cited_date_before("BVerwG, Beschluss vom 5. Juni 2019 - 7 B 18/18 und ")
        )

    def test_invalid_or_missing_date(self):
        for text in ("", "im Verfahren ", "vom 31.02.2020 - ", "vom 9. Foo 2022 - "):
            with self.subTest(text=text):
                self.assertIsNone(cited_date_before(text))

    def test_html_offset(self):
        content = "<p>BGH, Urteil vom <b>9.&nbsp;August 2022</b> - VI ZR 1244/20</p>"
        self.assertEqual(
            cited_date_before_offset(content, content.index("VI ZR")),
            datetime.date(2022, 8, 9),
        )
