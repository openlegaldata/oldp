"""Maintain the search index without taking search down.

The app reads and writes the index named by ``ELASTICSEARCH_INDEX``
("oldp"). The operations here keep that name as an *alias* that points at a
concrete, dated index (``oldp_<YYYYmmddHHMM>``). A rebuild fills a new index
next to the one that serves queries and then moves the alias:

    build      create a new index with the current settings and analyzers
               and fill it by primary-key pages
    catchup    send the rows again that changed since a point in time
    reconcile  remove documents whose rows are gone, add missing ones
    verify     analyzers present, document counts match the database
    swap       point the alias at an index, close the one it pointed at
    rollback   open an earlier index again and point the alias back at it
    drop       delete an index the alias does not point at
    status     show the alias and the indices
    refresh    send all rows of a model again to the live index, throttled
    sync       send the documents that ``replication.PendingIndex`` lists
               (a replica, after a delta was applied)

``manage.py search_index`` is the command line of this module.
"""

import datetime
import os
import time
from collections.abc import Callable

from django.conf import settings
from django.utils import timezone
from haystack import connections

ANALYZERS = ("german_legal", "german_legal_search")
MODELS = ("law", "case")

# Signs of an overloaded or briefly unreachable Elasticsearch in an error.
_TRANSIENT = (
    "429",
    "circuit_breaking",
    "Data too large",
    "ConnectionError",
    "ConnectionTimeout",
    "timed out",
    "Connection aborted",
    "Connection reset",
    "ProtocolError",
)


class SearchIndexError(Exception):
    """An index operation was refused or a check failed."""


def configured_name() -> str:
    """The index name the app uses: the alias."""
    return settings.HAYSTACK_CONNECTIONS["default"]["INDEX_NAME"]


def new_index_name(alias: str) -> str:
    """A name for a new index: the alias and the current time."""
    return f"{alias}_{timezone.now():%Y%m%d%H%M}"


def model_index(label: str):
    """Model class and search index of ``case`` or ``law``."""
    from oldp.apps.cases.models import Case
    from oldp.apps.laws.models import Law

    model = {"case": Case, "law": Law}[label]
    return model, connections["default"].get_unified_index().get_index(model)


def content_type(model) -> str:
    """The ``django_ct`` value of the documents of a model."""
    return f"{model._meta.app_label}.{model._meta.model_name}"


class SearchIndexer:
    """The index operations, on the live index or on a named one.

    Args:
        index: Index the documents are read from and written to. Defaults
            to the alias, that is the live index.
        alias: Name the app queries. Defaults to ``ELASTICSEARCH_INDEX``.
        batch_size: Rows per bulk request.
        log: Called with each progress line.
        sleep: Replaces ``time.sleep`` (tests).
    """

    def __init__(
        self,
        index: str | None = None,
        alias: str | None = None,
        batch_size: int = 1000,
        log: Callable[[str], None] = print,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.alias = alias or configured_name()
        self.index_name = index or self.alias
        self.batch_size = batch_size
        self.log = log
        self.sleep = sleep
        self._backend = None

    @property
    def backend(self):
        """A search backend bound to ``index_name``."""
        if self._backend is None:
            engine = connections["default"]
            if self.index_name == configured_name():
                self._backend = engine.get_backend()
            else:
                options = {**engine.options, "INDEX_NAME": self.index_name}
                self._backend = engine.backend(engine.using, **options)
        return self._backend

    @property
    def es(self):
        """The Elasticsearch client."""
        return self.backend.conn

    def alias_targets(self) -> list[str] | None:
        """Indices the alias points at; None if the name is a concrete index."""
        if self.es.indices.exists_alias(name=self.alias):
            return sorted(self.es.indices.get_alias(name=self.alias))
        if self.es.indices.exists(index=self.alias):
            return None
        return []

    # --- writing documents ---------------------------------------------------

    def _update(self, index, batch: list) -> None:
        """Send a batch; back off when Elasticsearch is busy, then halve it."""
        delay = 5
        for _ in range(7):
            try:
                self.backend.update(index, batch)
                return
            except Exception as error:  # the client raises many types
                if not any(sign in str(error) for sign in _TRANSIENT):
                    raise
                self.sleep(delay)
                delay = min(delay * 2, 60)
        if len(batch) <= 1:
            raise SearchIndexError("Elasticsearch rejects even a single document")
        middle = len(batch) // 2
        self._update(index, batch[:middle])
        self._update(index, batch[middle:])

    def index_rows(self, label: str, pks=None, min_pk: int = 0, pause=None) -> int:
        """Send the rows of a model's index queryset, by primary-key pages.

        Walks bare primary keys (no joins, no text columns), then loads each
        page through ``index_queryset()`` with its prefetches.

        Args:
            label: ``case`` or ``law``.
            pks: Restrict to these primary keys.
            min_pk: Start after this primary key (to resume).
            pause: Called with the seconds a batch took (to throttle).

        Returns:
            The number of rows sent.
        """
        _model, index = model_index(label)
        base = index.index_queryset()
        if pks is not None:
            base = base.filter(pk__in=pks)
        total = base.filter(pk__gt=min_pk).count()
        keys = base.order_by("pk").values_list("pk", flat=True)
        last, done, started = min_pk, 0, time.time()
        while True:
            page = list(keys.filter(pk__gt=last)[: self.batch_size])
            if not page:
                break
            batch_started = time.time()
            self._update(index, list(base.filter(pk__in=page)))
            last, done = page[-1], done + len(page)
            if pause:
                pause(time.time() - batch_started)
            rate = done / max(time.time() - started, 1e-6)
            self.log(
                f"{label}: {done:,}/{total:,} last_id={last} {rate:.0f}/s "
                f"ETA {(total - done) / rate / 60 if rate else 0:.1f}m"
            )
        self.log(f"{label}: indexed {done:,} rows in {time.time() - started:.0f}s")
        return done

    def remove(self, model, pks) -> None:
        """Remove the documents of rows of a model."""
        prefix = content_type(model)
        for pk in pks:
            self.backend.remove(f"{prefix}.{pk}")

    def indexed_pks(self, label: str) -> set[int]:
        """Primary keys of all documents of a model in the index."""
        model, _index = model_index(label)
        body = {
            "query": {"term": {"django_ct": content_type(model)}},
            "_source": ["django_id"],
        }
        pks = set()
        result = self.es.search(
            index=self.index_name, body=body, scroll="2m", size=5000
        )
        try:
            while result["hits"]["hits"]:
                pks.update(
                    int(hit["_source"]["django_id"]) for hit in result["hits"]["hits"]
                )
                result = self.es.scroll(scroll_id=result["_scroll_id"], scroll="2m")
        finally:
            self.es.clear_scroll(scroll_id=result["_scroll_id"], ignore=(404,))
        return pks

    # --- operations ----------------------------------------------------------

    def status(self) -> dict:
        """Report the alias, its target and all indices of the alias."""
        targets = self.alias_targets()
        if targets is None:
            self.log(f"'{self.alias}' is a CONCRETE index (not yet an alias)")
        elif not targets:
            self.log(f"'{self.alias}' does not exist")
        else:
            self.log(f"alias '{self.alias}' -> {', '.join(targets)}")
        rows = self.es.cat.indices(
            index=f"{self.alias}*",
            h="index,status,health,docs.count,store.size",
            format="json",
        )
        for row in rows:
            self.log(
                f"  {row['index']:<24} {row['status']:<6} "
                f"{row.get('health') or '-':<6} "
                f"docs={row.get('docs.count') or '-':>9} "
                f"size={row.get('store.size') or '-'}"
            )
        return {"alias": self.alias, "targets": targets, "indices": rows}

    def build(self) -> str:
        """Create ``index_name`` as a new index and fill it. Returns its name."""
        name = self.index_name
        if name == self.alias:
            raise SearchIndexError(
                f"build needs a new index, not the alias '{self.alias}'"
            )
        if not name.startswith(self.alias + "_"):
            raise SearchIndexError(
                f"the new index '{name}' must be named '{self.alias}_<suffix>'"
            )
        if self.es.indices.exists(index=name) or self.es.indices.exists_alias(
            name=name
        ):
            raise SearchIndexError(f"'{name}' already exists")
        self.backend.setup()  # creates the index with analyzers and mapping
        current = self.es.indices.get_settings(
            index=name, name="index.refresh_interval"
        )
        interval = current[name]["settings"]["index"].get("refresh_interval")
        # No refreshes while filling; then the interval the index came with.
        self.es.indices.put_settings(
            index=name, body={"index": {"refresh_interval": "-1"}}
        )
        try:
            for label in MODELS:
                self.index_rows(label)
        finally:
            self.es.indices.put_settings(
                index=name, body={"index": {"refresh_interval": interval}}
            )
            self.es.indices.refresh(index=name)
        self.log(f"built {name}")
        return name

    def catchup(self, since: datetime.datetime) -> None:
        """Send the rows again whose ``updated_date`` is ``since`` or later."""
        if timezone.is_naive(since):
            since = timezone.make_aware(since, datetime.UTC)
        for label in MODELS:
            model, index = model_index(label)
            changed = set(
                model.objects.filter(updated_date__gte=since).values_list(
                    "pk", flat=True
                )
            )
            if not changed:
                self.log(f"{label}: no rows changed since {since.isoformat()}")
                continue
            sent = self.index_rows(label, pks=changed)
            indexed = set(
                index.index_queryset()
                .filter(pk__in=changed)
                .values_list("pk", flat=True)
            )
            gone = changed - indexed
            self.remove(model, gone)
            self.log(
                f"{label}: caught up {sent} changed rows, "
                f"removed {len(gone)} no longer indexed"
            )
        self.es.indices.refresh(index=self.index_name)

    def refresh(
        self, labels, min_pk: int = 0, duty: float = 0.5, max_load: float = 4.0
    ) -> None:
        """Send every row of the models again, resting between batches.

        For bulk changes in the database that leave ``updated_date`` alone,
        which ``catchup`` cannot find.

        Args:
            labels: ``case`` and/or ``law``.
            min_pk: Resume after this primary key.
            duty: Share of the time spent working, in (0, 1].
            max_load: Wait while the 1-minute load average is above this.
        """
        if not 0 < duty <= 1:
            raise SearchIndexError("duty must be in (0, 1]")

        def pause(took: float) -> None:
            self.sleep(took * (1 / duty - 1))
            while os.getloadavg()[0] > max_load:
                self.sleep(10)

        for label in labels:
            self.index_rows(label, min_pk=min_pk, pause=pause)
        self.es.indices.refresh(index=self.index_name)

    def reconcile(self) -> dict:
        """Make the documents match the database: remove orphans, add missing."""
        result = {}
        for label in MODELS:
            model, index = model_index(label)
            in_index = self.indexed_pks(label)
            in_database = set(index.index_queryset().values_list("pk", flat=True))
            orphans = in_index - in_database
            missing = in_database - in_index
            self.remove(model, orphans)
            if missing:
                self.index_rows(label, pks=missing)
            self.log(
                f"{label}: removed {len(orphans)} orphan docs, "
                f"added {len(missing)} missing"
            )
            result[label] = {"removed": len(orphans), "added": len(missing)}
        self.es.indices.refresh(index=self.index_name)
        return result

    def verify(self, tolerance: int = 5) -> None:
        """Check analyzers and document counts.

        Args:
            tolerance: Allowed difference in documents per model (rows keep
                arriving on a server that ingests while this runs).

        Raises:
            SearchIndexError: If an analyzer is missing or a count is off.
        """
        name = self.index_name
        index_settings = self.es.indices.get_settings(index=name)
        concrete = next(iter(index_settings))
        analysis = index_settings[concrete]["settings"]["index"].get("analysis", {})
        missing = [a for a in ANALYZERS if a not in analysis.get("analyzer", {})]
        if missing:
            raise SearchIndexError(
                f"{concrete} is missing analyzers: {', '.join(missing)}"
            )
        self.log(f"{concrete}: analyzers {', '.join(ANALYZERS)} present")
        self.es.indices.refresh(index=name)
        bad = False
        for label in MODELS:
            model, index = model_index(label)
            query = {"query": {"term": {"django_ct": content_type(model)}}}
            in_index = self.es.count(index=name, body=query)["count"]
            in_database = index.index_queryset().count()
            allowed = max(tolerance, int(in_database * 0.0005))
            ok = abs(in_index - in_database) <= allowed
            bad |= not ok
            self.log(
                f"{label}: es={in_index:,} db={in_database:,} "
                f"{'OK' if ok else 'MISMATCH'}"
            )
        if bad:
            raise SearchIndexError("document counts do not match the database")

    def _close(self, names) -> None:
        for name in names:
            self.es.indices.close(index=name)
            self.log(f"closed {name} (kept on disk for a rollback)")

    def swap(self, new: str, migrate: bool = False, keep_open: bool = False) -> None:
        """Point the alias at ``new`` in one step and close the old index.

        Args:
            new: An existing concrete index.
            migrate: Confirm the first swap, which deletes the concrete
                index that still has the alias' name.
            keep_open: Do not close the index the alias pointed at.
        """
        alias = self.alias
        if not self.es.indices.exists(index=new) or self.es.indices.exists_alias(
            name=new
        ):
            raise SearchIndexError(f"'{new}' is not an existing concrete index")
        targets = self.alias_targets()
        if targets is None:
            if not migrate:
                raise SearchIndexError(
                    f"'{alias}' is a concrete index. The first swap deletes it "
                    "(an alias cannot share its name); confirm with --migrate"
                )
            actions = [
                {"add": {"index": new, "alias": alias}},
                {"remove_index": {"index": alias}},
            ]
            old = []
        else:
            if targets == [new]:
                self.log(f"'{alias}' already points at {new}")
                return
            actions = [{"remove": {"index": t, "alias": alias}} for t in targets]
            actions.append({"add": {"index": new, "alias": alias}})
            old = targets
        self.es.indices.update_aliases(body={"actions": actions})
        self.log(
            f"swapped: '{alias}' -> {new} "
            f"(was {', '.join(old) or 'a concrete index or nothing'})"
        )
        if not keep_open:
            self._close(old)

    def rollback(self, to: str) -> None:
        """Open the index ``to`` again and point the alias back at it."""
        if not self.es.indices.exists(index=to):
            raise SearchIndexError(f"'{to}' does not exist")
        self.es.indices.open(index=to)
        self.es.cluster.health(index=to, wait_for_status="yellow", timeout="60s")
        targets = self.alias_targets() or []
        actions = [
            {"remove": {"index": t, "alias": self.alias}} for t in targets if t != to
        ]
        actions.append({"add": {"index": to, "alias": self.alias}})
        self.es.indices.update_aliases(body={"actions": actions})
        self.log(f"rolled back: '{self.alias}' -> {to}")
        self._close([t for t in targets if t != to])
        self.log("rows changed since that index was built are missing: run catchup")

    def drop(self, name: str) -> None:
        """Delete an index of this alias that is not live."""
        targets = self.alias_targets() or []
        if name in targets or name == self.alias:
            raise SearchIndexError(f"'{name}' is live; refusing to delete it")
        if not name.startswith(self.alias + "_"):
            raise SearchIndexError(f"'{name}' is not a '{self.alias}_*' index")
        self.es.indices.delete(index=name)
        self.log(f"deleted {name}")

    def sync(self) -> dict:
        """Send the documents that the apply step of a replica marked.

        Works off ``replication.PendingIndex``: rows that are in the index
        queryset are sent, the documents of all others are removed. An entry
        is deleted only after its document was written, so a failed run is
        continued by the next one.

        Returns:
            Per model, how many documents were sent and removed.
        """
        from oldp.apps.replication.models import PendingIndex

        result = {}
        for label in MODELS:
            model, index = model_index(label)
            entries = PendingIndex.objects.filter(model=model._meta.label)
            sent = removed = 0
            while True:
                page = list(
                    entries.order_by("pk_value").values_list("pk_value", flat=True)[
                        : self.batch_size
                    ]
                )
                if not page:
                    break
                present = list(index.index_queryset().filter(pk__in=page))
                if present:
                    self._update(index, present)
                gone = set(page) - {row.pk for row in present}
                self.remove(model, gone)
                entries.filter(pk_value__in=page).delete()
                sent += len(present)
                removed += len(gone)
            self.log(f"{label}: sent {sent} documents, removed {removed}")
            result[label] = {"sent": sent, "removed": removed}
        if any(r["sent"] or r["removed"] for r in result.values()):
            self.es.indices.refresh(index=self.index_name)
        return result
