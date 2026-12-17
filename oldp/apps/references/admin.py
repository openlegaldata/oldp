from django.contrib import admin
from django.utils.html import format_html

from oldp.apps.processing.admin import ProcessingStepActionsAdmin

from .models import (
    CaseReferenceMarker,
    CitationSuggestion,
    LawReferenceMarker,
    Reference,
)
from .services.suggestions import accept, reject


@admin.register(Reference)
class ReferenceAdmin(ProcessingStepActionsAdmin):
    autocomplete_fields = ["case", "law"]


@admin.register(LawReferenceMarker)
class LawReferenceMarkerAdmin(admin.ModelAdmin):
    autocomplete_fields = ["referenced_by"]


@admin.register(CaseReferenceMarker)
class CaseReferenceMarkerAdmin(admin.ModelAdmin):
    autocomplete_fields = ["referenced_by"]


@admin.register(CitationSuggestion)
class CitationSuggestionAdmin(admin.ModelAdmin):
    """Review queue for suggested citation targets."""

    list_display = [
        "citation",
        "source_link",
        "target_link",
        "status",
        "scope",
        "created_by",
        "created_date",
    ]
    list_filter = ["status", "scope", "created_date"]
    list_select_related = [
        "source_case__court",
        "source_law__book",
        "target_case__court",
        "target_law__book",
        "created_by",
    ]
    search_fields = ["citation", "created_by__username"]
    actions = ["accept_in_document", "accept_everywhere", "reject"]
    # Accepting also links references, which only the actions do.
    readonly_fields = [
        "citation",
        "source_link",
        "target_link",
        "comment",
        "status",
        "scope",
        "created_by",
        "created_date",
        "reviewed_by",
        "reviewed_date",
    ]
    fields = readonly_fields

    def has_add_permission(self, request):
        return False

    @staticmethod
    def _link(item):
        if item is None:
            return "-"
        return format_html(
            '<a href="{}">{}</a>', item.get_absolute_url(), item.get_title()
        )

    @admin.display(description="Cited in")
    def source_link(self, obj):
        return self._link(obj.source)

    @admin.display(description="Suggested match")
    def target_link(self, obj):
        return self._link(obj.target)

    def _accept(self, request, queryset, scope):
        pending = queryset.filter(status=CitationSuggestion.Status.PENDING)
        linked = [accept(s, request.user, scope) for s in pending]
        self.message_user(
            request,
            f"{len(linked)} suggestions accepted, {sum(linked)} references linked.",
        )

    @admin.action(
        description="Accept: link only in this document", permissions=["change"]
    )
    def accept_in_document(self, request, queryset):
        self._accept(request, queryset, CitationSuggestion.Scope.DOCUMENT)

    @admin.action(description="Accept: link in all documents", permissions=["change"])
    def accept_everywhere(self, request, queryset):
        """Only for citations that cannot mean anything else.

        Several courts can use the same file number.
        """
        self._accept(request, queryset, CitationSuggestion.Scope.EVERYWHERE)

    @admin.action(description="Reject", permissions=["change"])
    def reject(self, request, queryset):
        pending = queryset.filter(status=CitationSuggestion.Status.PENDING)
        count = 0
        for suggestion in pending:
            reject(suggestion, request.user)
            count += 1
        self.message_user(request, f"{count} suggestions rejected.")
