"""Every translatable string in the account emails has a German translation.

Reads ``django.po`` directly rather than rendering the mails under
``translation.override("de")``: the compiled ``django.mo`` is not in the
repository (the Docker image runs ``compilemessages``), so rendering would
fall back to English in CI and the test could not tell a missing translation
from a missing build step.
"""

import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

EMAIL_TEMPLATES = Path(__file__).resolve().parent.parent / "templates/accounts/email"
# {% trans "..." %} / {% translate "..." %}, optionally with "as var" etc.
TRANS_TAG = re.compile(r'{%\s*(?:trans|translate)\s+"((?:[^"\\]|\\.)*)"')
PO_ENTRY = re.compile(r'^msgid ((?:".*"\n)+)msgstr ((?:".*"\n)+)', re.MULTILINE)


def po_translations(path):
    """Return ``{msgid: msgstr}`` for the singular entries of a .po file.

    Args:
        path: Path of the .po file.

    Returns:
        A dict of the joined msgid and msgstr strings, fuzzy entries included.
    """

    def join(block):
        return "".join(re.findall(r'"(.*)"', block))

    text = path.read_text(encoding="utf-8")
    return {join(mid): join(mstr) for mid, mstr in PO_ENTRY.findall(text)}


class AccountEmailTranslationTest(SimpleTestCase):
    def test_trans_strings_have_german_translation(self):
        po_path = Path(settings.LOCALE_PATHS[0]) / "de/LC_MESSAGES/django.po"
        translations = po_translations(po_path)
        templates = sorted(EMAIL_TEMPLATES.glob("*.txt")) + sorted(
            EMAIL_TEMPLATES.glob("*.html")
        )
        self.assertTrue(templates, f"no templates found in {EMAIL_TEMPLATES}")

        missing = [
            f"{template.name}: {msgid!r}"
            for template in templates
            for msgid in TRANS_TAG.findall(template.read_text(encoding="utf-8"))
            if not translations.get(msgid)
        ]
        self.assertEqual(missing, [], "untranslated strings in German .po")
