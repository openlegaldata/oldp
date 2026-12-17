from django.contrib.auth.decorators import login_required
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from oldp.apps.cases.models import Case
from oldp.apps.laws.models import Law
from oldp.apps.references.citation_text import normalize_citation
from oldp.apps.references.forms import CitationSuggestionForm
from oldp.apps.references.models import (
    CitationSuggestion,
    Reference,
    ReferenceFromCase,
)
from oldp.apps.references.services.suggestions import find_matches

#: Citing cases are counted up to this number.
MAX_CITING_COUNT = 1000

#: Suggestions one user can have waiting for review.
MAX_PENDING_SUGGESTIONS = 50


def _get_unassigned(request, pk):
    """The unassigned reference, its marker and the document that contains it.

    Raises 404 unless the requester may see the document.
    """
    ref = get_object_or_404(Reference, pk=pk, law__isnull=True, case__isnull=True)
    marker = ref.get_marker()
    if marker is None:
        raise Http404
    model = Case if marker.referenced_by_type is Case else Law
    source = get_object_or_404(
        model.get_queryset(request).defer(*model.defer_fields_list_view),
        pk=marker.referenced_by_id,
    )
    return ref, marker, source


def _has_single_target(marker) -> bool:
    """Whether the citation names one target ("§§ 3, 5 AsylG" names two)."""
    return marker.references.count() == 1


@require_GET
@never_cache
def citation_info_view(request, pk):
    """What we know about an unassigned citation, for the popover."""
    ref, marker, source = _get_unassigned(request, pk)

    others = ReferenceFromCase.objects.filter(
        reference__to_hash=ref.to_hash,
        reference__law__isnull=True,
        reference__case__isnull=True,
        marker__referenced_by__review_status="accepted",
    )
    if isinstance(source, Case):
        others = others.exclude(marker__referenced_by=source)
    count = len(
        others.values_list("marker__referenced_by_id", flat=True).distinct()[
            : MAX_CITING_COUNT + 1
        ]
    )
    if count > MAX_CITING_COUNT:
        citing = _("Also cited in more than %(count)d other cases") % {
            "count": MAX_CITING_COUNT
        }
    elif count:
        citing = ngettext(
            "Also cited in %(count)d other case",
            "Also cited in %(count)d other cases",
            count,
        ) % {"count": count}
    else:
        citing = ""

    single = _has_single_target(marker)
    return JsonResponse(
        {
            "citing": citing,
            "matches": [
                {"title": match.get_title(), "url": match.get_absolute_url()}
                for match in (find_matches(ref.to) if single else [])
            ],
            "can_suggest": single,
        }
    )


@login_required
@never_cache
def suggest_view(request, pk):
    """Suggest the target of an unassigned citation."""
    ref, marker, source = _get_unassigned(request, pk)
    if not _has_single_target(marker):
        raise Http404

    citation = normalize_citation(ref.to)
    form = CitationSuggestionForm(
        request.POST if request.method == "POST" else None, citation=citation
    )
    context = {
        "title": _("Suggest a match"),
        "citation": citation,
        "source": source,
        "form": form,
    }
    if request.method == "POST" and form.is_valid():
        pending = CitationSuggestion.objects.filter(
            created_by=request.user, status=CitationSuggestion.Status.PENDING
        )
        source_field = "source_case" if isinstance(source, Case) else "source_law"
        key = {"citation": citation, source_field: source}
        if (
            not pending.filter(**key).exists()
            and pending.count() >= MAX_PENDING_SUGGESTIONS
        ):
            form.add_error(
                None,
                _(
                    "You already have many open suggestions. "
                    "Please wait until we have reviewed them."
                ),
            )
        else:
            target = form.selected
            is_law = isinstance(target, Law)
            # A second suggestion for the same citation replaces the first.
            pending.update_or_create(
                **key,
                defaults={
                    "target_law": target if is_law else None,
                    "target_case": None if is_law else target,
                    "comment": form.cleaned_data["comment"],
                },
                create_defaults={
                    **key,
                    "created_by": request.user,
                    "target_law": target if is_law else None,
                    "target_case": None if is_law else target,
                    "comment": form.cleaned_data["comment"],
                },
            )
            return render(
                request,
                "references/suggest_thanks.html",
                {**context, "target": target},
            )
    return render(request, "references/suggest.html", context)
