# Templates of the content pages in replica mode

In replica mode this directory comes before the website's templates
(`ReplicaSettings.post_setup`), so the views of the cases, laws, courts and
search apps render these files in place of their own. They extend
`layout_replica.html`, need no JavaScript, link only to routes of
`oldp/urls_replica.py`, and contain no form that writes.

- `cases/`, `courts/`, `laws/`, `search/`: same names as the apps' templates.
- `replica/`: the start page, the page shown when a page view is refused,
  and the parts the pages share (table of cases, pagination, references,
  filter form).

A theme directory (`THEME_DIR/templates`) comes before this one and can
replace any of the files. See docs/replica.md, "Content pages".
