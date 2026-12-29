# Processing

OLDP comes with a data processing pipeline. How to write your own processing step is explained under [Development](development).
In the following we explain the execution of the processing pipeline.

Raw content typically enters OLDP through the
[oldp-ingestor](https://github.com/openlegaldata/oldp-ingestor) scrapers (see
[The OLDP ecosystem](ecosystem.md)); the processing steps below then refine it —
resolving courts, extracting references, and setting review status.


## Django Admin

The most convenient way to execute processing steps is to use the Django admin interface.
For all models (e.g. cases or laws) that have available processing steps, you only need to select the target items
from the list by clicking on the checkboxes and then select one processing step from the action drop-down menu:

![](_static/admin_select_processing_step.png)

Be aware that processing can take time, especially when running complex steps on a large number of items.
Thus, the web server might time out and send you a 500 error message.

## Available content processors

For large data-sets and complex selection of to be processed items, it is recommened to execute the processing over commandline.
Each model comes with an own Django management command:

- Cases
  - Management command: `./manage.py process_cases`
- Laws
  - Management command: `./manage.py process_laws`
- Courts
  - Management command: `./manage.py process_courts`
- References
  - Management command: `./manage.py process_references`

### Parameters

Use the `--help` argument to display a list of available parameters.

```bash
  --input INPUT [INPUT ...]
  --input-handler INPUT_HANDLER
                        Read input from file system
  --order-by ORDER_BY   Order items when reading from DB
  --filter FILTER       Filter items when reading from DB
  --limit LIMIT
  --start START
  --max-lines MAX_LINES
  --source SOURCE       When reading from FS process files differently
                        (serializer)
  --empty               Empty existing index

```

When using `db` as input handler, the parameter `--filter` and `--exclude` are URL-encoded
and support [Django model queries](https://docs.djangoproject.com/en/2.1/topics/db/queries/) (See examples).


### Examples

Find corresponding court to all cases that are currently assign to the default court (default court id = 1):

```bash
./manage.py process_cases --input-handler db --filter court__pk=1 assign_court
```

`assign_court` keeps the slug (= the case URL, `/case/<slug>`) of a case that already had a real court, so re-processing never breaks indexed URLs; a placeholder slug (empty, or from the unknown court) is always replaced. Set `DJANGO_CASE_ASSIGN_COURT_UPDATE_SLUG=True` to re-derive every slug from the newly assigned court instead.

Limit the number of processed cases to 100 and order by last updated date, i.e., process oldest first.

```bash
# Assign court
./manage.py process_cases --input-handler db --filter court__pk=1 --order-by updated_date --limit 100 assign_court

# Extract references
./manage.py process_cases --input-handler db --order-by updated_date --limit 100 extract_refs

```

Cases that are pending review and from courts located in state with id 5, exclude cases by type:

```bash
./manage.py process_cases --input-handler db --filter court__state_id=5&review_status=pending --exclude type=Urteil all
```

Accept currently pending cases with a defined court:

```bash
./manage.py process_cases --input-handler db --order-by updated_date --filter court__pk__gt=1  --limit 100 set_review_accepted
```

The review steps only move items out of `pending`: `set_review_accepted` and
`set_review_rejected` skip cases that are already accepted or rejected, and
`set_review_pending` skips rejected ones (same for courts, laws and law
books), so a case rejected by hand in the admin is never re-published by a
batch run.

This can be also done via the Django shell (`./manage.py shell`):
```python
from oldp.apps.cases.models import Case
Case.objects.filter(court__pk__gt=1, review_status="pending").update(review_status="accepted")
```

## Unassigned citations

A citation whose target is not found is kept as an unassigned `Reference`. How
targets are looked up:

- **Laws:** by the cited book code, then by the codes the book may be stored
  under (`oldp/apps/laws/book_codes.py`): `SGB V` is stored as `SGB 5`, `AO` as
  `AO 1977`, `BauGB` as `BBauG`. Add further abbreviations and names to
  `BOOK_CODE_ALIASES`, but only unambiguous ones: `SchulG` exists in several
  federal states. The REST and MCP citation lookups use the same rules.
  Two kinds of match are refused, because a missing link is better than a wrong
  one: a law whose code names a later year than the citing decision (`GKG 2004`
  for a decision of 2001; an older law of that name is used if there is one),
  and a stored `§` for a citation with `Art.`.
- **Cases:** by court and file number. If the court is missing or unknown, the
  decision date stated right before the file number decides ("Urteil vom
  9. August 2022 - VI ZR 1244/20"). It must match exactly, and only one
  published case may have that file number and date.

Citations are resolved when a case is processed. To retry the unassigned ones
later:

```bash
# After importing cases or law books: only cases that cite something new
python manage.py resolve_unassigned_references --imported-since 2026-12-01

# After changing the rules above: all cases (try --dry-run first)
python manage.py resolve_unassigned_references --dry-run --limit 5000
python manage.py resolve_unassigned_references --min-case-id 120000   # resume
```

The search index and the citing counts are derived from references. Add
`--mark-updated` to set `updated_date` on the changed cases, so that an index
update by date includes them, and run `update_citing_counts` afterwards.

### In the web interface

The references section has a tab for assigned and one for unassigned citations.
Pages show an unassigned citation as a button without a link. A link to the
search for each citation text would give crawlers millions of search pages to
fetch. The button opens a popover with possible matches, a search, and a form to
suggest a match. The last two lead through the login page.

### Suggested matches

Logged-in users can suggest which case or law a citation means. Staff review
the suggestions in the admin under "Citation suggestions":

- **Link only in this document** is the normal choice.
- **Link in all documents** is for citations that cannot mean anything else.
  Several courts can use the same file number, so check the court first.

Accepted suggestions are stored by citation text (`CitationSuggestion`) and are
applied again whenever a document is reprocessed.
