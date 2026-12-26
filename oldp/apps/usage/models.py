"""Teams, their usage plans and the counted requests (docs/usage.md).

A team is a group of users who share one budget: the hourly rate limit and
the monthly quota of the team's plan are counted over all members together.
A user without a team keeps the rate limits of the server.
"""

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _


class UsagePlan(models.Model):
    """Limits that apply to every team on the plan. An empty limit is no limit."""

    name = models.CharField(_("Name"), max_length=100, unique=True)
    rate_limit_per_hour = models.PositiveIntegerField(
        _("Requests per hour"),
        null=True,
        blank=True,
        help_text=_(
            "Requests per hour of all members together. Empty: each member "
            "has the rate limit of a user without a team."
        ),
    )
    monthly_quota = models.PositiveBigIntegerField(
        _("Requests per month"),
        null=True,
        blank=True,
        help_text=_("Requests per calendar month of all members together."),
    )
    max_users = models.PositiveIntegerField(
        _("Members"),
        null=True,
        blank=True,
        help_text=_("Largest number of members of a team."),
    )
    max_tokens_per_user = models.PositiveIntegerField(
        _("API tokens per member"),
        null=True,
        blank=True,
        help_text=_("Empty: the server's default number of API tokens."),
    )
    created = models.DateTimeField(_("Created"), auto_now_add=True)
    updated = models.DateTimeField(_("Updated"), auto_now=True)

    class Meta:
        verbose_name = _("Usage plan")
        verbose_name_plural = _("Usage plans")
        ordering = ("name",)

    def __str__(self):
        return self.name


class Team(models.Model):
    """Users who share the budget of one plan.

    Members are the users whose profile points here
    (``UserProfile.team``). A team that is not active is refused at the API
    and the MCP endpoint; its members can still sign in on the web.
    """

    name = models.CharField(_("Name"), max_length=200, unique=True)
    plan = models.ForeignKey(
        UsagePlan,
        verbose_name=_("Plan"),
        on_delete=models.PROTECT,
        related_name="teams",
    )
    active = models.BooleanField(_("Active"), default=True)
    created = models.DateTimeField(_("Created"), auto_now_add=True)
    updated = models.DateTimeField(_("Updated"), auto_now=True)

    class Meta:
        verbose_name = _("Team")
        verbose_name_plural = _("Teams")
        ordering = ("name",)

    def __str__(self):
        return self.name

    def member_count(self) -> int:
        """Number of users in the team."""
        return self.members.count()


class UsageDaily(models.Model):
    """Requests of one user on one day on one surface.

    Written by ``manage.py flush_usage`` from the counters of the running
    server (:mod:`oldp.apps.usage.metering`); nothing else writes here. The
    team is the one the user belonged to when the request was made. A row
    outlives its user: when the user is removed, the count stays with the
    team.
    """

    API = "api"
    SEARCH = "search"
    MCP = "mcp"
    WEB = "web"
    SURFACES = (
        (API, _("REST API")),
        (SEARCH, _("Search API")),
        (MCP, _("MCP")),
        (WEB, _("Web pages")),
    )

    team = models.ForeignKey(
        Team,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="usage",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="usage",
    )
    date = models.DateField(_("Day"))
    surface = models.CharField(_("Surface"), max_length=10, choices=SURFACES)
    count = models.PositiveBigIntegerField(_("Requests"), default=0)

    class Meta:
        verbose_name = _("Usage of a day")
        verbose_name_plural = _("Usage by day")
        indexes = [
            models.Index(fields=["team", "date"], name="usage_daily_team_date"),
            models.Index(fields=["date"], name="usage_daily_date"),
        ]

    def __str__(self):
        return f"{self.date} {self.surface}: {self.count}"


class UsageFlushBatch(models.Model):
    """A batch of counters that was added to :class:`UsageDaily`.

    The row is written in the same transaction as the counts. A batch that
    is offered a second time (the flush stopped before it could delete the
    batch from the counter store) finds its row and is not added again.
    """

    batch_id = models.CharField(max_length=64, unique=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Flushed usage batch")
        verbose_name_plural = _("Flushed usage batches")

    def __str__(self):
        return self.batch_id
