"""Plans, teams and their members, as the management commands change them.

There are no admin views for these. ``manage.py usage_plan`` and
``manage.py team`` call the functions here (docs/usage.md).
"""

import logging

from django.db import transaction

from oldp.apps.usage.models import Team, UsagePlan

logger = logging.getLogger(__name__)

#: The limits of a plan that a command can set.
LIMITS = ("rate_limit_per_hour", "monthly_quota", "max_users", "max_tokens_per_user")


class UsageError(Exception):
    """A request that cannot be carried out, with a message for the operator."""


def find_plan(name: str) -> UsagePlan:
    """Return the plan called ``name``.

    Raises:
        UsageError: If there is none.
    """
    plan = UsagePlan.objects.filter(name=name).first()
    if plan is None:
        known = ", ".join(UsagePlan.objects.values_list("name", flat=True)) or "none"
        raise UsageError(f"No plan called {name!r}. Plans: {known}.")
    return plan


def find_team(name: str) -> Team:
    """Return the team called ``name``, with its plan.

    Raises:
        UsageError: If there is none.
    """
    team = Team.objects.select_related("plan").filter(name=name).first()
    if team is None:
        raise UsageError(f"No team called {name!r}.")
    return team


def create_plan(name: str, **limits) -> UsagePlan:
    """Create a plan. Limits that are not given are not set.

    Raises:
        UsageError: If the name is taken.
    """
    if UsagePlan.objects.filter(name=name).exists():
        raise UsageError(f"A plan called {name!r} exists.")
    plan = UsagePlan.objects.create(name=name, **_only_limits(limits))
    logger.info("usage: created plan %s", plan.pk)
    return plan


def update_plan(plan: UsagePlan, **limits) -> UsagePlan:
    """Change limits of a plan. They apply to its teams at once."""
    for field, value in _only_limits(limits).items():
        setattr(plan, field, value)
    plan.save()
    logger.info("usage: changed plan %s", plan.pk)
    return plan


def _only_limits(limits: dict) -> dict:
    unknown = set(limits) - set(LIMITS)
    if unknown:
        raise UsageError(f"Not a limit of a plan: {', '.join(sorted(unknown))}.")
    return limits


def create_team(name: str, plan: UsagePlan) -> Team:
    """Create a team on ``plan``.

    Raises:
        UsageError: If the name is taken.
    """
    if Team.objects.filter(name=name).exists():
        raise UsageError(f"A team called {name!r} exists.")
    team = Team.objects.create(name=name, plan=plan)
    logger.info("usage: created team %s", team.pk)
    return team


def set_plan(team: Team, plan: UsagePlan) -> Team:
    """Move a team to another plan.

    Raises:
        UsageError: If the team has more members than the plan allows.
    """
    members = team.member_count()
    if plan.max_users is not None and members > plan.max_users:
        raise UsageError(
            f"{team.name} has {members} members; the plan {plan.name} allows "
            f"{plan.max_users}."
        )
    team.plan = plan
    team.save(update_fields=["plan", "updated"])
    logger.info("usage: team %s moved to plan %s", team.pk, plan.pk)
    return team


def set_active(team: Team, active: bool) -> Team:
    """Suspend a team, or let it in again."""
    team.active = active
    team.save(update_fields=["active", "updated"])
    logger.info("usage: team %s active=%s", team.pk, active)
    return team


@transaction.atomic
def assign(user, team: Team) -> None:
    """Make ``user`` a member of ``team``; a user is in one team at most.

    Raises:
        UsageError: If the team is full.
    """
    # Lock the team so that two assignments cannot both take the last place.
    team = Team.objects.select_for_update().select_related("plan").get(pk=team.pk)
    profile = user.profile
    if profile.team_id == team.pk:
        return
    limit = team.plan.max_users
    if limit is not None and team.member_count() >= limit:
        raise UsageError(
            f"{team.name} is full: the plan {team.plan.name} allows {limit} members."
        )
    profile.team = team
    profile.save(update_fields=["team", "updated"])
    logger.info("usage: user %s joined team %s", user.pk, team.pk)


def unassign(user) -> None:
    """Take ``user`` out of their team. Counted requests stay with the team."""
    profile = user.profile
    if profile.team_id is None:
        return
    team_id = profile.team_id
    profile.team = None
    profile.save(update_fields=["team", "updated"])
    logger.info("usage: user %s left team %s", user.pk, team_id)
