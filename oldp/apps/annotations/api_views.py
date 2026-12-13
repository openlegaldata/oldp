from django.db.models import Q
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import viewsets
from rest_framework.exceptions import ValidationError
from rest_framework.filters import OrderingFilter

from oldp.api.mixins import own_token_ids
from oldp.api.permissions import OwnerPrivatePermission
from oldp.apps.annotations.filters import AnnotationLabelFilter, CaseAnnotationFilter
from oldp.apps.annotations.models import AnnotationLabel, CaseAnnotation, CaseMarker
from oldp.apps.annotations.serializers import (
    AnnotationLabelSerializer,
    CaseAnnotationSerializer,
    CaseMarkerSerializer,
)


class AnnotationLabelViewSet(viewsets.ModelViewSet):
    """ViewSet for annotation labels.

    Labels categorize case annotations (e.g. "Important", "Review").
    Private labels are only visible to their owner; public labels are visible to all.
    Staff users can see all labels.
    """

    queryset = AnnotationLabel.objects.all()
    serializer_class = AnnotationLabelSerializer
    permission_classes = (OwnerPrivatePermission,)

    filter_backends = (
        OrderingFilter,
        DjangoFilterBackend,
    )
    filterset_class = AnnotationLabelFilter
    ordering_fields = (
        "created_at",
        "updated_at",
    )

    def get_queryset(self):
        qs = AnnotationLabel.objects.select_related("owner").order_by("owner")

        # public items or user is owner
        if hasattr(self, "request") and self.request.user.is_authenticated:
            if self.request.user.is_staff:
                return qs.all()
            else:
                return qs.filter(Q(private=False) | Q(owner=self.request.user))
        else:
            return qs.filter(private=False)

    def perform_create(self, serializer):
        if AnnotationLabel.objects.filter(
            owner=self.request.user, slug=serializer.validated_data.get("slug")
        ).exists():
            raise ValidationError(
                {
                    "slug": "The fields owner, slug must make a unique set. (slug: `%s`, owner: %s)"
                    % (
                        serializer.validated_data.get("slug"),
                        self.request.user.username,
                    )
                }
            )
        else:
            serializer.save(owner=self.request.user)


class CaseContentVisibilityMixin:
    """Restrict annotations / markers to what the requester may see.

    Two conditions, both required for non-staff requesters:

    - the label is public or owned by the requester;
    - the case the item belongs to is visible to the requester: accepted, or
      created with one of the requester's own API tokens. This is the rule
      the case endpoints apply (``filter_by_review_status``). Without it an
      annotation would keep exposing a pending or rejected case (its id and
      whatever the annotation says about it) after the case itself is gone
      from the API.

    Staff see everything. With no request (management commands such as
    ``dump_api_data``) the anonymous rule applies.
    """

    def get_queryset(self):
        qs = super().get_queryset()
        request = getattr(self, "request", None)
        user = getattr(request, "user", None)

        if user is not None and user.is_authenticated:
            if user.is_staff:
                return qs
            visible_case = Q(belongs_to__review_status="accepted")
            token_ids = own_token_ids(request, user)
            if token_ids:
                visible_case |= Q(belongs_to__created_by_token_id__in=token_ids)
            return qs.filter(
                Q(label__private=False) | Q(label__owner=user), visible_case
            )

        return qs.filter(label__private=False, belongs_to__review_status="accepted")


class CaseAnnotationViewSet(CaseContentVisibilityMixin, viewsets.ModelViewSet):
    """ViewSet for case annotations.

    Annotations attach a label and optional text to a specific case.
    Visibility follows the label's privacy setting (annotations with private
    labels are only visible to the label owner) and the case's review status
    (see :class:`CaseContentVisibilityMixin`).
    """

    queryset = CaseAnnotation.objects.select_related(
        "belongs_to__court", "label", "label__owner"
    ).order_by("label")
    serializer_class = CaseAnnotationSerializer
    permission_classes = (OwnerPrivatePermission,)

    filter_backends = (DjangoFilterBackend,)
    filterset_class = CaseAnnotationFilter


class CaseMarkerViewSet(CaseContentVisibilityMixin, viewsets.ModelViewSet):
    """ViewSet for case markers.

    Markers highlight specific text ranges within a case document,
    identified by start/end character offsets and associated with an annotation label.
    Visibility follows the same rules as for case annotations.
    """

    queryset = CaseMarker.objects.select_related("belongs_to__court", "label").order_by(
        "label"
    )
    serializer_class = CaseMarkerSerializer
    permission_classes = (OwnerPrivatePermission,)

    filter_backends = (DjangoFilterBackend,)
    filterset_class = CaseAnnotationFilter
