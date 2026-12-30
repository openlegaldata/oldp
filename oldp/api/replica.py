"""Read-only wrapping of API views for replica mode.

DRF applies ``DEFAULT_PERMISSION_CLASSES`` only to views that do not set
their own, and nearly every OLDP view does: the content viewsets use
``HasTokenPermission``, which lets anonymous requests pass; the search and
citation endpoints are open unless a setting restricts them; a few use
``AllowAny``. A default permission class would therefore protect almost
nothing on a replica.

Instead, the replica's URLconf registers every API view through
:func:`read_only`. It subclasses the view so that ``ReplicaReadOnly`` is
checked first, whatever the view or one of its ``@action``s declares, and so
that only the safe HTTP methods are routed at all. A test walks the
replica's routes and fails for a view that was added without the wrapper
(``oldp.api.tests.test_replica_routes``).
"""

from rest_framework import routers

from oldp.apps.accounts.permissions import ReplicaReadOnly

READ_ONLY_METHODS = ["get", "head", "options"]


class ReplicaReadOnlyMixin:
    """Put ``ReplicaReadOnly`` in front of a view's own permissions.

    ``get_permissions()`` is overridden rather than ``permission_classes``,
    because DRF replaces ``permission_classes`` for an ``@action`` that
    declares its own, and several viewsets override ``get_permissions()``.
    """

    http_method_names = READ_ONLY_METHODS

    def get_permissions(self):
        return [ReplicaReadOnly(), *super().get_permissions()]


def read_only(view_class):
    """Return a subclass of ``view_class`` that only signed-in users can read.

    Args:
        view_class: A DRF ``APIView`` or viewset class.

    Returns:
        A new class with the same name, module and docstring (the API docs
        show them) and :class:`ReplicaReadOnlyMixin` first in its bases.
    """
    return type(
        view_class.__name__,
        (ReplicaReadOnlyMixin, view_class),
        {"__module__": view_class.__module__, "__doc__": view_class.__doc__},
    )


def is_read_only(view_class) -> bool:
    """Whether ``view_class`` was made by :func:`read_only`."""
    return isinstance(view_class, type) and issubclass(view_class, ReplicaReadOnlyMixin)


class ReplicaRouter(routers.DefaultRouter):
    """A router whose root view and every registered viewset are read-only."""

    APIRootView = read_only(routers.APIRootView)

    def register(self, prefix, viewset, basename=None):
        """Register ``viewset`` wrapped with :func:`read_only`."""
        if basename is None:
            # Derived from the queryset; do it before wrapping, on the
            # original class, as the default router would.
            basename = self.get_default_basename(viewset)
        super().register(prefix, read_only(viewset), basename=basename)
