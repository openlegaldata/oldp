"""User accounts on a replica (docs/replica.md).

A replica has no signup and no Django admin. Its operator creates, invites,
disables and removes users with ``manage.py replica_user``, which calls the
functions here. A new user gets an email with a link to set a password and
then manages API tokens on the web.
"""

import logging

from allauth.account.forms import default_token_generator
from allauth.account.models import EmailAddress
from allauth.account.utils import user_pk_to_url_str
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.sessions.models import Session
from django.core.mail import send_mail
from django.db import transaction
from django.template.loader import render_to_string
from django.urls import reverse
from oauth2_provider.models import (
    get_access_token_model,
    get_grant_model,
    get_refresh_token_model,
)

from oldp.apps.accounts.email_uniqueness import normalize_email

logger = logging.getLogger(__name__)

User = get_user_model()


#: Rights beyond reading the data, by the name the command uses. Each is a
#: Django permission (app label, codename) given to the user directly.
RIGHTS = {
    # GET /api/version/: for the account of a monitor or a deploy script.
    "version": ("accounts", "view_version"),
}


class ReplicaUserError(Exception):
    """A request the command cannot carry out, with a message for the operator."""


def _permission(right):
    app_label, codename = RIGHTS[right]
    return Permission.objects.get(content_type__app_label=app_label, codename=codename)


def grant(user, right):
    """Give ``user`` one of :data:`RIGHTS`. Giving it twice changes nothing."""
    user.user_permissions.add(_permission(right))
    logger.info("replica_user_granted user=%s right=%s", user.pk, right)


def revoke(user, right):
    """Take one of :data:`RIGHTS` from ``user``."""
    user.user_permissions.remove(_permission(right))
    logger.info("replica_user_revoked user=%s right=%s", user.pk, right)


def rights_of(user) -> list[str]:
    """Return the names of the :data:`RIGHTS` that ``user`` was given."""
    held = set(user.user_permissions.values_list("content_type__app_label", "codename"))
    return sorted(name for name, permission in RIGHTS.items() if permission in held)


def find_user(email):
    """Return the user with this email address.

    Raises:
        ReplicaUserError: If no user has the address.
    """
    user = User.objects.filter(email=normalize_email(email)).first()
    if user is None:
        raise ReplicaUserError(f"No user with the email address {email}.")
    return user


def _free_username(email):
    """A username derived from the address that no user has yet."""
    max_length = User._meta.get_field("username").max_length
    base = normalize_email(email)[:max_length]
    candidate, number = base, 1
    while User.objects.filter(username=candidate).exists():
        number += 1
        suffix = f"-{number}"
        candidate = base[: max_length - len(suffix)] + suffix
    return candidate


@transaction.atomic
def create_user(email, username=None):
    """Create a user who can sign in once a password is set.

    The user has no usable password until the invitation link is used. The
    email address is stored as verified: the operator vouches for it, and a
    replica has no page on which a user could confirm it.

    Args:
        email: The user's email address, also the login name.
        username: Optional username. Defaults to the email address.

    Returns:
        The new user.

    Raises:
        ReplicaUserError: If the address or the username is taken.
    """
    email = normalize_email(email)
    if (
        User.objects.filter(email=email).exists()
        or EmailAddress.objects.filter(email=email).exists()
    ):
        raise ReplicaUserError(f"A user with the email address {email} exists.")
    if username and User.objects.filter(username=username).exists():
        raise ReplicaUserError(f"The username {username} is taken.")

    user = User(username=username or _free_username(email), email=email)
    user.set_unusable_password()
    user.save()
    EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
    logger.info("replica_user: created user %s", user.pk)
    return user


def _site_url(path):
    return settings.SITE_URL.rstrip("/") + path


def set_password_url(user):
    """A link on which the user sets a password (allauth's reset-from-key page)."""
    path = reverse(
        "account_reset_password_from_key",
        kwargs={
            "uidb36": user_pk_to_url_str(user),
            "key": default_token_generator.make_token(user),
        },
    )
    return _site_url(path)


def render_invitation(user):
    """Return ``(subject, body)`` of the invitation mail."""
    context = {
        "user": user,
        "site_name": settings.SITE_TITLE,
        "set_password_url": set_password_url(user),
        "login_url": _site_url(reverse("account_login")),
        "reset_url": _site_url(reverse("account_reset_password")),
        "valid_days": max(1, settings.PASSWORD_RESET_TIMEOUT // 86400),
    }
    subject = render_to_string("accounts/email/replica_invite_subject.txt", context)
    body = render_to_string("accounts/email/replica_invite_message.txt", context)
    return subject.strip(), body


def send_invitation(user):
    """Mail the user a link to set a password.

    Raises:
        ReplicaUserError: If the user is disabled.
    """
    if not user.is_active:
        raise ReplicaUserError(f"{user.email} is disabled; enable the user first.")
    subject, body = render_invitation(user)
    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [user.email])
    logger.info("replica_user: invitation sent to user %s", user.pk)


def _delete_sessions(user):
    """Sign the user out everywhere. Returns the number of sessions ended."""
    ended = 0
    for session in Session.objects.iterator():
        if session.get_decoded().get("_auth_user_id") == str(user.pk):
            session.delete()
            ended += 1
    return ended


@transaction.atomic
def disable_user(user):
    """Cut off a user without deleting anything the user made.

    ``is_active`` is what every way in checks: the login, the session, API
    tokens and OAuth tokens (``StrictOAuth2Authentication``). The user's
    sessions and OAuth tokens are deleted on top of that, so that enabling
    the user again does not silently bring old connections back; MCP clients
    then sign in anew. API tokens are kept and work again once the user is
    enabled.
    """
    user.is_active = False
    user.save(update_fields=["is_active"])
    for model in (
        get_refresh_token_model(),
        get_access_token_model(),
        get_grant_model(),
    ):
        model.objects.filter(user=user).delete()
    _delete_sessions(user)
    logger.info("replica_user: disabled user %s", user.pk)


def enable_user(user):
    """Let a disabled user sign in again."""
    user.is_active = True
    user.save(update_fields=["is_active"])
    logger.info("replica_user: enabled user %s", user.pk)


def remove_user(user):
    """Delete the user with tokens, sessions and OAuth grants."""
    pk = user.pk
    _delete_sessions(user)
    user.delete()
    logger.info("replica_user: removed user %s", pk)
