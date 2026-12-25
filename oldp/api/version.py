"""Which build is running: ``GET /api/version/``.

Answers for an operator or a deploy script: which release is this, which
commit was the image built from, how far the database schema has been
migrated and, on a replica, how current its copy of the data is. It reports nothing about the caller and reads no
content, so it needs no authentication and is the same for everybody.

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
from rest_framework.permissions import AllowAny
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

import oldp

# The endpoint is open and unthrottled, so the one query it needs is cached
# briefly. Short enough that a deploy script sees a finished migration soon.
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
    from oldp.apps.replication.status import data_state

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


class VersionView(APIView):
    """Version.

    Shows the release, the commit the running image was built from, the
    image digest (when the deployment provides it) and the latest applied
    database migration of each app. On a replica, ``data`` tells which
    snapshot of the public data it serves and from when that is. Needs no
    authentication and does not count against the rate limit.
    """

    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = ()
    renderer_classes = (JSONRenderer,)

    def get(self, request):
        response = Response(version_info())
        # A deploy script must see the new build at once, not a cached answer.
        response["Cache-Control"] = "no-store"
        return response
