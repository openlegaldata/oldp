import django_filters
from django.forms import Select
from django.forms.utils import pretty_name
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _


class LazyOrderingFilter(django_filters.OrderingFilter):
    def build_choices(self, fields, labels):
        # With lazy translate
        ascending = [
            (param, labels.get(field, _(pretty_name(param))))
            for field, param in fields.items()
        ]
        descending = [
            (
                "-%s" % param,
                labels.get(
                    "-%s" % param, format_lazy("{} ({})", label, _("descending"))
                ),
            )
            for param, label in ascending
        ]

        # interleave the ascending and descending choices
        return [val for pair in zip(ascending, descending) for val in pair]


def use_plain_select(filter_, queryset=None):
    """Give a choice filter an ordinary ``<select>`` in place of its widget.

    For pages without JavaScript, where the autocomplete and the link
    widgets of the website's filter forms do not work.

    Args:
        filter_: A ``ModelChoiceFilter`` or ``ChoiceFilter`` of a filter set
            instance (``filterset.filters[name]``).
        queryset: For a model choice: the rows to offer, in the order to
            offer them. Their ``name`` is the label.

    The first option, which leaves the filter unset, reads "All".
    """
    field = filter_.field
    if getattr(field, "empty_label", None) is not None:
        field.empty_label = _("All")
    if queryset is not None:
        field.queryset = queryset
        field.label_from_instance = lambda obj: obj.name
    field.widget = Select()
    field.widget.choices = field.choices
