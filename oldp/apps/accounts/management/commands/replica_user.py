"""Manage the user accounts of a replica (docs/replica.md).

A replica has no signup and no Django admin, so its operator manages users
here:

    python manage.py replica_user add jane@example.com     # create and invite
    python manage.py replica_user add jane@example.com --no-mail
    python manage.py replica_user invite jane@example.com  # send the link again
    python manage.py replica_user disable jane@example.com
    python manage.py replica_user enable jane@example.com
    python manage.py replica_user remove jane@example.com --yes
    python manage.py replica_user list

``add`` creates the user without a password and mails a link on which the
user sets one. The user then signs in and creates API tokens on the web.
"""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from oldp.apps.accounts import replica_users
from oldp.apps.accounts.models import APIToken

User = get_user_model()


class Command(BaseCommand):
    help = "Create, invite, disable, enable, remove or list the users of a replica."

    def add_arguments(self, parser):
        actions = parser.add_subparsers(dest="action", required=True)

        add = actions.add_parser("add", help="Create a user and mail an invitation.")
        add.add_argument("email")
        add.add_argument("--username", help="Username (default: the email address).")
        add.add_argument(
            "--no-mail",
            action="store_true",
            help="Do not send the invitation; print the link instead.",
        )

        for name, text in (
            ("invite", "Mail a new link to set a password."),
            ("disable", "Cut off a user; tokens are kept."),
            ("enable", "Let a disabled user in again."),
        ):
            actions.add_parser(name, help=text).add_argument("email")

        remove = actions.add_parser("remove", help="Delete a user for good.")
        remove.add_argument("email")
        remove.add_argument("--yes", action="store_true", help="Confirm the deletion.")

        actions.add_parser("list", help="List all users.")

    def handle(self, *args, **options):
        if not getattr(settings, "REPLICA_MODE", False):
            raise CommandError(
                "This command is for replicas (REPLICA_MODE). On other "
                "servers users sign up themselves."
            )
        try:
            getattr(self, f"_{options['action']}")(options)
        except replica_users.ReplicaUserError as error:
            raise CommandError(str(error)) from error

    def _add(self, options):
        user = replica_users.create_user(options["email"], options["username"])
        self.stdout.write(self.style.SUCCESS(f"Created {user.email}."))
        if options["no_mail"]:
            self.stdout.write(
                "No mail sent. Link to set a password (give it to the user "
                f"over a safe channel):\n{replica_users.set_password_url(user)}"
            )
        else:
            replica_users.send_invitation(user)
            self.stdout.write(f"Invitation sent to {user.email}.")

    def _invite(self, options):
        user = replica_users.find_user(options["email"])
        replica_users.send_invitation(user)
        self.stdout.write(self.style.SUCCESS(f"Invitation sent to {user.email}."))

    def _disable(self, options):
        user = replica_users.find_user(options["email"])
        replica_users.disable_user(user)
        self.stdout.write(self.style.SUCCESS(f"Disabled {user.email}."))

    def _enable(self, options):
        user = replica_users.find_user(options["email"])
        replica_users.enable_user(user)
        self.stdout.write(self.style.SUCCESS(f"Enabled {user.email}."))

    def _remove(self, options):
        user = replica_users.find_user(options["email"])
        if not options["yes"]:
            raise CommandError(
                f"This deletes {user.email} with all tokens. Repeat with --yes, "
                "or use 'disable' to keep the account."
            )
        email = user.email
        replica_users.remove_user(user)
        self.stdout.write(self.style.SUCCESS(f"Removed {email}."))

    def _list(self, options):
        users = User.objects.order_by("email")
        for user in users:
            tokens = APIToken.objects.filter(user=user, is_active=True).count()
            state = "active" if user.is_active else "disabled"
            password = "" if user.has_usable_password() else ", no password yet"
            last_login = f"{user.last_login:%Y-%m-%d}" if user.last_login else "never"
            self.stdout.write(
                f"{user.email}  {state}{password}, {tokens} token(s), "
                f"last login {last_login}"
            )
        self.stdout.write(f"{users.count()} user(s).")
