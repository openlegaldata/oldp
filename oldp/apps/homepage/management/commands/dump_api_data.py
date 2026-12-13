import gzip
import json
import logging
import os
import shutil
from datetime import datetime, timezone

from django.conf import settings
from django.core.management import BaseCommand

from oldp.api.urls import router
from oldp.utils.version import get_version

logger = logging.getLogger(__name__)

REVIEW_STATUS_FILTER = "accepted"

# ``citations`` is procedural (not model-backed); ``references`` is a
# denormalised projection of the citation graph that's fully reconstructable
# from the case + law dumps. Neither belongs in a bulk data dump.
SKIP_ENDPOINTS = frozenset({"users", "citations", "references"})


def iter_dump_resources():
    """Yield ``(plural, view_set_cls)`` for every API resource that is dumped.

    Skips nested routes (``cases/search``) and :data:`SKIP_ENDPOINTS`.
    """
    for plural, view_set_cls, _singular in router.registry:
        if "/" in plural or plural in SKIP_ENDPOINTS:
            logger.debug("Skip non-root / procedural endpoint: %s", plural)
            continue
        yield plural, view_set_cls


def build_dump_queryset(view_set_cls, include_lawbook_revisions=False):
    """Build the queryset and serializer for one dumped API resource.

    This is the single place that decides which rows may appear in a
    published dump:

    - models with ``review_status`` are restricted to accepted rows;
    - models that hang off a reviewed parent through ``belongs_to`` (case
      annotations and markers) are restricted to accepted parents, so nothing
      about a pending or rejected case leaves the platform;
    - only the latest ``LawBook`` revision (and its laws) unless
      ``include_lawbook_revisions`` is set.

    Args:
        view_set_cls: A DRF viewset class from the API router.
        include_lawbook_revisions: Export every ``LawBook`` revision.

    Returns:
        Tuple ``(queryset, serializer_cls)``. The queryset is unordered; pass
        it to :func:`iter_keyset`.
    """
    view_set = view_set_cls()
    serializer_cls = view_set.get_serializer_class()
    qs = view_set.get_queryset()

    model = qs.model
    fields = {f.name: f for f in model._meta.get_fields()}
    if "review_status" in fields:
        qs = qs.filter(review_status=REVIEW_STATUS_FILTER)

    parent = getattr(fields.get("belongs_to"), "related_model", None)
    if parent is not None and any(
        f.name == "review_status" for f in parent._meta.get_fields()
    ):
        qs = qs.filter(belongs_to__review_status=REVIEW_STATUS_FILTER)

    if not include_lawbook_revisions:
        if model.__name__ == "LawBook":
            qs = qs.filter(latest=True)
        elif model.__name__ == "Law":
            qs = qs.filter(book__latest=True)

    if model.__name__ == "Case":
        # Same reasoning as the API list path (``CaseViewSet.get_queryset``):
        # with the court JOIN MariaDB leads with ``courts_court`` and
        # filesorts instead of walking the primary key. Courts are fetched
        # per batch instead. ``only()`` keeps ``raw`` and the other fat
        # columns the serializer never reads out of memory.
        from oldp.apps.cases.serializers import CASE_API_FIELDS

        qs = qs.select_related(None).prefetch_related("court").only(*CASE_API_FIELDS)

    return qs, serializer_cls


def iter_keyset(qs, chunk_size, limit=0):
    """Iterate ``qs`` in ascending pk order with bounded memory.

    Runs ``WHERE pk > <last> ORDER BY pk LIMIT <chunk_size>`` per batch.
    ``QuerySet.iterator()`` is not an option here: MySQL / MariaDB have no
    server-side cursors in Django, so ``iterator(chunk_size=...)`` still
    buffers the whole result set in the client. On the production cases
    table that exhausts the host's memory.

    Args:
        qs: Queryset to iterate; its ordering is replaced.
        chunk_size: Rows per query.
        limit: Stop after this many rows (0 = no limit).

    Yields:
        Model instances in ascending primary-key order.
    """
    qs = qs.order_by("pk")
    last_pk = None
    seen = 0
    while True:
        size = chunk_size if limit <= 0 else min(chunk_size, limit - seen)
        if size <= 0:
            return
        batch_qs = qs if last_pk is None else qs.filter(pk__gt=last_pk)
        batch = list(batch_qs[:size])
        if not batch:
            return
        yield from batch
        seen += len(batch)
        last_pk = batch[-1].pk
        if len(batch) < size:
            return


class Command(BaseCommand):
    """Export data to gzipped JSONL using API serializers.

    Each registered API resource is written to ``<plural>.jsonl.gz``. A
    ``manifest.json`` file is written alongside, recording snapshot start
    and completion timestamps, OLDP version, applied filters, and
    per-file row + error counts so that downstream consumers
    (e.g. ``oldp-toolkit``, citation-matching benchmarks) can pin
    against a specific snapshot.

    Records with ``review_status`` are always filtered to ``"accepted"``
    — non-accepted records must never appear in published artifacts. The
    same holds for records attached to a case (annotations, markers): they
    are only written when their case is accepted.

    By default, only the latest revision of each ``LawBook`` (and its
    associated ``Law`` rows) is dumped. Pass ``--include-lawbook-revisions``
    to export every historical revision instead.

    Iteration is in ascending primary-key order so the same prod state
    yields a byte-stable dump across runs. Rows are read in keyset batches
    (see :func:`iter_keyset`), so memory use does not grow with table size.

    :func:`iter_dump_resources`, :func:`build_dump_queryset` and
    :func:`iter_keyset` are importable, so other export scripts can apply
    the same row selection instead of copying it.

    Each output file is written to a sibling ``.partial`` path and
    atomically renamed on success; a killed dump therefore never
    publishes a half-written ``*.jsonl.gz`` or ``manifest.json``.
    Per-row serialisation errors are logged and skipped (counted in
    ``error_count``) rather than aborting the whole dump.

    Usage::

        python manage.py dump_api_data ./workingdir/dumps

    """

    help = "Export API data as gzipped JSONL with manifest"
    chunk_size = 1000

    REVIEW_STATUS_FILTER = REVIEW_STATUS_FILTER

    def add_arguments(self, parser):
        parser.add_argument(
            "output",
            type=str,
            help="Path relative to working directory ({})".format(settings.WORKING_DIR),
        )

        parser.add_argument(
            "--override",
            action="store_true",
            default=False,
            help="Override existing output files",
        )

        parser.add_argument(
            "--limit",
            type=int,
            default=0,
            help="Max. number of records per content type (default: 0, 0=unlimited)",
        )

        parser.add_argument(
            "--include-lawbook-revisions",
            action="store_true",
            default=False,
            help=(
                "Include all LawBook revisions (and their child Laws) in the "
                "dump. By default only books with latest=True are exported."
            ),
        )

    def handle(self, *args, **opts):
        started_at = datetime.now(timezone.utc).isoformat()
        dir_path = os.path.join(settings.WORKING_DIR, opts["output"])

        if os.path.exists(dir_path):
            if opts["override"]:
                shutil.rmtree(dir_path)
            else:
                logger.error("Output directory exist already: %s", dir_path)
                return

        os.mkdir(dir_path)

        include_lawbook_revisions = opts["include_lawbook_revisions"]

        files_manifest = {}
        for plural, view_set_cls in iter_dump_resources():
            file_name = plural + ".jsonl.gz"
            file_path = os.path.join(dir_path, file_name)
            # Write to a sibling ``.partial`` first and rename on success
            # so a killed dump never publishes a half-written *.jsonl.gz.
            partial_path = file_path + ".partial"
            qs, serializer_cls = build_dump_queryset(
                view_set_cls, include_lawbook_revisions
            )

            logger.info("Writing to %s", file_path)

            row_count = 0
            error_count = 0
            with gzip.open(partial_path, "wt", encoding="utf-8") as fh:
                for item in iter_keyset(qs, self.chunk_size, opts["limit"]):
                    try:
                        data = serializer_cls(instance=item).data
                        fh.write(json.dumps(data, ensure_ascii=False) + "\n")
                        row_count += 1
                    except Exception:
                        error_count += 1
                        logger.exception(
                            "Failed to serialize %s pk=%s — skipping",
                            plural,
                            getattr(item, "pk", "?"),
                        )
                    if (row_count + error_count) % self.chunk_size == 0:
                        logger.info(
                            "%s - rows written: %i (errors: %i)",
                            plural,
                            row_count,
                            error_count,
                        )
            os.replace(partial_path, file_path)
            logger.info(
                "%s - rows written (final): %i (errors: %i)",
                plural,
                row_count,
                error_count,
            )

            files_manifest[file_name] = {
                "row_count": row_count,
                "error_count": error_count,
            }

        manifest = {
            "snapshot_started_at": started_at,
            "snapshot_date": datetime.now(timezone.utc).isoformat(),
            "oldp_version": get_version(),
            "filters": {
                "review_status": self.REVIEW_STATUS_FILTER,
                "include_lawbook_revisions": include_lawbook_revisions,
            },
            "files": files_manifest,
        }
        manifest_path = os.path.join(dir_path, "manifest.json")
        manifest_partial = manifest_path + ".partial"
        with open(manifest_partial, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2, ensure_ascii=False)
        os.replace(manifest_partial, manifest_path)

        logger.info("Done")
