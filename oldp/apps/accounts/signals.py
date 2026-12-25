import logging

from django.conf import settings
from django.contrib.auth.signals import user_logged_in
from django.db.models.signals import post_migrate, post_save, pre_save
from django.dispatch import receiver
from rest_framework.authtoken.models import Token

from oldp.apps.accounts.email_uniqueness import normalize_email
from oldp.apps.accounts.models import UserProfile

logger = logging.getLogger(__name__)


@receiver(pre_save, sender=settings.AUTH_USER_MODEL)
def normalize_user_email(sender, instance=None, **kwargs):
    """Store ``User.email`` lowercased, like allauth stores its addresses.

    Covers users created outside allauth (admin, ``createsuperuser``, shell),
    so exact-match lookups and the unique email index see one spelling.
    """
    if instance.email:
        instance.email = normalize_email(instance.email)


@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def create_auth_token(sender, instance=None, created=False, **kwargs):
    """Give every new user the legacy single API token.

    Not on a replica (``REPLICA_MODE``): it does not route the page that
    shows and renews this token, so the user could neither see nor replace
    it. Users there create their tokens on the token page.
    """
    if created and not getattr(settings, "REPLICA_MODE", False):
        Token.objects.create(user=instance)


@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def create_user_profile(sender, instance=None, created=False, **kwargs):
    """Ensure every user has a UserProfile.

    Uses ``get_or_create`` so it is idempotent and safe for users that predate
    the profile model.
    """
    if created:
        UserProfile.objects.get_or_create(user=instance)


@receiver(user_logged_in)
def cancel_pending_deletion(sender, request, user, **kwargs):
    """Logging in rescues an account that was warned for inactivity.

    Fires for every login (local and social). Clears the deletion-warning
    timestamps so the next ``purge_inactive_users`` run leaves the account
    alone — this is what makes the warning email's "log in to keep your
    account" promise true. A deactivated account cannot log in, so this only
    rescues users during the warning grace window.
    """
    profile = getattr(user, "profile", None)
    if profile is None:
        return
    if profile.cancel_pending_deletion():
        profile.save(
            update_fields=[
                "deletion_warning_sent_at",
                "deletion_scheduled_for",
                "updated",
            ]
        )
        logger.info("Cancelled pending deletion for user %s on login", user.pk)


@receiver(post_migrate)
def name_site_of_replica(sender, **kwargs):
    """Keep the ``Site`` row of a replica in step with its settings.

    allauth takes the name in its mails ("Hello from ...", the subject
    prefix) from the ``Site`` row. Elsewhere that row is edited in the Django
    admin; a replica has no admin, and would greet its users from
    "example.com". So every ``migrate`` on a replica writes ``SITE_TITLE``
    and the host of ``SITE_URL`` into the row.
    """
    if not getattr(settings, "REPLICA_MODE", False):
        return
    if sender.name != "django.contrib.sites":
        return
    from urllib.parse import urlsplit

    from django.contrib.sites.models import Site

    Site.objects.update_or_create(
        pk=settings.SITE_ID,
        defaults={
            "domain": urlsplit(settings.SITE_URL).netloc,
            "name": settings.SITE_TITLE,
        },
    )
    Site.objects.clear_cache()
