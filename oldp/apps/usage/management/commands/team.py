"""Manage teams and their members (docs/usage.md).

    python manage.py team add "Example Firm" --plan standard
    python manage.py team assign "Example Firm" jane@example.com joe@example.com
    python manage.py team unassign jane@example.com
    python manage.py team set "Example Firm" --plan large
    python manage.py team suspend "Example Firm"
    python manage.py team resume "Example Firm"
    python manage.py team show "Example Firm"
    python manage.py team list

The members of a team share the hourly rate limit and the monthly quota of
its plan. ``suspend`` refuses the team's requests at the API and the MCP
endpoint until ``resume``; nothing is deleted.
"""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from oldp.apps.accounts.email_uniqueness import normalize_email
from oldp.apps.usage import metering, teams
from oldp.apps.usage.management.commands.usage_plan import describe
from oldp.apps.usage.models import Team

User = get_user_model()


class Command(BaseCommand):
    help = "Create, change, suspend or list teams, and assign users to them."

    def add_arguments(self, parser):
        actions = parser.add_subparsers(dest="action", required=True)

        add = actions.add_parser("add", help="Create a team.")
        add.add_argument("name")
        add.add_argument("--plan", required=True)

        change = actions.add_parser("set", help="Move a team to another plan.")
        change.add_argument("name")
        change.add_argument("--plan", required=True)

        for name, text in (
            ("suspend", "Refuse the team's requests."),
            ("resume", "Let a suspended team in again."),
            ("show", "Show a team, its members and its usage this month."),
        ):
            actions.add_parser(name, help=text).add_argument("name")

        assign = actions.add_parser("assign", help="Make users members of a team.")
        assign.add_argument("name")
        assign.add_argument("emails", nargs="+", metavar="email")

        unassign = actions.add_parser("unassign", help="Take users out of their team.")
        unassign.add_argument("emails", nargs="+", metavar="email")

        actions.add_parser("list", help="List all teams.")

    def handle(self, *args, **options):
        try:
            getattr(self, f"_{options['action']}")(options)
        except teams.UsageError as error:
            raise CommandError(str(error)) from error

    @staticmethod
    def _users(emails):
        users = []
        for email in emails:
            user = User.objects.filter(email=normalize_email(email)).first()
            if user is None:
                raise teams.UsageError(f"No user with the email address {email}.")
            users.append(user)
        return users

    def _add(self, options):
        team = teams.create_team(options["name"], teams.find_plan(options["plan"]))
        self.stdout.write(
            self.style.SUCCESS(f"Created {team.name} on the plan {team.plan.name}.")
        )

    def _set(self, options):
        team = teams.set_plan(
            teams.find_team(options["name"]), teams.find_plan(options["plan"])
        )
        self.stdout.write(
            self.style.SUCCESS(f"{team.name} is on the plan {team.plan.name} now.")
        )

    def _suspend(self, options):
        team = teams.set_active(teams.find_team(options["name"]), False)
        self.stdout.write(self.style.SUCCESS(f"Suspended {team.name}."))

    def _resume(self, options):
        team = teams.set_active(teams.find_team(options["name"]), True)
        self.stdout.write(self.style.SUCCESS(f"{team.name} is active again."))

    def _assign(self, options):
        team = teams.find_team(options["name"])
        # Every address is looked up before the first user is assigned, so a
        # typo in the third address does not leave two users assigned.
        for user in self._users(options["emails"]):
            teams.assign(user, team)
            self.stdout.write(self.style.SUCCESS(f"{user.email} is in {team.name}."))

    def _unassign(self, options):
        for user in self._users(options["emails"]):
            teams.unassign(user)
            self.stdout.write(self.style.SUCCESS(f"{user.email} is in no team."))

    def _show(self, options):
        team = teams.find_team(options["name"])
        self.stdout.write(f"{team.name} ({'active' if team.active else 'suspended'})")
        self.stdout.write(f"Plan {describe(team.plan)}")
        if metering.enabled():
            quota = metering.quota_of(team)
            if quota is None:
                self.stdout.write("Requests this month: unknown (counter store down)")
            else:
                limit = "no quota" if quota.limit is None else f"of {quota.limit}"
                self.stdout.write(
                    f"Requests this month: {quota.used} {limit}, resets on "
                    f"{quota.resets_on.isoformat()}"
                )
        members = User.objects.filter(profile__team=team).order_by("email")
        for user in members:
            state = "" if user.is_active else " (disabled)"
            self.stdout.write(f"  {user.email}{state}")
        self.stdout.write(f"{members.count()} member(s).")

    def _list(self, options):
        all_teams = Team.objects.select_related("plan")
        for team in all_teams:
            state = "active" if team.active else "suspended"
            self.stdout.write(
                f"{team.name}  {state}, plan {team.plan.name}, "
                f"{team.member_count()} member(s)"
            )
        self.stdout.write(f"{all_teams.count()} team(s).")
