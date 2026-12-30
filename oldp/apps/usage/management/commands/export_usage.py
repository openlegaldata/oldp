r"""Write the usage of a month as CSV (docs/usage.md).

    python manage.py export_usage --month 2026-11
    python manage.py export_usage --month 2026-11 --team "Example Firm" \
        --by-day --output /srv/reports/example-firm-2026-11.csv

One line per team, user and surface with the requests of the month; with
``--by-day`` one line per day. Users without a team have an empty team
column. The counters are flushed first, so the report holds every request
counted until now.
"""

import csv
import sys

from django.core.management.base import BaseCommand, CommandError

from oldp.apps.usage import metering, teams


class Command(BaseCommand):
    help = "Write the counted requests of a month as CSV."

    def add_arguments(self, parser):
        parser.add_argument("--month", required=True, metavar="YYYY-MM")
        parser.add_argument("--team", help="Only this team.")
        parser.add_argument(
            "--by-day", action="store_true", help="One line per day, not per month."
        )
        parser.add_argument(
            "--output", metavar="FILE", help="Write to FILE instead of the terminal."
        )
        parser.add_argument(
            "--no-flush",
            action="store_true",
            help="Report what is in the database; do not flush the counters first.",
        )

    def handle(self, *args, **options):
        try:
            month = metering.parse_month(options["month"])
        except ValueError as error:
            raise CommandError(
                f"{options['month']!r} is not a month; write YYYY-MM."
            ) from error
        try:
            team = teams.find_team(options["team"]) if options["team"] else None
        except teams.UsageError as error:
            raise CommandError(str(error)) from error

        if not options["no_flush"]:
            metering.flush()
        lines = metering.usage_rows(month, team=team, by_day=options["by_day"])
        columns = ["team", "plan", "monthly_quota", "user", "surface", "requests"]
        if options["by_day"]:
            columns.insert(4, "date")

        if options["output"]:
            with open(options["output"], "w", newline="", encoding="utf-8") as out:
                self._write(out, columns, lines)
            self.stdout.write(f"{len(lines)} line(s) written to {options['output']}.")
        else:
            self._write(self.stdout if self.stdout else sys.stdout, columns, lines)

    @staticmethod
    def _write(out, columns, lines):
        writer = csv.DictWriter(out, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        for line in lines:
            writer.writerow({key: _cell(line.get(key)) for key in columns})


def _cell(value):
    """A value for a CSV cell, safe to open in a spreadsheet.

    Team names are typed by the operator, email addresses by nobody but the
    operator either, but a cell that starts with ``=``, ``+``, ``-`` or
    ``@`` is run as a formula by spreadsheet programs; it gets a leading
    apostrophe.
    """
    if value is None:
        return ""
    text = str(value)
    if text[:1] in ("=", "+", "-", "@") and not text.lstrip("+-").isdigit():
        return "'" + text
    return text
