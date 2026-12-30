"""Build, swap and maintain the search index without downtime.

    python manage.py search_index status
    python manage.py search_index build [--index oldp_202701011200]
    python manage.py search_index verify --index oldp_202701011200
    python manage.py search_index swap --index oldp_202701011200
    python manage.py search_index sync          # replica: after a delta

``build`` prints the name of the new index as its last line. See
docs/elasticsearch.md for the whole procedure and
``oldp/apps/search/reindex.py`` for what each step does.
"""

import datetime

from django.core.management.base import BaseCommand, CommandError

from oldp.apps.search.reindex import (
    MODELS,
    SearchIndexer,
    SearchIndexError,
    configured_name,
    new_index_name,
)


class Command(BaseCommand):
    help = "Zero-downtime search index maintenance (build, swap, sync, ...)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--alias",
            default=None,
            help="Name the app queries (default: ELASTICSEARCH_INDEX).",
        )
        parser.add_argument("--batch", type=int, default=1000, help="Rows per request")
        sub = parser.add_subparsers(dest="action", required=True)

        def add(name, with_index=False, **kwargs):
            command = sub.add_parser(name, **kwargs)
            if with_index:
                command.add_argument(
                    "--index",
                    default=None,
                    help="Index to work on (default: the live index).",
                )
            return command

        add("status")
        add("build", with_index=True)
        add("catchup", with_index=True).add_argument(
            "--since", required=True, help="ISO date and time"
        )
        add("reconcile", with_index=True)
        add("verify", with_index=True).add_argument("--tolerance", type=int, default=5)
        refresh = add("refresh")
        refresh.add_argument("--model", nargs="+", choices=MODELS, default=["case"])
        refresh.add_argument("--min-pk", type=int, default=0, help="Resume after this")
        refresh.add_argument("--duty", type=float, default=0.5)
        refresh.add_argument("--max-load", type=float, default=4.0)
        swap = add("swap")
        swap.add_argument("--index", required=True)
        swap.add_argument("--migrate", action="store_true")
        swap.add_argument("--keep-open", action="store_true")
        add("rollback").add_argument("--to", required=True)
        add("drop").add_argument("--index", required=True)
        add("sync")

    def handle(self, *args, **options):
        action = options["action"]
        alias = options["alias"] or configured_name()
        index = options.get("index") if action not in ("swap", "drop") else None
        if action == "build" and not index:
            index = new_index_name(alias)
        indexer = SearchIndexer(
            index=index,
            alias=alias,
            batch_size=options["batch"],
            log=self.stdout.write,
        )
        try:
            if action == "status":
                indexer.status()
            elif action == "build":
                # Last line: the name, for the script that goes on with it.
                self.stdout.write(indexer.build())
            elif action == "catchup":
                indexer.catchup(datetime.datetime.fromisoformat(options["since"]))
            elif action == "reconcile":
                indexer.reconcile()
            elif action == "verify":
                indexer.verify(tolerance=options["tolerance"])
            elif action == "refresh":
                indexer.refresh(
                    options["model"],
                    min_pk=options["min_pk"],
                    duty=options["duty"],
                    max_load=options["max_load"],
                )
            elif action == "swap":
                indexer.swap(
                    options["index"],
                    migrate=options["migrate"],
                    keep_open=options["keep_open"],
                )
            elif action == "rollback":
                indexer.rollback(options["to"])
            elif action == "drop":
                indexer.drop(options["index"])
            elif action == "sync":
                indexer.sync()
        except SearchIndexError as error:
            raise CommandError(str(error)) from error
