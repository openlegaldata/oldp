# Snapshots of the public data

A [replica](replica.md) serves a copy of the public data. This page describes
how that copy is made and kept current: one server **exports** snapshots,
replicas **apply** them. The two never talk to each other. Snapshots are
plain files that the deployment signs, moves and verifies.

It is not a copy of the database. An export contains only rows that are
public and only fields on an allowlist, so user accounts, tokens, review
notes, crawler data and content that is not accepted never leave the
exporting server.

It is not a [data dump](data-dumps.md) either: a dump holds what the API
shows, as one complete file for download; a snapshot holds rows for another
server to apply, and after the first one only what changed.

## What is exported

The allowlist is `oldp/apps/snapshots/public_spec.py`. It names

- the **exported** models, with the exported fields, the rule that makes a
  row public and what happens to a link whose target is not public;
- the models that are **local** to every server (users, tokens, sessions);
- the models that are **withheld** altogether.

[Public data: what a replica receives](snapshot-fields.md) is that file
in readable form. It is generated:

```bash
python manage.py snapshot_spec > docs/snapshot-fields.md
```

**A private source is not exported.** A source with `private=True` stays
on the exporting server, name and homepage included, and its cases arrive
with the default source (id 1) instead. `private` is `True` for a new
source, also one that case ingestion creates, until somebody clears the
flag in the admin: a source reaches a replica only after that. When the flag
of a source changes, the next delta removes or adds the source and moves
its cases.

**Timestamps are exported as the day only**, in UTC (`created_date`,
`updated_date`, `references_extracted_at`). When exactly a row was created,
changed or processed stays on the exporting server. The columns are
timestamps on a replica too, so it stores the day at 00:00 UTC. A change
that moves only the time within a day changes nothing on a replica.

Every model and every field of the project must be classified. A new model
or column fails `oldp.apps.snapshots.tests.test_public_spec` until it is
added to the spec, so nothing reaches a replica, or silently stays behind,
without a decision in a reviewed change. The generated document is checked
by the same tests, which makes each change to the allowlist visible as a
diff of that document.

Rules worth knowing:

- Cases, laws, law books and courts are public when their `review_status`
  is `accepted`. A law also needs an accepted law book.
- Rows that belong to another row (reference markers, related cases, the
  links between cases) are public only together with it.
- A link to a row that is not public is exported as empty
  (`Reference.case`, `Reference.law`, `Law.previous`) or as the default row
  (`Case.court`, `Case.source`). A replica cannot tell that the hidden row
  exists.
- The default court and the default source (id 1) always exist on a
  replica. If the real row is not public, fixed placeholder values are
  exported in its place.
- Withheld columns exist on a replica, because it runs the same schema.
  They hold NULL, the column default or an empty value.

## Snapshots

A snapshot is a directory:

```
manifest.json
rows/<table>.jsonl.gz        one row per line: primary key, hash, values
tombstones/<table>.pks.gz    primary keys to remove (deltas only)
accepted/<table>.pks.gz      all public primary keys of cases, laws,
                             law books and courts
```

- A **full** snapshot holds every public row. It starts a *lineage* (a
  random id) and has sequence number 0. A replica is seeded from it once.
- A **delta** holds what changed since the snapshot before it and has the
  next sequence number of the same lineage.

Every delta carries the complete lists of public primary keys of the four
main models. A replica removes rows that are not on the list, also when the
delta did not announce the removal. So a takedown reaches the replicas even
if the change capture missed it.

`manifest.json` lists every file with its SHA-256, the lineage and sequence
number, the time the data was read, row counts, the release, commit and
image digest of the exporting server and the migration state of the
exported apps. A signature over the manifest therefore covers the whole
snapshot. **Signing, transport and signature verification are the
deployment's job**; oldp writes the files and checks them against the
manifest.

## Change capture

A delta must contain every change, whichever code made it: `save()`,
`bulk_update`, a queryset `update()`, raw SQL, a one-off script. Timestamps
cannot provide that (bulk writes skip `auto_now`, some tables have none,
a deleted row leaves nothing behind). The exporting server therefore
records changes with **database triggers** on the exported tables. They
write the table and primary key of a changed row to `snapshots_dirty`.

- The triggers are generated from the allowlist. An update is recorded only
  if an exported column really changed, so a job that rewrites values that
  are already there exports nothing.
- They are installed only where `SNAPSHOT_CAPTURE_CHANGES` is on, by
  `migrate` (after all migrations, so they always fit the current tables),
  and they are replaced when the allowlist changes.
- Supported databases: MariaDB/MySQL, and SQLite for development and tests.
  The database user that runs `migrate` needs the `TRIGGER` privilege.

```bash
python manage.py snapshot_triggers status    # exit code 1 if incomplete
python manage.py snapshot_triggers install
python manage.py snapshot_triggers drop
```

A broken trigger blocks every write to its table. `snapshot_triggers
drop` is the kill switch; switch `SNAPSHOT_CAPTURE_CHANGES` off as well,
or the next `migrate` installs them again. Changes made without triggers
are not recorded. Replicas then still learn of removed rows (through the
lists of public rows), but of nothing else, until a new full snapshot is
made. The export commands refuse to run while the triggers do not match
the allowlist.

## Exporting

On the exporting server (settings: `SNAPSHOT_CAPTURE_CHANGES=True`):

```bash
# once
python manage.py export_public_snapshot /data/out/full --full
#   ... sign and publish /data/out/full ...
python manage.py snapshot_confirm /data/out/full

# from then on, e.g. nightly
python manage.py export_public_delta /data/out/delta-1
#   ... sign and publish ...
python manage.py snapshot_confirm /data/out/delta-1
```

Exports only read. Each one reads all its data in a single consistent view
of the database, so the rows and the lists of public rows fit together
while the server keeps working.

`snapshot_confirm` tells the server that a snapshot was published. Only
then are its recorded changes removed and the sequence number advanced.
The rules that follow from it:

| Situation | What to do |
|---|---|
| The export failed | Run it again (into a new directory). |
| Export written, publishing failed | Export again with `--discard-unpublished`. The new snapshot has the same sequence number and covers the same changes, and those made since. |
| Published, but the confirmation failed | Run `snapshot_confirm` again on the same directory (only its `manifest.json` is needed). |
| Not sure whether it was published | Look at where replicas fetch from. Never publish a second snapshot under a sequence number that replicas may already have fetched: a replica that applied the first one would skip the second and stay behind. |

An export refuses to start while an earlier one is unconfirmed, because
only the caller knows which of these cases applies.

A new full snapshot (`--full --new-lineage`) starts a new lineage. Existing
replicas cannot continue from it; they are rebuilt.

`python manage.py snapshot_status` prints where the server stands as
JSON: the last confirmed snapshot, an unconfirmed export, the state of the
triggers, the number of recorded changes, and the migration state of the
exported apps (`migrations`, the value a manifest carries under the same
name).

## Applying

On a replica, after the deployment has fetched a snapshot and verified the
signature of its manifest:

```bash
python manage.py apply_public_snapshot /data/in/full
python manage.py search_index build     # then verify and swap, see Elasticsearch

python manage.py apply_public_snapshot /data/in/delta-1
python manage.py search_index sync
```

The command runs only in `REPLICA_MODE` and never in a database that
exports. Before it changes anything it refuses

- files that do not match the hashes in the manifest, or files the manifest
  does not list;
- a snapshot of another format, with other tables or columns, or written
  at another migration state: both servers must run the same release;
- a delta of another lineage, or one that is not the next in the sequence;
- a full snapshot when one was applied before;
- a delta that would remove more than `SNAPSHOT_MAX_DELETE_SHARE`
  (default 5 %) of the cases, laws, law books or courts. `--force` applies
  it anyway, after somebody has looked.

Then it removes rows (with the rows that depend on them), writes new and
changed rows table by table in small transactions, and updates its
book-keeping. A row is written only if its hash differs from the one stored
when it was last received. Applying is therefore safe to repeat: after an
interruption the same snapshot is applied again and finishes the rest. The
API keeps answering while a snapshot is applied; for the length of the run
it can show a mix of old and new rows.

Exit codes: `0` applied; `1` refused or failed, the position in the
sequence is unchanged; `3` applied, but with alerts. Alerts mean that the
change capture missed something: rows were removed that no delta announced,
public rows are missing, or row counts differ from the manifest. The
summary is printed as JSON (`--summary-file` writes it to a file as well).

After a delta, `search_index sync` refreshes the search documents that the
apply step marked in `snapshots_pendingindex` (changed and removed cases
and laws, and cases whose references or court changed). After a full
snapshot the index is built anew.

`GET /api/version/` on a replica reports the applied snapshot in `data`
(lineage, sequence number, time of the data, time it was applied), to an
account that may read it (see [API overview](api/api-overview.md#version));
`manage.py snapshot_status` prints the same on the server itself. The
applied state also records the release, commit and image digest of the
exporting server, which a deployment can use to follow its upgrades. Before
it applies a snapshot, a deployment can compare `migrations` in the
manifest with `migrations` of `snapshot_status`: if they differ, the
replica has to run the release of the exporting server first.

## Tables

| Table | Where | Content |
|---|---|---|
| `snapshots_dirty` | exporting server | changed rows, written by the triggers |
| `snapshots_state` | both | last confirmed export, last applied snapshot |
| `snapshots_rowstate` | replica | hash of every row as it was received |
| `snapshots_pendingindex` | replica | search documents to refresh |

None of them holds content.

### Groups of tables for a deployment

A deployment of a replica treats tables differently depending on who writes
them. `manage.py snapshot_tables <group>` prints the tables of a group,
one per line:

| Group | Tables | Use |
|---|---|---|
| `content` | The exported tables, `snapshots_rowstate` and `snapshots_state` | Filled by snapshots only. Give the serving database user `SELECT` on them and nothing else. A dump of this group is a copy of the content that knows which snapshot it stands at, so deltas can be applied to it. |
| `backup` | Accounts, tokens, OAuth clients, sessions, teams, counted requests, and the permission and model catalogues their rows point to | What a replica must back up so that users can sign in and clients stay connected after a rebuild. It holds credentials. |
| `local` | Everything the replica writes itself, `backup` included | |
| `unused` | Tables that are neither exported nor used on a replica | Empty there. |

`content`, `local` and `unused` together are all tables of the database, and
no table is in two of them. A test checks that, so a table added by a later
release is in a group before it ships.

## Tests

`oldp/apps/snapshots/tests` covers the allowlist, the triggers, export,
apply and the commands. The tests keep an exporting server and a replica in
one test database and swap the table contents between the two. They run on
SQLite with `make test` and on MariaDB in the CI job *Test snapshots with
MariaDB*:

```bash
DATABASE_URL=mysql://root:root@127.0.0.1:3306/oldp \
DJANGO_CONFIGURATION=TestConfiguration \
python manage.py test oldp.apps.snapshots --noinput
```
