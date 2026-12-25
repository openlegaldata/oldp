"""Counting requests per user and team, and the monthly quota (docs/usage.md).

The throttles call :func:`count_request` for every request of a signed-in
user that they let through (``oldp.api.throttling``). It checks the monthly
quota of the user's team and counts the request in the counter store
(:mod:`oldp.apps.usage.store`). ``manage.py flush_usage`` calls
:func:`flush`, which adds the counters to :class:`UsageDaily`.

Counting is keyed on the user and the team, never on the credential: an
OAuth access token of an MCP client is replaced every hour, and all tokens
of a user draw on the same budget.

If the counter store cannot be reached, requests are served and not
counted; the error is logged. A request is never refused because the
counting is down.
"""

import datetime
import logging
from dataclasses import dataclass

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone

from oldp.apps.usage.models import Team, UsageDaily, UsageFlushBatch
from oldp.apps.usage.store import get_store

logger = logging.getLogger(__name__)

SURFACES = tuple(surface for surface, _label in UsageDaily.SURFACES)

#: Lifetime of a month counter: the month itself and time to look back.
MONTH_TTL = 62 * 24 * 3600

#: How long the ids of flushed batches are kept.
BATCH_MEMORY = datetime.timedelta(days=7)


def enabled() -> bool:
    """True if this server counts requests (``USAGE_METERING_ENABLED``)."""
    return bool(getattr(settings, "USAGE_METERING_ENABLED", False))


def team_of(user):
    """Return the user's team with its plan, or ``None``."""
    profile = getattr(user, "profile", None)
    team_id = getattr(profile, "team_id", None)
    if team_id is None:
        return None
    return Team.objects.select_related("plan").filter(pk=team_id).first()


def today() -> datetime.date:
    """The current day in the server's time zone; months follow it."""
    return timezone.localdate()


def month_of(day: datetime.date) -> str:
    """Return ``YYYY-MM`` of ``day``."""
    return f"{day.year:04d}-{day.month:02d}"


def next_month(day: datetime.date) -> datetime.date:
    """Return the first day of the month after ``day``."""
    return (day.replace(day=1) + datetime.timedelta(days=32)).replace(day=1)


def parse_month(text: str) -> datetime.date:
    """Return the first day of the month ``YYYY-MM``.

    Raises:
        ValueError: If ``text`` is not a month.
    """
    return datetime.datetime.strptime(text, "%Y-%m").date()


def _month_key(team_id: int, day: datetime.date) -> str:
    return f"usage:month:{team_id}:{month_of(day)}"


def _field(day: datetime.date, team_id, user_id: int, surface: str) -> str:
    return f"{day.isoformat()}|{team_id or ''}|{user_id}|{surface}"


def _parse_field(field: str):
    """Return ``(day, team_id, user_id, surface)`` of a pending field."""
    day, team_id, user_id, surface = field.split("|")
    if surface not in SURFACES:
        raise ValueError(f"unknown surface {surface!r}")
    return (
        datetime.date.fromisoformat(day),
        int(team_id) if team_id else None,
        int(user_id),
        surface,
    )


def _pending_of_month(store, team_id: int, day: datetime.date) -> int:
    """Requests of the team in the month of ``day`` that are not flushed."""
    total = 0
    for field, count in store.pending().items():
        try:
            field_day, field_team, _user, _surface = _parse_field(field)
        except ValueError:
            continue
        if field_team == team_id and month_of(field_day) == month_of(day):
            total += count
    return total


def _flushed_of_month(team_id: int, day: datetime.date) -> int:
    total = UsageDaily.objects.filter(
        team_id=team_id, date__year=day.year, date__month=day.month
    ).aggregate(total=Sum("count"))["total"]
    return total or 0


def month_used(team, day: datetime.date | None = None) -> int:
    """Return the requests of ``team`` in the month of ``day`` (default: now).

    Read from the team's month counter. A counter that does not exist (the
    first request of a month, or the counter store was emptied) is rebuilt
    from the database and from what is not flushed yet.
    """
    day = day or today()
    store = get_store()
    key = _month_key(team.pk, day)
    used = store.get_int(key)
    if used is None:
        used = _flushed_of_month(team.pk, day) + _pending_of_month(store, team.pk, day)
        store.seed(key, used, MONTH_TTL)
        used = store.get_int(key) or used
    return used


@dataclass(frozen=True)
class Quota:
    """The monthly budget of a team. ``limit`` is ``None`` without a quota."""

    limit: int | None
    used: int
    resets_on: datetime.date

    @property
    def remaining(self) -> int | None:
        """Requests left this month, ``None`` without a quota."""
        return None if self.limit is None else max(0, self.limit - self.used)

    @property
    def exhausted(self) -> bool:
        """True if the quota is used up."""
        return self.limit is not None and self.used >= self.limit

    def seconds_until_reset(self) -> int:
        """Seconds from now until the next month begins."""
        start = timezone.make_aware(
            datetime.datetime.combine(self.resets_on, datetime.time.min)
        )
        return max(1, int((start - timezone.now()).total_seconds()))


def quota_of(team, day: datetime.date | None = None) -> Quota | None:
    """Return the monthly budget of ``team``, or ``None`` if it is unknown.

    Unknown means that the counter store cannot be reached.
    """
    day = day or today()
    try:
        used = month_used(team, day)
    except Exception as error:  # the counter store is down
        logger.error("usage_store_error where=quota error=%s", type(error).__name__)
        return None
    return Quota(limit=team.plan.monthly_quota, used=used, resets_on=next_month(day))


def count_request(user, team, surface: str) -> Quota | None:
    """Count one request of ``user``, unless the team's quota is used up.

    Args:
        user: The signed-in user who makes the request.
        team: The user's team (:func:`team_of`), or ``None``.
        surface: One of :data:`SURFACES`.

    Returns:
        ``None`` if the request was counted (or could not be counted because
        the counter store is down). The exhausted :class:`Quota` if the
        request must be refused; it is not counted then.
    """
    day = today()
    try:
        store = get_store()
        if team is None:
            store.count(_field(day, None, user.pk, surface))
            return None
        quota = Quota(
            limit=team.plan.monthly_quota,
            used=month_used(team, day),
            resets_on=next_month(day),
        )
        if quota.exhausted:
            return quota
        store.count(
            _field(day, team.pk, user.pk, surface),
            month_key=_month_key(team.pk, day),
            ttl=MONTH_TTL,
        )
    except Exception as error:  # the counter store is down: serve, do not count
        logger.error("usage_store_error where=count error=%s", type(error).__name__)
    return None


def flush() -> dict:
    """Add the counters to :class:`UsageDaily`.

    Safe to run at any time and more than once: every batch of counters has
    an id that is stored with its counts in one transaction, so a batch is
    added exactly once even if an earlier run stopped half-way.

    Returns:
        ``{"batches": ..., "requests": ..., "repeated": ...}``: batches
        written, requests in them, and batches that were already written.
    """
    store = get_store()
    result = {"batches": 0, "requests": 0, "repeated": 0}
    known = _Known()
    for batch_id, counts in store.take_batches():
        with transaction.atomic():
            _batch, created = UsageFlushBatch.objects.get_or_create(batch_id=batch_id)
            if created:
                for field, count in sorted(counts.items()):
                    result["requests"] += _add(field, count, known)
        result["batches" if created else "repeated"] += 1
        store.drop_batch(batch_id)
    UsageFlushBatch.objects.filter(created__lt=timezone.now() - BATCH_MEMORY).delete()
    return result


class _Known:
    """Which teams and users exist, looked up once per flush."""

    def __init__(self):
        self._found = {}

    def pk(self, model, pk):
        if pk is None:
            return None
        key = (model, pk)
        if key not in self._found:
            self._found[key] = model.objects.filter(pk=pk).exists()
        return pk if self._found[key] else None


def _add(field: str, count: int, known: _Known) -> int:
    """Add one counter to its row. Returns the number of requests added."""
    try:
        day, team_id, user_id, surface = _parse_field(field)
    except ValueError:
        logger.warning("usage_flush_skipped field=%r count=%s", field, count)
        return 0
    row = {
        # A team or user that is gone meanwhile: the count is kept.
        "team_id": known.pk(Team, team_id),
        "user_id": known.pk(get_user_model(), user_id),
        "date": day,
        "surface": surface,
    }
    existing = UsageDaily.objects.filter(**row).order_by("pk").first()
    if existing is None:
        UsageDaily.objects.create(count=count, **row)
    else:
        UsageDaily.objects.filter(pk=existing.pk).update(count=F("count") + count)
    return count


def usage_rows(month: datetime.date, team=None, by_day: bool = False) -> list[dict]:
    """Return the flushed usage of a month, one dict per line of a report.

    Args:
        month: Any day of the month.
        team: Only this team. Default: every team and the users without one.
        by_day: One line per day instead of one per month.

    Returns:
        Dicts with ``team``, ``plan``, ``monthly_quota``, ``user``,
        ``surface``, ``requests`` and, with ``by_day``, ``date``; sorted by
        team, user, surface and day.
    """
    rows = UsageDaily.objects.filter(date__year=month.year, date__month=month.month)
    if team is not None:
        rows = rows.filter(team=team)
    group = ["team__name", "team__plan__name", "team__plan__monthly_quota"]
    group += ["user__email", "surface"]
    if by_day:
        group.append("date")
    lines = []
    for row in rows.values(*group).annotate(requests=Sum("count")).order_by(*group):
        line = {
            "team": row["team__name"] or "",
            "plan": row["team__plan__name"] or "",
            "monthly_quota": row["team__plan__monthly_quota"],
            "user": row["user__email"] or "(removed user)",
            "surface": row["surface"],
            "requests": row["requests"],
        }
        if by_day:
            line["date"] = row["date"].isoformat()
        lines.append(line)
    return lines
