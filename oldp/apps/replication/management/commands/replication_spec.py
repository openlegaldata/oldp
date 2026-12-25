"""Print what a replica receives, as Markdown.

    python manage.py replication_spec > docs/replication-fields.md

The output is the allowlist of ``oldp/apps/replication/public_spec.py`` in
a form to read and sign off: exported models with their fields and row
rules, withheld fields with the reason, and the models that never leave.
"""

from django.core.management.base import BaseCommand, CommandError

from oldp.apps.replication.describe import describe_spec, unclassified_models


class Command(BaseCommand):
    help = "Print the allowlist of the public-data sync as Markdown."

    def handle(self, *args, **options):
        unclassified = unclassified_models()
        if unclassified:
            raise CommandError(
                "Not classified in public_spec.py: " + ", ".join(unclassified)
            )
        self.stdout.write(describe_spec(), ending="")
