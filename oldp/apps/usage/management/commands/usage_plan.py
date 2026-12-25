r"""Manage usage plans (docs/usage.md).

    python manage.py usage_plan add standard --rate-limit-per-hour 5000 \
        --monthly-quota 200000 --max-users 10
    python manage.py usage_plan set standard --monthly-quota 300000
    python manage.py usage_plan set standard --monthly-quota none
    python manage.py usage_plan list

A limit that is not given is not set (``add``) or not changed (``set``).
``none`` removes a limit. Changes apply to the teams on the plan at once.
"""

from django.core.management.base import BaseCommand, CommandError

from oldp.apps.usage import teams
from oldp.apps.usage.models import UsagePlan


def _limit(text):
    """An argument that is a whole number of at least 0, or ``none``."""
    if text.lower() == "none":
        return None
    try:
        value = int(text)
    except ValueError:
        value = -1
    if value < 0:
        raise CommandError(f"{text!r} is neither a whole number nor 'none'.")
    return value


class Command(BaseCommand):
    help = "Create, change or list usage plans."

    def add_arguments(self, parser):
        actions = parser.add_subparsers(dest="action", required=True)
        for name, text in (
            ("add", "Create a plan."),
            ("set", "Change limits of a plan."),
        ):
            action = actions.add_parser(name, help=text)
            action.add_argument("name")
            for limit in teams.LIMITS:
                action.add_argument(
                    "--" + limit.replace("_", "-"),
                    type=_limit,
                    default=argparse_unset,
                    metavar="N|none",
                )
        actions.add_parser("list", help="List all plans.")

    def handle(self, *args, **options):
        try:
            getattr(self, f"_{options['action']}")(options)
        except teams.UsageError as error:
            raise CommandError(str(error)) from error

    @staticmethod
    def _limits(options):
        return {
            limit: options[limit]
            for limit in teams.LIMITS
            if options[limit] is not argparse_unset
        }

    def _add(self, options):
        plan = teams.create_plan(options["name"], **self._limits(options))
        self.stdout.write(self.style.SUCCESS(f"Created {describe(plan)}"))

    def _set(self, options):
        limits = self._limits(options)
        if not limits:
            raise CommandError("Nothing to change: give at least one limit.")
        plan = teams.update_plan(teams.find_plan(options["name"]), **limits)
        self.stdout.write(self.style.SUCCESS(f"Changed {describe(plan)}"))

    def _list(self, options):
        plans = UsagePlan.objects.all()
        for plan in plans:
            self.stdout.write(f"{describe(plan)}, {plan.teams.count()} team(s)")
        self.stdout.write(f"{plans.count()} plan(s).")


#: Marks a limit that was not given on the command line (``None`` is "none").
argparse_unset = object()


def describe(plan) -> str:
    """One line with the limits of a plan."""

    def show(value):
        return "no limit" if value is None else str(value)

    return (
        f"{plan.name}: {show(plan.rate_limit_per_hour)} requests/hour, "
        f"{show(plan.monthly_quota)} requests/month, "
        f"{show(plan.max_users)} members, "
        + (
            "default number of tokens per member"
            if plan.max_tokens_per_user is None
            else f"{plan.max_tokens_per_user} tokens per member"
        )
    )
