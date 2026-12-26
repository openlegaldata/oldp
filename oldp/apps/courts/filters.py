import django_filters
from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _
from django_filters import FilterSet
from django_filters.rest_framework import FilterSet as RESTFilterSet

from oldp.apps.courts.models import Court, State
from oldp.apps.lib.filters import LazyOrderingFilter, use_plain_select
from oldp.apps.lib.widgets import AutocompleteWidget, CheckboxLinkWidget


class CourtFilter(FilterSet):
    state = django_filters.ModelChoiceFilter(
        field_name="state",
        label=_("State"),
        queryset=State.objects.all().order_by("name"),
        widget=AutocompleteWidget(
            url="courts:state_autocomplete",
            placeholder=_("State"),
            queryset=State.objects.all().only("id", "name"),
        ),
    )
    jurisdiction = django_filters.ChoiceFilter(
        field_name="jurisdiction",
        label=_("Jurisdiction"),
        choices=[(name, name) for name in settings.COURT_JURISDICTIONS.keys()],
        widget=CheckboxLinkWidget(attrs={"class": "checkbox-links"}),
    )
    level_of_appeal = django_filters.ChoiceFilter(
        field_name="level_of_appeal",
        label=_("Level of Appeal"),
        choices=[(name, name) for name in settings.COURT_LEVELS_OF_APPEAL.keys()],
        widget=CheckboxLinkWidget(attrs={"class": "checkbox-links"}),
    )
    o = LazyOrderingFilter(
        fields=(
            ("name", "name"),
            ("state__name", "state__name"),
        ),
        field_labels={
            "name": _("Court title"),
            "state__name": _("State"),
        },
        initial="name",
    )

    class Meta:
        model = Court
        fields = []
        filter_overrides = {
            models.CharField: {
                "filter_class": django_filters.CharFilter,
                "extra": lambda f: {
                    "lookup_expr": "icontains",
                },
            },
        }

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # self.get_filters()


class PlainCourtFilter(CourtFilter):
    """The court filters with plain HTML widgets, for a layout without JavaScript."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        use_plain_select(
            self.filters["state"], State.objects.only("id", "name").order_by("name")
        )
        use_plain_select(self.filters["jurisdiction"])
        use_plain_select(self.filters["level_of_appeal"])


class CourtAPIFilter(RESTFilterSet):
    """API filter for courts with icontains lookups on name/aliases."""

    name = django_filters.CharFilter(lookup_expr="icontains")
    aliases = django_filters.CharFilter(lookup_expr="icontains")
    court_type = django_filters.CharFilter()
    slug = django_filters.CharFilter()
    code = django_filters.CharFilter()
    state_id = django_filters.NumberFilter()
    state_slug = django_filters.CharFilter(field_name="state__slug")
    city_id = django_filters.NumberFilter()
    jurisdiction = django_filters.CharFilter()
    level_of_appeal = django_filters.CharFilter()
    review_status = django_filters.ChoiceFilter(
        choices=[
            ("pending", "Pending"),
            ("accepted", "Accepted"),
            ("rejected", "Rejected"),
        ],
    )
    created_by_token = django_filters.NumberFilter(field_name="created_by_token_id")

    class Meta:
        model = Court
        fields = []
