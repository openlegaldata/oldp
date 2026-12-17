from django.conf import settings
from django.urls import reverse
from rest_framework import permissions
from rest_framework.exceptions import NotAuthenticated


class SignInPermission(permissions.BasePermission):
    """Base for endpoints a deployment can restrict to signed-in users.

    While ``sign_in_required()`` is false every request passes. While it is
    true, a request without credentials is rejected with a message that says
    how to sign in. The exception is raised here rather than returning
    ``False`` because DRF drops a permission's ``message`` for unauthenticated
    requests and answers with its generic "credentials were not provided".

    Subclasses set ``code`` (the error code of the 401), ``subject`` (the start
    of the message, e.g. ``"The search API is"``) and ``sign_in_required()``.
    """

    code = "authentication_required"
    subject = "This API is"

    def sign_in_required(self) -> bool:
        """Return whether the deployment restricts the endpoint."""
        raise NotImplementedError

    def has_permission(self, request, view):
        if not self.sign_in_required():
            return True
        if request.user and request.user.is_authenticated:
            return True
        raise NotAuthenticated(detail=self._message(), code=self.code)

    def _message(self) -> str:
        site = (getattr(settings, "SITE_URL", "") or "").rstrip("/")
        return (
            f"{self.subject} only available to signed-in users. Create a "
            f"free account at {site}{reverse('account_signup')}, create an API "
            f"token at {site}{reverse('account_api')} and send it with your "
            'request in the header "Authorization: Token <your token>".'
        )


class OwnerPrivatePermission(permissions.BasePermission):
    """Write: Only staff or owner
    Read: not private or owner or staff
    """

    def has_permission(self, request, view):
        if (
            request.method not in permissions.SAFE_METHODS
            and not request.user.is_authenticated
        ):
            return False
        else:
            return True

    def _is_public(self, obj):
        """Check if an object is publicly visible.

        Supports models using review_status (Case, Law, ...) and models
        using a private boolean (AnnotationLabel).
        """
        if hasattr(obj, "review_status"):
            return obj.review_status == "accepted"
        if hasattr(obj, "private"):
            return not obj.private
        return True

    def has_object_permission(self, request, view, obj):
        # Read requests
        if request.method in permissions.SAFE_METHODS:
            if request.user.is_authenticated:
                if request.user.is_staff:
                    return True
                else:
                    return self._is_public(obj) or obj.get_owner() == request.user
            else:
                return self._is_public(obj)
        else:
            # Write requests
            if request.user.is_authenticated:
                if request.user.is_staff:
                    return True
                else:
                    return obj.get_owner() == request.user
            else:
                return False
