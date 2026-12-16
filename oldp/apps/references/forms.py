from django import forms
from django.utils.translation import gettext_lazy as _

from oldp.apps.laws.models import Law
from oldp.apps.references.services.suggestions import find_matches, find_targets


def target_key(target) -> str:
    """Form value of a case or law."""
    return f"{'law' if isinstance(target, Law) else 'case'}:{target.pk}"


class CitationSuggestionForm(forms.Form):
    """Choose one of the likely matches, or name another case or provision."""

    choice = forms.ChoiceField(
        label=_("Which entry is meant?"), required=False, widget=forms.RadioSelect
    )
    target = forms.CharField(
        label=_("Other decision or provision"),
        max_length=300,
        required=False,
        help_text=_(
            "Link to a page on this website, file number, ECLI or provision, "
            "e.g. VI ZR 1244/20 or § 823 BGB"
        ),
    )
    comment = forms.CharField(
        label=_("Comment (optional)"),
        max_length=500,
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, citation, **kwargs):
        super().__init__(*args, **kwargs)
        typed = self.data.get("target", "").strip() if self.is_bound else ""
        self.matches = find_targets(typed) if typed else find_matches(citation)
        self.fields["choice"].choices = [
            (target_key(match), match.get_title()) for match in self.matches
        ]
        if not self.matches:
            self.fields["target"].label = _("Decision or provision")
        self.selected = None

    def clean(self):
        cleaned = super().clean()
        if self.errors.get("choice"):
            # The choice belongs to an earlier list of matches.
            del self._errors["choice"]
            cleaned["choice"] = ""

        by_key = {target_key(match): match for match in self.matches}
        if cleaned.get("choice"):
            self.selected = by_key[cleaned["choice"]]
        elif not cleaned.get("target"):
            raise forms.ValidationError(_("Please choose an entry or enter one."))
        elif not self.matches:
            self.add_error(
                "target", _("We found nothing for this. Please check your input.")
            )
        elif len(self.matches) > 1:
            raise forms.ValidationError(_("Several entries match. Please choose one."))
        else:
            self.selected = self.matches[0]
        return cleaned
