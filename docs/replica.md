# Replica mode

A **replica** is an OLDP instance that serves a copy of another instance's
public data to signed-in users, read-only. It has no Django admin, no signup
and no way to change content. The REST API and the MCP server are what the
mode is built for first. The content pages (cases, laws, courts, search) are
served too, to signed-in users only: see [Content pages](#content-pages).

Replica mode is a configuration class of the same code and the same image as
the full platform:

```bash
export DJANGO_SETTINGS_MODULE=oldp.settings
export DJANGO_CONFIGURATION=ReplicaConfiguration
```

This page describes what the mode does, how it is enforced, and what to keep
in mind when you change code that a replica runs. How the data gets onto a
replica is a separate topic and not part of this page.

## What a replica serves

| Served | Notes |
| ------ | ----- |
| `api/` | The read endpoints: cases, laws, law books, courts, cities, states, countries, references, citations, both searches, statistics, `whoami`, `version`, schema and docs. |
| `mcp` | The MCP endpoint, plus the OAuth endpoints and discovery documents that MCP clients use to sign a user in. |
| `/`, `case/`, `law/`, `court/`, `search/` | The start page and the [content pages](#content-pages): lists and single pages of cases, laws and courts, and the search. |
| `accounts/login/`, `logout/`, `password/…` | Login and the password pages. |
| `accounts/api/tokens/…` | The pages on which a user lists, creates and revokes API tokens. |
| `pages/<slug>/` | The legal pages of the replica's operator (imprint, privacy policy, terms). |
| `robots.txt` | Disallows everything. |

Not routed, so they answer 404: the Django admin, signup and social login,
the profile, email and newsletter pages, data export and account deletion,
the legacy single-token page, the contact form, annotations, the statistics
pages, `api/users/`, `api/me/…`, `api/token-auth/`, the citation pages,
sitemaps, the OAuth application management pages, and the registry
verification endpoints.

Open without credentials are only: the login and password-reset pages, the
legal pages, `robots.txt`, the stylesheet of the theme and the OAuth
discovery documents. Everything else answers a request without credentials
with `401` (API, MCP) or a redirect to the login page.

`api/version/` (build identity and age of the data, for monitors and deploy
scripts) is closed to ordinary users as well: it needs an account with the
right `version`, see [Accounts](#accounts).

## Where the data comes from

A replica does not ingest anything. It receives signed snapshots of the
public data from another server and applies them with
`apply_public_snapshot`: one full snapshot, then deltas. What is in them,
how they are made and how they are applied is described in
[Snapshots](snapshots.md); the exact list of models and fields in
[Public data: what a replica receives](snapshot-fields.md).
`GET /api/version/` reports in `data` which snapshot a replica serves, to
an account with the right to read it.

Timestamps arrive as the day only: `created_date` and `updated_date` of a
case, law, law book or court read `…T00:00:00Z` on a replica. Many rows
share one value, so a list must not be paged in the order of these fields
alone.

## Read-only, and how that is enforced

Most API views of the platform set their own permission classes, and most of
those let anonymous requests pass. A default permission class would therefore
protect almost nothing. Replica mode does not rely on one layer:

1. **A wrapper around every API view.** `oldp/api/urls_replica.py` registers
   each view through `oldp.api.replica.read_only()` (viewsets through
   `ReplicaRouter`). The wrapper subclasses the view, puts
   `ReplicaReadOnly` in front of the view's own permissions and limits the
   view to `GET`, `HEAD` and `OPTIONS`. `ReplicaReadOnly`
   (`oldp/apps/accounts/permissions.py`) lets signed-in users read and nobody
   write, staff and superusers included.
2. **A test that walks every route.** `oldp/api/tests/test_replica_routes.py`
   collects all routes of `oldp.urls_replica` and checks for each one: no
   content without credentials, a signed-in user can read it, a writing
   request is refused even from a superuser with a token that may write, and
   an answer given to a signed-in user is never served to an anonymous caller
   from a cache. A route that is added without a decision fails this test.
3. **The database user.** A deployment should give the app's database user
   `SELECT` only on the content tables and normal rights on the tables a
   replica writes itself (users, tokens, OAuth, sessions). A missed endpoint
   then fails with a database error instead of changing content. This layer
   is set up by the deployment, not by OLDP.

The API answers in JSON only; the browsable API is switched off.

Routes that take a `POST` by design do not write content: login, logout, the
password pages, token creation and revocation, the OAuth endpoints, client
registration, and `mcp` (a POST-only transport that authenticates every
message itself). They are listed as `ACCEPTS_POST` in the route-walking test.

### Adding a route

- Add API views through `read_only()` or `ReplicaRouter`, never directly.
- A page that only shows something gets `require_safe`; a page that shows
  content goes through `content_page` (see [Content pages](#content-pages)).
- Run `oldp.api.tests.test_replica_routes`. If the new route is meant to be
  open to anonymous callers or to accept a `POST`, add it to the list in that
  test and say why in a comment.

### Content pages

A replica serves the pages for cases, laws, courts and search to its
signed-in users. The rule for them is the rule of the mode: **signed-in
users only, and no registration.** Every content page sends a visitor
without a session to the login page; accounts come from the `replica_user`
command, never from a form. Open without a sign-in stay only the login and
password-reset pages and the legal pages, which the footer of every page
links and which a visitor must be able to read before signing in.

| Page | Route |
| ---- | ----- |
| Start page with a search box and the sections | `/` |
| Cases, filtered by court, state, jurisdiction, level of appeal and date | `/case/` |
| A case | `/case/<slug>`, also `/case/<id>` and `/c/<id>` (redirects) |
| Law books, by first letter | `/law/`, `/law/b/<char>` |
| A law book, a section | `/law/<book>/`, `/law/<book>/<section>` |
| Courts, filtered by state, jurisdiction and level of appeal | `/court/` |
| A court and its cases | `/court/<slug>/` |
| Search over cases and laws | `/search/?q=…` |

The pages are the website's views with other templates.
`oldp/urls_replica.py` routes each view through
`oldp.utils.replica_pages.content_page`, which

- requires a sign-in (`login_required`) and answers only `GET` and `HEAD`,
- applies the checks of the API to the page view: the hourly rate and the
  monthly quota of the user's [team](usage.md) hold for pages and API
  requests together, a suspended team gets `403`, and the page view is
  counted on the surface `web`. A refused page view shows a short page with
  status `429` (and `Retry-After`) or `403` and is not counted. The start
  page and the account pages are not counted;
- switches the shared caches off for the request
  (`oldp.utils.cache_per_user.shared_cache_allowed`): the page cache, the
  cache of a case's data, the cache of the search facets and the cache of
  the "Cited by" panel. A page carries
  the name of the signed-in user, so a response cached for one user must not
  reach another, and a document that a snapshot removes is gone with the
  next request.

**Templates.** The directory `oldp/assets/templates_replica/` is searched
before the apps' templates in replica mode (and nowhere else), so
`cases/case.html` there replaces the website's template of that name. The
replica's templates extend the replica layout, need no JavaScript, link only
to routes a replica has, and show only what a replica receives
([the field list](snapshot-fields.md)): no annotations, no form that stores
something, no link to where a document was collected. The filters of the
list pages are plain HTML selects and date inputs
(`PlainCaseFilter`, `PlainCourtFilter`) in place of the website's
autocomplete widgets. Shared parts (table of cases, pagination, filter form,
references) are in `templates_replica/replica/`.

Not routed: the statistics pages, the autocomplete endpoints of the
website's filter forms, the list of courts by state (the court list has a
state filter), the citation pages and the source pages.

When you add a content page:

- Route it through `content_page` in `oldp/urls_replica.py`. The route test
  fails for a page below `/case/`, `/law/`, `/court/` or `/search/` that is
  not wrapped, and for any page that answers a visitor without a session
  and is not on the list of open routes.
- Give it a template in `templates_replica/` under the name the view
  renders. Without one the view renders the website's template, which links
  to routes a replica does not have and fails to render.
- A view that caches for all users must ask `shared_cache_allowed(request)`
  first.

## Settings

`ReplicaConfiguration` is `ReplicaSettings` plus the base configuration.
`ReplicaSettings` is a plain mixin that must come **first** in the bases of
the configuration class; a country theme defines its own replica class the
same way:

```python
class ReplicaDEConfiguration(ReplicaSettings, BaseDEConfiguration):
    pass
```

(django-configurations copies the settings of every base into the new class
and the first base wins. `ReplicaSettings` first means that nothing in the
other base can undo it.)

### Required from the environment

A replica does not start without these:

| Variable | Comment |
| -------- | ------- |
| `DJANGO_SECRET_KEY` | Its own key, at least 32 characters. The default key is refused. |
| `DJANGO_ALLOWED_HOSTS` | The replica's host names. `*` is refused. |
| `DJANGO_SITE_URL` | Public base URL, used in messages, mails and OAuth discovery. |
| `DJANGO_SITE_TITLE` | The name the replica runs under: on every page, in mails, in the API documentation and in the MCP server. |
| `DJANGO_SITE_EMAIL` | The address users write to. Shown in the footer and in the API documentation. |
| `DJANGO_DEFAULT_FROM_EMAIL` | Sender of the mails, e.g. `Example Law Data <no-reply@example.org>`. |
| `DJANGO_MARKDOWN_PAGES_DIR` | Directory with the operator's legal pages (see below). Must exist. |
| `DJANGO_OPERATOR_<KEY>` | Optional, any number: details of the operator for the legal pages, e.g. `DJANGO_OPERATOR_NAME` for `{{ operator.name }}`. |
| `DJANGO_USAGE_REDIS_URL` | Redis that holds the request counters, e.g. `redis://usage-redis:6379/0`. Not the Redis of the cache; see [Teams, plans and request counting](usage.md#how-the-counting-works). |

The name and the two addresses are required because their defaults name
another site. See [Theme](#theme) for the look.

### Fixed by the mode

These are constants of `ReplicaSettings`. An environment variable cannot
change them, so a mistake in a deployment's environment cannot open a replica.

| Setting | Value | Effect |
| ------- | ----- | ------ |
| `REPLICA_MODE` | `True` | Read by code and templates that differ on a replica. |
| `DEBUG` | `False` | |
| `ROOT_URLCONF` | `oldp.urls_replica` | Only the routes listed above. |
| `ACCOUNT_SIGNUP_OPEN` | `False` | No signup, no social login. |
| `ACCOUNT_PROFILE_PROMPT_ENABLED` | `False` | No redirect to the profile form after login. |
| `MCP_REQUIRE_AUTH` | `True` | `/mcp` answers every request without credentials with `401`. |
| `MCP_DISABLED_TOOLS` | `["submit_feedback"]` | The feedback tool is not offered. |
| `MCP_TRUSTED_ANON_CIDRS` | `[]` | No trusted anonymous ranges. |
| `API_SEARCH_REQUIRE_AUTH`, `API_CITATIONS_REQUIRE_AUTH`, `MCP_SEARCH_REQUIRE_AUTH` | `True` | A second line behind the wrapper. |
| `API_ANON_RESPONSE_CACHE`, `ANON_CACHE_ENABLED` | `False` | No shared cache for anonymous answers, no CDN cache headers. |
| `BASE_LAYOUT_TEMPLATE`, `MICRO_LAYOUT_TEMPLATE` | `layout_replica.html` | See [Pages and layout](#pages-and-layout). |
| Matomo, MCP registry and directory settings | empty | No tracking, no directory listing. |
| `LOG_QUERY_TEXT` | `False` | The application log does not record what users ask for. See [Logging](#logging). |
| `LOG_REQUESTS` | `False` (env `DJANGO_LOG_REQUESTS`) | No log line per request, no caller in the log. See [Logging](#logging). |
| `DEFAULT_EXCEPTION_REPORTER` | `oldp.utils.log_privacy.RequestFreeExceptionReporter` | Error mails contain neither the failed request nor exception messages. |
| `USAGE_METERING_ENABLED` | `True` | Every request of a user is counted, and the monthly quotas of the teams' plans are enforced. See [Accounts](#accounts). |

Logging runs at `INFO`.

Everything else keeps its meaning and can be set as usual, for example the
database, Elasticsearch, cache and email settings, the
[rate limits](configuration.md#rest-api-rate-limits), `DJANGO_API_NUM_PROXIES`,
`DJANGO_API_MAX_PAGE_SIZE`, `DJANGO_ADMINS` and the [theme settings](#theme).

The switches above are ordinary settings with the platform's behaviour as
default; see the [Configuration reference](configuration.md#access-switches).

## Accounts

There is no signup. The operator manages users with a command:

```bash
python manage.py replica_user add jane@example.com      # create and invite
python manage.py replica_user add jane@example.com --no-mail   # print the link instead
python manage.py replica_user invite jane@example.com   # send a new link
python manage.py replica_user disable jane@example.com
python manage.py replica_user enable jane@example.com
python manage.py replica_user remove jane@example.com --yes
python manage.py replica_user grant monitor@example.com version
python manage.py replica_user revoke monitor@example.com version
python manage.py replica_user list
```

- `grant` gives an account a right that ordinary users do not have, and
  `revoke` takes it back. The only right is `version`: reading
  `GET /api/version/`, which tells which build runs and how old the data
  is. Give it to the account whose token a monitor or a deploy script uses,
  not to the accounts of people who read the data. `list` shows who holds
  it. The right is stored with the user (a Django permission,
  `accounts.view_version`) and is part of the identity backup.
- `add` creates the user without a password and with the email address
  marked as verified, and mails a link on which the user sets a password. The
  link is valid for `PASSWORD_RESET_TIMEOUT` (three days by default). With
  `--no-mail` the command prints the link, to be passed on over a safe
  channel. The mail text is in
  `oldp/apps/accounts/templates/accounts/email/replica_invite_*.txt`.
- The user signs in with the email address, lands on the token page and
  creates API tokens there (at most `API_TOKENS_PER_USER_DEFAULT`, or the
  user's own limit). A token's key is shown once.
- `disable` sets the account inactive, which cuts off the login, sessions,
  API tokens and OAuth tokens at once. It also deletes the user's sessions
  and OAuth tokens, so MCP clients have to sign in again after `enable`. API
  tokens are kept and work again once the user is enabled.
- `remove` deletes the user with all tokens.
- Users created on a replica get no legacy single token, because the page
  that shows and renews it is not routed.

The command refuses to run outside replica mode.

### Teams, plans and quotas

Users can be put into teams whose plan sets a shared hourly rate limit and a
monthly quota. `replica_user add jane@example.com --team "Example Firm"`
creates a user in a team. Plans and teams are managed with `manage.py
usage_plan` and `manage.py team`, and `manage.py export_usage` writes the
counted requests of a month as CSV; see
[Teams, plans and request counting](usage.md).

A replica always counts requests. It needs:

- a Redis for the counters (`DJANGO_USAGE_REDIS_URL`) that never evicts keys
  and keeps its data over a restart,
- `manage.py flush_usage` every few minutes from cron.

A user without a team is counted as well and has the server's rate limits and
no monthly quota.

Mails from allauth (password reset) take the site's name from Django's `Site`
row. Every `migrate` on a replica writes `SITE_TITLE` and the host of
`SITE_URL` into that row, so no admin is needed to name it.

## MCP

`MCP_REQUIRE_AUTH` closes the endpoint: `initialize`, `tools/list`,
`tools/call` and every other message without credentials get `401` with the
`WWW-Authenticate` challenge that starts the client's OAuth flow. The
ChatGPT-specific sign-in answer (a `200` tool result) is not used in this
mode. A user signs in with OAuth (the consent page uses the replica layout)
or with an API token in the `Authorization` header.

Client registration (`oauth/register/`) stays open, because MCP clients
register before the user signs in. With `MCP_REQUIRE_AUTH` it accepts only
clients for the authorization-code flow: a client-credentials token belongs
to no user and would never be let in. A deployment should rate limit this
endpoint in its reverse proxy.

`MCP_DISABLED_TOOLS` removes tools at start: they are not listed by
`tools/list`, cannot be called and are left out of `get_platform_info`. The
server instructions of a replica do not mention the feedback tool.

## Logging

By default the application log of a replica has no line per request and
names no caller (`LOG_REQUESTS` is off): a tool call that works leaves
nothing, a failed one its tool, its duration and the class of the error.
What a replica knows about the use of its API is the count per user and day
([Usage metering](usage.md)).

`DJANGO_LOG_REQUESTS=True` turns the request lines on. Then the log has, for
every MCP tool call, the tool, the user or OAuth client, the duration and
the size of the result: who used what, still not what was asked. Arguments,
search queries, error texts of the search backend and the messages of
exceptions are left out either way (`LOG_QUERY_TEXT` is off), and error
mails carry no request data. The details and the tests that guard them are
in the [Configuration reference](configuration.md#what-the-logs-say-about-requests).

The application is not the only thing that logs. A deployment of a replica
has to settle the same question for the layers around it:

| Layer | What it would record | What to do |
| ----- | -------------------- | ---------- |
| Reverse proxy (access log) | Every API request with its query string, e.g. `GET /api/cases/search/?text=…`. | Switch the access log off, to match `LOG_REQUESTS`. Where it is wanted: log the path without the query string (in nginx: `$uri` in place of `$request` in the `log_format`) and keep it only as long as it is needed against abuse. |
| WSGI server (access log) | The same request line. | Switch the access log off (gunicorn: no `--access-logfile`), the proxy has it. |
| Database (slow query log, general log) | SQL statements, with filter values as literals. | Leave the general log off; if the slow query log is on, treat it like the queries themselves and keep it short. |
| Search engine (slow log) | The search request body. | Leave the search slow log off, or treat it the same way. |
| Error tracking services | Requests and local variables. | Not configured by OLDP; adding one brings the question back. |

MCP messages are `POST` bodies, so tool arguments are in none of the access
logs.

## Pages and layout

The HTML pages of a replica are rendered through
`oldp/assets/templates/layout_replica.html` (`BASE_LAYOUT_TEMPLATE` and
`MICRO_LAYOUT_TEMPLATE`). It does not depend on the website's layout, its
Bootstrap build or its header and footer, and it links only to routes a
replica has. A signed-in user gets a bar with the sections (cases, laws,
courts) and a search box below the header. The styles are in
`oldp/assets/static/css/replica.css`, which takes every colour from CSS
custom properties (`--theme-*`) and has gray defaults for all of them.

The shared account templates extend the layout named by the setting, so the
same templates serve the website and the replica. A template that a replica
renders must not use `{% url %}` for a route that only the website has; use
`{% url … as name %}` with `{% if name %}` where a link is optional.

**Legal pages.** `DJANGO_MARKDOWN_PAGES_DIR` must point to a directory with
the operator's own [Markdown pages](static-pages.md): `imprint.md`,
`privacy.md` and `terms.md`. The footer links to those that exist. The
setting is required so that a replica never shows the legal pages that a
theme package ships for another site.

The details of whoever runs the replica (name, address, contact, register
entry) need not be written into these files. A page writes
`{{ operator.name }}`, and the deployment sets `DJANGO_OPERATOR_NAME` in its
environment; any `DJANGO_OPERATOR_<KEY>` works the same way. See
[Static pages, Operator details](static-pages.md#operator-details). A
detail without a value stays on the page as `{{ operator.… }}`, so check the
rendered legal pages for `{{` before going live.

## Theme

A replica takes its name and its look from the deployment, without building
an image. Nothing it shows carries a name that the code ships as a default: a
test walks every route, the mails, the API documentation and the MCP
handshake and searches the answers for them
(`oldp/api/tests/test_replica_routes.py`, `test_replica_theme.py`).

**Name.** `DJANGO_SITE_TITLE` is the name on every page and in page titles,
in mails (also in allauth's, through the `Site` row that `migrate` writes),
in the title and description of the API documentation, and in
`get_platform_info`. The MCP server name of the handshake is made from it
(`Example Law Data` becomes `example-law-data`).

| Variable | Default on a replica | Comment |
| -------- | -------------------- | ------- |
| `DJANGO_SITE_NAME` | the title | Short name, used in a few messages. |
| `DJANGO_API_TERMS_URL` | `DJANGO_SITE_URL` | "More information" and terms link of the API documentation. |
| `DJANGO_MCP_SERVER_NAME` | made from the title | `serverInfo.name` of the MCP handshake. |
| `DJANGO_MCP_PLATFORM_NAME` | the title | Name of the platform in `get_platform_info`. |

**Look.** Every value is a setting, read from the environment. The defaults
are shades of gray, so a replica without a theme has no hue of its own.

| Variable | Default | Comment |
| -------- | ------- | ------- |
| `DJANGO_THEME_PRIMARY_COLOR` | `#404040` | Links and primary buttons. |
| `DJANGO_THEME_ACCENT_COLOR` | `#737373` | Focus outline, highlighted search terms. |
| `DJANGO_THEME_HEADER_BG` | `#2b2b2b` | Background of the header. |
| `DJANGO_THEME_HEADER_TEXT` | `#ffffff` | Text of the header. |
| `DJANGO_THEME_PAGE_BG` | `#f4f4f4` | Background of the page around the cards. |
| `DJANGO_THEME_TEXT_COLOR` | `#1f1f1f` | Text. |
| `DJANGO_THEME_GRADIENT` | `true` | Header, primary buttons and the start page's box get a gradient made from their colour. `false`: flat colours. |
| `DJANGO_THEME_COLOR_SCHEME` | `light` | `light`, `dark`, or `auto` (dark for readers whose system asks for it). |
| `DJANGO_THEME_SCSS` | (empty) | Name of an SCSS file of the theme directory, compiled into `/theme.css` after the palette, e.g. `theme` for `scss/theme.scss`. |
| `DJANGO_THEME_LOGO` | (empty) | Static path of the logo in the header, e.g. `logo.svg`. Empty: the title as text. |
| `DJANGO_THEME_SHOW_TITLE` | `false` | Show the title next to the logo. |
| `DJANGO_THEME_FAVICON` | (empty) | Static path of the favicon. |
| `DJANGO_THEME_CUSTOM_CSS` | (empty) | Static path of one more stylesheet, loaded last. |
| `DJANGO_THEME_SASS_COMMAND` | `sass` | The Sass compiler. The image ships Dart Sass. |

The colours must be hex values (`#rgb`, `#rrggbb` or `#rrggbbaa`).

**How the stylesheet is made.** `/theme.css` is compiled from SCSS when it is
first asked for, once per process. The module
`oldp/assets/static/scss/replica/_palette.scss` takes the six colours and
derives the rest as CSS custom properties: darker and lighter shades of the
primary and the accent colour, the colour of text on a primary button
(white or dark, by the colour's luminance), muted text, borders, the card
surface, the gradients, and the same set again for the dark scheme, where
the page turns dark and links get a lighter shade of the primary colour.
The layout links `theme.css` after `css/replica.css` with a fingerprint of
its content, so browsers may keep it until a value changes.

A theme's own SCSS file (`DJANGO_THEME_SCSS`) is compiled into the same
stylesheet after the palette. It can read the palette's variables:

```scss
@use "replica/palette" as palette;

.replica-header { border-bottom: 3px solid var(--theme-accent); }
@if palette.$gradient {
    .replica-card { border-top: 3px solid palette.$primary; }
}
```

Changed settings take effect with the next start, as all settings do; a
changed SCSS file needs a restart too, because a process compiles once.

Without a Sass compiler (a development machine without the image),
`/theme.css` carries the six base colours only and the layout uses its
built-in gray shades for everything derived: no gradients, no dark scheme,
no SCSS of the theme. `manage.py check` warns about that in replica mode
(`oldp.theme.W001`).

**Theme directory.** `DJANGO_THEME_DIR` names a directory, typically mounted
read-only into the container:

```
theme/
├── static/      logo, favicon, extra stylesheet; found by collectstatic
├── scss/        SCSS of the theme (DJANGO_THEME_SCSS)
└── templates/   templates that replace shipped ones of the same path
```

`templates/` is put first in the template search path and `static/` first in
`STATICFILES_DIRS`, also ahead of the directories of a country theme package.
Run `collectstatic` after changing the static files, as every deployment does
at start. The legal pages are a separate setting
(`DJANGO_MARKDOWN_PAGES_DIR`), which may point into the same directory.

A theme template can replace `layout_replica.html` or change single blocks of
it (`site_name`, `sections`, `footer_links`, `extra_head`, `footer_js`): save
the shipped layout under another name in the theme, extend that, and override
the block. The templates of the [content pages](#content-pages) can be
replaced the same way (`cases/case.html`, `replica/home.html`, …).
Mail texts are templates too (`accounts/email/…`, `account/email/…`). Theme
templates must not use `{% compress %}`: the image's offline manifest does
not know them. They are rendered inside the application, so review them like
code.

**Checked at start.** A replica does not start with a colour that is no hex
value, with an unknown colour scheme, with a `THEME_DIR` that does not
exist, or with a logo, favicon, stylesheet or SCSS file that cannot be
found; the message names the setting. The same checks run as Django system
checks (`manage.py check`, ids `oldp.theme.E…`), which also compile the
theme's SCSS and report what the compiler says. Should the SCSS fail to
compile in a running process all the same, the error is logged
(`theme_scss_failed`) and the stylesheet carries the base colours.

The website does not use these settings: its look is the compiled Bootstrap
theme, and `/theme.css` is routed on a replica only.

## Testing

Tests switch to replica mode with

```python
from oldp.utils.replica_testing import replica_overrides

@override_settings(**replica_overrides())
class MyReplicaTests(TestCase): ...
```

which takes the values from `ReplicaSettings` itself and adds an in-memory
cache and test values for the required settings.

`override_settings` cannot show what is fixed when classes are defined
(renderers, MCP tools) or what happens at start. For that,
`oldp/api/tests/test_replica_configuration.py` boots
`ReplicaConfiguration` in a subprocess and checks, among other things, that
environment variables cannot open a replica and that it refuses to start
with an unsafe configuration.
