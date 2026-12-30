"""Which build is running: ``GET /api/version/``.

Answers for an operator or a deploy script: which release is this, which
commit was the image built from, how far the database schema has been
migrated and, on a replica, how current its copy of the data is.

That tells a stranger exactly which code a server runs, so the endpoint is
closed to visitors and to ordinary users. It answers a user who holds the
permission ``accounts.view_version`` (:data:`VIEW_VERSION_PERMISSION`), and
a superuser. Give the permission to the account a monitor or a deploy
script signs in with: in the Django admin, or on a replica with
``manage.py replica_user grant <email> version``.

The commit comes from the image (``OLDP_GIT_SHA``, set by the ``GIT_SHA``
build argument). The image digest cannot be known inside the image; a
deployment that pins the image by digest passes it in as
``OLDP_IMAGE_DIGEST``.
"""

import re

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from rest_framework.permissions import BasePermission
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

import oldp

#: The Django permission a user needs to read the endpoint. It is declared
#: on ``accounts.APIToken`` (``Meta.permissions``).
VIEW_VERSION_PERMISSION = "accounts.view_version"

# The endpoint is unthrottled, so the one query it needs is cached briefly.
# Short enough that a deploy script sees a finished migration soon.
MIGRATION_STATE_CACHE_KEY = "api:version:state"
MIGRATION_STATE_CACHE_SECONDS = 15

_GIT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_IMAGE_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def git_sha() -> str | None:
    """Return the commit the running image was built from, if it is known.

    A value that does not look like a commit id is treated as unknown, so the
    endpoint never echoes arbitrary environment content.
    """
    value = (getattr(settings, "OLDP_GIT_SHA", "") or "").strip().lower()
    return value if _GIT_SHA_RE.match(value) else None


def image_digest() -> str | None:
    """Return the digest of the running image, if the deployment passed it in.

    Only a ``sha256:<64 hex>`` value is accepted; anything else is unknown.
    """
    value = (getattr(settings, "OLDP_IMAGE_DIGEST", "") or "").strip().lower()
    return value if _IMAGE_DIGEST_RE.match(value) else None


def applied_migrations(app_labels=None) -> dict[str, str]:
    """Return the latest applied migration of each app.

    Migration names start with a zero-padded number, so the latest one is the
    greatest name. Apps without an applied migration are left out.

    Args:
        app_labels: Restrict the result to these apps. All apps when omitted.

    Returns:
        A dict of app label to migration name, sorted by app label.
    """
    latest: dict[str, str] = {}
    for app, name in MigrationRecorder(connection).applied_migrations():
        if app_labels is not None and app not in app_labels:
            continue
        if name > latest.get(app, ""):
            latest[app] = name
    return dict(sorted(latest.items()))


def _database_state() -> dict:
    """Migration state and, on a replica, how current the data is."""
    # Imported here: the app registry is not ready when this module loads.
    from oldp.apps.snapshots.status import data_state

    return {"migrations": applied_migrations(), "data": data_state()}


def version_info() -> dict:
    """Return release, commit, image digest, migration and data state."""
    state = cache.get(MIGRATION_STATE_CACHE_KEY)
    if state is None:
        state = _database_state()
        cache.set(MIGRATION_STATE_CACHE_KEY, state, MIGRATION_STATE_CACHE_SECONDS)
    return {
        "version": oldp.__version__,
        "git_sha": git_sha(),
        "image_digest": image_digest(),
        "migrations": state["migrations"],
        # On a replica: the snapshot of the public data that was applied
        # last. Null on a server that holds the original data.
        "data": state["data"],
    }


class CanViewVersion(BasePermission):
    """Lets in users who hold :data:`VIEW_VERSION_PERMISSION`.

    A signed-in user without the permission is refused, staff included; a
    superuser holds every permission. The permission belongs to the user,
    so it holds for each of the user's API tokens and for a session.
    """

    message = "This account may not read the version of the server."

    def has_permission(self, request, view):
        user = getattr(request, "user", None)
        return bool(
            user and user.is_authenticated and user.has_perm(VIEW_VERSION_PERMISSION)
        )


class VersionView(APIView):
    """Version.

    Shows the release, the commit the running image was built from, the
    image digest (when the deployment provides it) and the latest applied
    database migration of each app. On a replica, ``data`` tells which
    snapshot of the public data it serves and from when that is. Needs an
    account with the permission to view the version; does not count
    against the rate limit.
    """

    permission_classes = (CanViewVersion,)
    # A monitor asks every few minutes; that must not use up a budget.
    throttle_classes = ()
    renderer_classes = (JSONRenderer,)

    def get(self, request):
        response = Response(version_info())
        # A deploy script must see the new build at once, not a cached answer.
        response["Cache-Control"] = "no-store"
        return response
