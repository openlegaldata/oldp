# Configuration reference

OLDP is configured through [django-configurations](https://django-configurations.readthedocs.io/en/stable/).
Settings live in `src/oldp/settings.py` and are grouped into predefined
configuration classes selected with the `DJANGO_CONFIGURATION` environment
variable. Most individual settings can additionally be overridden through
environment variables (all prefixed with `DJANGO_`).

This page is the **single source of truth** for OLDP's environment variables.
Other pages (the [README](https://github.com/openlegaldata/oldp#readme),
[Getting Started](getting-started.md), [Deployment](deployment.md)) link here
rather than restating the table.

## Configuration classes

Set `DJANGO_CONFIGURATION` to one of:

| Class | Use case |
| ----- | -------- |
| `DevConfiguration` | Local development (default). `DEBUG=True`, verbose logging. |
| `ProdConfiguration` | Production. Requires `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS`, etc. |
| `TestConfiguration` | Automated tests. Uses SQLite and a mock Elasticsearch backend by default. |
| `ReplicaConfiguration` | A read-only API and MCP server for signed-in users, without website, admin or signup. Requires `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS`, `DJANGO_SITE_URL` and `DJANGO_MARKDOWN_PAGES_DIR`, and fixes a number of settings that the environment cannot change. See [Replica mode](replica.md). |

```bash
export DJANGO_SETTINGS_MODULE=oldp.settings
export DJANGO_CONFIGURATION=DevConfiguration
```

When running with the German theme, point `DJANGO_SETTINGS_MODULE` at the theme
package instead — see [The OLDP ecosystem](ecosystem.md) and the
[oldp-de](https://github.com/openlegaldata/oldp-de) project.

## Core / Django

| Variable name | Default value | Comment |
| ------------- | ------------- | ------- |
| `DJANGO_SETTINGS_MODULE` | `oldp.settings` | Tells Django which settings file to use (Python path syntax). |
| `DJANGO_CONFIGURATION` | `DevConfiguration` | Predefined settings class: `DevConfiguration`, `ProdConfiguration`, `TestConfiguration` or `ReplicaConfiguration`. |
| `DJANGO_SECRET_KEY` | `None` | Set this to a secret value in production mode. |
| `DJANGO_DEBUG` | `True` | Enable to show debugging messages and errors. |
| `DJANGO_ADMINS` | `Admin,admin@openlegaldata.io` | Format: `Foo,foo@site.com;Bar,bar@site.com` |
| `DJANGO_SITE_URL` | `http://localhost:8000` | Canonical public base URL, used for absolute URLs and MCP OAuth discovery. Set to the HTTPS production origin, e.g. `https://de.openlegaldata.io`. |
| `DJANGO_ALLOWED_HOSTS` | `None` | Format: `foo.com,bar.net` |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | (empty) | Trusted browser origins for CSRF and MCP Origin validation. Format: `https://de.openlegaldata.io,https://*.example.org` |
| `DJANGO_LANGUAGES_DOMAINS` | | Format: `{'de.foo.com':'de','fr.foo.com':'fr'}` |
| `DJANGO_TIME_ZONE` | `UTC` | Time zone. |
| `DJANGO_TOP_LAW_BOOKS` | (empty) | Comma-separated `LawBook` slugs surfaced as "top books" on `/law/`, in the order listed. Empty hides the top block. Example: `gg,bgb,stgb,hgb,estg` |

## Build identity

Reported by [`GET /api/version/`](api/api-overview.md#version), to accounts
with the permission to read it. Unlike the other variables these two have no
`DJANGO_` prefix.

| Variable name | Default value | Comment |
| ------------- | ------------- | ------- |
| `OLDP_GIT_SHA` | (empty) | Commit the image was built from. Set inside the image by the `GIT_SHA` build argument (`docker build --build-arg GIT_SHA=$(git rev-parse HEAD)`); the published images have it. Not something a deployment sets. |
| `OLDP_IMAGE_DIGEST` | (empty) | Digest of the running image (`sha256:` followed by 64 hex digits). An image cannot know its own digest, so a deployment that pins the image by digest passes the same value to the container. See [Docker](docker.md#published-images). |

A value that is not a commit id or a digest is reported as `null`.

## Database

| Variable name | Default value | Comment |
| ------------- | ------------- | ------- |
| `DATABASE_URL` | `mysql://oldp:oldp@127.0.0.1/oldp` | Database connection (usually MySQL or SQLite). |
| `DJANGO_DB_CONN_MAX_AGE` | `0` | Seconds a database connection is kept open and reused by later requests of the same worker thread (`CONN_MAX_AGE`). `0` opens a new connection per request. In production a value like `60` saves the connect and session setup on every request; the database then holds up to one connection per worker thread (workers × threads), so keep that below its `max_connections`. Reused connections are checked before use (`CONN_HEALTH_CHECKS`). |

## Snapshots of the public data

For a server that exports the public data to [replicas](replica.md), and for
the replicas. See [Snapshots](snapshots.md).

| Variable name | Default value | Comment |
| ------------- | ------------- | ------- |
| `DJANGO_SNAPSHOT_CAPTURE_CHANGES` | `False` | Record every change to an exported table with database triggers, so that deltas can be exported. Switch it on only on the server that exports. `migrate` then installs and updates the triggers; the database user needs the `TRIGGER` privilege. |
| `DJANGO_SNAPSHOT_MAX_DELETE_SHARE` | `0.05` | Replica: share of the cases, laws, law books or courts that one delta may remove before `apply_public_snapshot` refuses it (`--force` overrides). |

## Elasticsearch

| Variable name | Default value | Comment |
| ------------- | ------------- | ------- |
| `DJANGO_ELASTICSEARCH_URL` | `http://localhost:9200/` | Elasticsearch connection (scheme, host, port). |
| `DJANGO_ELASTICSEARCH_INDEX` | `oldp` | Elasticsearch index name. |

See [Elasticsearch](elasticsearch.md) for index management and reindexing.

## Caching (Redis / file cache)

| Variable name | Default value | Comment |
| ------------- | ------------- | ------- |
| `DJANGO_CACHE_DISABLE` | `False` | Set to `True` to disable cache (Redis). |
| `DJANGO_CACHE_BACKEND` | `file` | Cache backend selector. Set to `redis` to use `django-redis`. |
| `DJANGO_CACHE_TTL` | `21600` (6 h) | Default TTL in seconds for cached API and HTML views (`@cache_page(CACHE_TTL)`). |
| `DJANGO_CACHE_TTL_STATS` | `86400` (24 h) | TTL in seconds for stats endpoints, which aggregate over the full corpus. |
| `DJANGO_REDIS_URL` | `redis://127.0.0.1:6379/1` | Redis cache URL when `DJANGO_CACHE_BACKEND=redis`. |
| `DJANGO_CACHE_REDIS_COMPRESS` | `True` | zlib-compress Redis cache values. Cached HTML and pages shrink several-fold, so the same Redis `maxmemory` holds several times more entries. Uncompressed entries are still read, so toggling it needs no flush. |
| `DJANGO_FILE_CACHE_LOCATION` | `/var/tmp/django_cache` | File cache directory when `DJANGO_CACHE_BACKEND=file`; must be writable by the app. |

## Anonymous CDN cache

These tune `AnonymousPublicCacheMiddleware`, which makes anonymous public pages
CDN-cacheable.

| Variable name | Default value | Comment |
| ------------- | ------------- | ------- |
| `DJANGO_ANON_CACHE_ENABLED` | `True` | Master switch for `AnonymousPublicCacheMiddleware` (strips `Vary: Cookie` / `Set-Cookie` and emits `Cache-Control: public` for anonymous GET/HEAD on public pages so a CDN can cache them). |
| `DJANGO_ANON_CACHE_PATH_PREFIXES` | `/case/,/law/,/court/,/pages/,/search/` | Comma-separated URL prefixes treated as anonymous-cacheable. |
| `DJANGO_ANON_CACHE_PATHS_EXACT` | `/` | Comma-separated exact paths treated as anonymous-cacheable (e.g. the homepage). |
| `DJANGO_ANON_CACHE_S_MAXAGE` | `600` | CDN edge TTL in seconds for anonymous public-cacheable responses. |
| `DJANGO_ANON_CACHE_MAX_AGE` | `60` | Browser TTL in seconds for anonymous public-cacheable responses. |
| `DJANGO_GZIP_ENABLED` | `True` | Compress responses in Django (`GZipMiddleware`). Set to `False` when the web server or CDN in front compresses anyway (for nginx: `gzip on` with `gzip_types` covering `application/json`, and `gzip_proxied any` behind another proxy), so the app does not spend CPU on it. |

## REST API rate limits

Rates are written as `<count>/<period>`, where the period is `second`, `minute`, `hour` or `day` (or `s`, `sec`, `m`, `min`, `h`, `d`), e.g. `500/hour`. A value in any other form stops the app at startup.

| Variable name | Default value | Comment |
| ------------- | ------------- | ------- |
| `DJANGO_API_ANON_RATE` | `100/day` | REST API requests without authentication, per IP address. |
| `DJANGO_API_USER_RATE` | `500/hour` | Requests of a signed-in user, per user. REST API and authenticated MCP requests share this budget. |
| `DJANGO_API_ENRICHED_RATE` | `1000/hour` | Same budget for users who have completed their profile. |

| `DJANGO_API_NUM_PROXIES` | (unset) | Number of reverse proxies in front of the app (Django REST framework's [`NUM_PROXIES`](https://www.django-rest-framework.org/api-guide/throttling/#how-clients-are-identified)). Set it to `1` when one proxy such as nginx appends the client address to `X-Forwarded-For`. Unset, the whole header is the client identity: a proxied request is then never recognised as coming from `DJANGO_MCP_TRUSTED_ANON_CIDRS`, and a client can change its anonymous rate-limit identity by sending the header itself. |

The rate values end up in `REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]` (`anon`, `user`, `enriched`). The throttles, `GET /api/whoami/`, the MCP `whoami` tool, the profile page and the `{{ limits.* }}` placeholders in [static pages](static-pages.md#settings-values-in-pages) all read them from there, so a changed rate shows up everywhere after a restart. Counters are kept in the cache; a request history that is already over a lowered limit is throttled until it ages out of the window.

A single API token can get its own hourly limit in the admin (`APIToken.rate_limit`), which takes precedence over these rates. The anonymous MCP rates are separate, see `DJANGO_MCP_ANON_RATE` and `DJANGO_MCP_TRUSTED_ANON_RATE` below.

### Teams, plans and request counting

Users can be grouped into teams whose plan sets an hourly rate and a monthly quota for all members together; see [Teams, plans and request counting](usage.md). The order of the hourly rates is: the token's own limit, the plan of the user's team, the rate for completed profiles, `DJANGO_API_USER_RATE`.

| Variable name | Default value | Comment |
| ------------- | ------------- | ------- |
| `DJANGO_USAGE_METERING_ENABLED` | `False` | Count the requests of signed-in users per user, team, day and surface, and enforce the monthly quota of a team's plan. Always on in [replica mode](replica.md). |
| `DJANGO_USAGE_REDIS_URL` | (empty) | Redis for the counters, e.g. `redis://usage-redis:6379/0`. It must never evict keys, so it cannot be the Redis of the cache. Empty: the counters live in the memory of the process (tests, one-process development server). Required in replica mode. |
| `DJANGO_API_TOKENS_PER_USER_DEFAULT` | `5` | API tokens a user may create, unless the user or the plan of the user's team has its own limit. |

## REST API search access

| Variable name | Default value | Comment |
| ------------- | ------------- | ------- |
| `DJANGO_API_SEARCH_REQUIRE_AUTH` | `False` | Set to `True` to restrict the full-text search endpoints `/api/cases/search/` and `/api/laws/search/` to signed-in users (API token or session). Requests without credentials get `401` with code `search_authentication_required` and a message that says how to sign up and send a token. |

Only these two REST endpoints are affected. The citation graph endpoints have [their own switch](#rest-api-citation-access). All other API endpoints and the web search at `/search/` keep their own access rules. The search tools of the MCP server have a separate switch, `DJANGO_MCP_SEARCH_REQUIRE_AUTH` (see [MCP server](#mcp-server)); the two can be turned on independently. While the restriction is on, the anonymous response cache is skipped for the two endpoints, so results cached earlier are not served to anonymous callers.

## REST API citation access

| Variable name | Default value | Comment |
| ------------- | ------------- | ------- |
| `DJANGO_API_CITATIONS_REQUIRE_AUTH` | `False` | Set to `True` to restrict the citation graph endpoints to signed-in users (API token or session): `references/`, `citing_cases/` and `citing_laws/` below `/api/cases/<id>/` and `/api/laws/<id>/`, and the flat `/api/references/`. Requests without credentials get `401` with code `citations_authentication_required` and a message that says how to sign up and send a token. |

Everything else stays as it is: the case and law endpoints themselves, `/api/citations/validate/`, the citations shown on the website, and the citation tools of the MCP server (see `DJANGO_MCP_SEARCH_REQUIRE_AUTH` below for those that query Elasticsearch). The switch is independent of `DJANGO_API_SEARCH_REQUIRE_AUTH`, so with only this one on, the search filters `cited_law_book`, `cited_law_section` and `cited_case` still work without an account. As with the search switch, results cached earlier are not served to anonymous callers.

## Access switches

Switches for deployments that are not an open website. Each defaults to the platform's usual behaviour. [Replica mode](replica.md) sets them as constants, so there they cannot be changed from the environment.

| Variable name | Default value | Comment |
| ------------- | ------------- | ------- |
| `DJANGO_ACCOUNT_SIGNUP_OPEN` | `True` | Whether visitors can create an account themselves. `False` closes the signup form and social login (no provider is configured, whatever the OAuth client variables say); the messages that ask API callers to sign in then point at the login page instead of the signup page, and the rate-limit hints no longer offer a free account. |
| `DJANGO_ACCOUNT_PROFILE_PROMPT_ENABLED` | `True` | Whether users with an incomplete profile are sent to the profile form after login and offered a higher rate limit for completing it. |
| `DJANGO_API_MAX_PAGE_SIZE` | `1000` | Largest `limit` / `page_size` a REST API request may ask for. Larger values are cut to this number. |
| `DJANGO_API_ANON_RESPONSE_CACHE` | `True` | Whether the read API keeps one shared cache of the answers to requests without credentials. `False` switches it off altogether, for deployments whose API has no anonymous access. |
| `DJANGO_MCP_REQUIRE_AUTH` | `False` | `True` closes the MCP endpoint to requests without credentials: every message, connection setup included, gets `401` with the OAuth challenge. Client registration then only accepts clients for the authorization-code flow. See [MCP Server](mcp.md#closed-servers). |
| `DJANGO_MCP_DISABLED_TOOLS` | (empty) | Comma-separated names of MCP tools to take off the server, e.g. `submit_feedback`. A removed tool is not listed, cannot be called and is left out of `get_platform_info`. An unknown name is logged at start. |

Two settings have no environment variable and are set by a configuration class: `BASE_LAYOUT_TEMPLATE` (`layout.html`), the template that frames every page, and `MICRO_LAYOUT_TEMPLATE` (`micro_layout.html`), the bare frame of the error pages and the OAuth consent page.

## MCP server

See [MCP Server](mcp.md) for the full tool catalogue.

| Variable name | Default value | Comment |
| ------------- | ------------- | ------- |
| `DJANGO_MCP_ANON_RATE` | `500/hour` | Anonymous MCP request rate limit per IP address. Applies to every anonymous client outside `DJANGO_MCP_TRUSTED_ANON_CIDRS`. Same format as the REST API rates; a malformed value stops the app at startup. |
| `DJANGO_MCP_TRUSTED_ANON_RATE` | `500/hour` | Anonymous MCP request rate limit of the one bucket that all requests from `DJANGO_MCP_TRUSTED_ANON_CIDRS` share. Connection setup (`initialize`, `tools/list` etc.) does not count, see [MCP Server](mcp.md#trusted-connector-ranges). Same format and validation as `DJANGO_MCP_ANON_RATE`. Replaces `DJANGO_MCP_ANTHROPIC_ANON_RATE`, which is no longer read. |
| `DJANGO_MCP_SETUP_RATE` | `5000/hour` | Rate limit for MCP connection setup (`initialize`, `ping`, `tools/list`, notifications etc.) per IP address and per signed-in user. A bucket of its own: these requests do not use up `DJANGO_MCP_ANON_RATE` or the user's API budget, so a client that pings every few seconds can still call tools, and a client stuck in a loop still meets a limit. Not used for the shared bucket of trusted connectors, where setup is not counted at all. |
| `DJANGO_MCP_DCR_RATE` | `10/hour` | Registrations of MCP clients for sign-in (`POST /oauth/register/`) per IP address. Counted in its own bucket, separate from the anonymous REST API limit. |
| `DJANGO_MCP_TRUSTED_ANON_CIDRS` | (empty) | Comma-separated IP ranges (CIDR, IPv4 or IPv6) of trusted connector services such as Claude or ChatGPT, which relay many anonymous end users from a few addresses. Anonymous requests from these ranges share one rate-limit bucket (`DJANGO_MCP_TRUSTED_ANON_RATE`) and stay allowed to search when `DJANGO_MCP_SEARCH_REQUIRE_AUTH` is on. No range is built in; see [MCP Server](mcp.md#trusted-connector-ranges) for where the services publish theirs. A malformed range stops the app at startup. |
| `DJANGO_MCP_SEARCH_REQUIRE_AUTH` | `False` | Set to `True` to restrict the tools that query Elasticsearch (`search_legal`, `search_cases`, `search_laws`, `get_similar_cases`, `get_citing_cases`, `get_cases_for_law`) to signed-in users. Anonymous callers get the sign-in challenge, except those from `DJANGO_MCP_TRUSTED_ANON_CIDRS`. See [MCP Server](mcp.md#sign-in-for-search-tools). |
| `DJANGO_MCP_REGISTRY_AUTH` | (empty) | Domain-verification record for the official MCP Registry (`v=MCPv1; k=ed25519; p=...`), served at `/.well-known/mcp-registry-auth`. Empty → 404. See [MCP Server](mcp.md#official-mcp-registry). |
| `DJANGO_MCP_OPENAI_APPS_CHALLENGE` | (empty) | Domain-verification token from the OpenAI plugin portal (ChatGPT directory), served as plain text at `/.well-known/openai-apps-challenge`. Empty → 404. See [MCP Server](mcp.md#chatgpt-plugin-directory). |
| `DJANGO_MCP_REGISTRY_NAME` | (empty) | MCP Registry name of this deployment, e.g. `io.openlegaldata/de`. Usually set by the country theme. Used by `manage.py mcp_server_json`. |
| `DJANGO_MCP_REGISTRY_TITLE` | (empty) | MCP Registry title (max. 100 characters). |
| `DJANGO_MCP_REGISTRY_DESCRIPTION` | (empty) | MCP Registry description (max. 100 characters). |
| `DJANGO_MCP_SERVER_NAME` | `oldp` | Name of the server in the MCP handshake (`serverInfo.name`). Empty: made from `DJANGO_SITE_TITLE`. |
| `DJANGO_MCP_PLATFORM_NAME` | `Open Legal Data Platform (OLDP)` | Name of the platform in `get_platform_info`. Empty: `DJANGO_SITE_TITLE`. |
| `DJANGO_MCP_FEEDBACK_DAILY_LIMIT` | `10` | Max. `submit_feedback` MCP tool calls per user and day. Feedback is emailed to `DJANGO_SITE_EMAIL`. |
| `DJANGO_MCP_DB_STATEMENT_TIMEOUT` | `3.0` | Time limit in seconds for each database query of the `filter_cases` MCP tool (MariaDB `max_statement_time`; `0` disables it). Keep 2x below the gunicorn worker timeout. |
| `DJANGO_MCP_PLATFORM_INFO_CACHE_TTL` | `300` | Seconds the `get_platform_info` MCP response and the case counts per court (`list_courts`) count as fresh. Building them counts all cases, laws and references, which takes seconds on a large database. After that time the old value is still served and a background thread builds the new one, so only the first call on an empty cache waits; the counts lag by up to that long plus one build. |

## Email

| Variable name | Default value | Comment |
| ------------- | ------------- | ------- |
| `DJANGO_DEFAULT_FROM_EMAIL` | `no-reply@openlegaldata.io` | Emails are sent from this address. |
| `DJANGO_EMAIL_HOST` | `localhost` | SMTP server. |
| `DJANGO_EMAIL_HOST_USER` | | SMTP user. |
| `DJANGO_EMAIL_HOST_PASSWORD` | | SMTP password. |
| `DJANGO_EMAIL_USE_TLS` | `False` | Enable TLS. |
| `DJANGO_EMAIL_PORT` | `25` | SMTP port. |
| `DJANGO_FEEDBACK_EMAIL` | `feedback@openlegaldata.io` | Messages from the feedback widget are sent to this address. |

## User statistics

Email-domain groups and limits for `manage.py user_stats`; see
[User Statistics](user-stats.md#settings) for all variables
(`DJANGO_USER_STATS_FREEMAIL_DOMAINS`, `DJANGO_USER_STATS_ACADEMIC_DOMAIN_LABELS`,
`DJANGO_USER_STATS_ACADEMIC_DOMAIN_PREFIXES`, `DJANGO_USER_STATS_TOP_N`,
`DJANGO_USER_STATS_FREE_TEXT_MAX_CHARS`).

## Names and theme

`DJANGO_SITE_TITLE` names the site on its pages and in its mails; the title
of the API documentation is "`<title>` API", and its contact address is
`DJANGO_SITE_EMAIL`.

| Variable name | Default value | Comment |
| ------------- | ------------- | ------- |
| `DJANGO_API_TERMS_URL` | `https://openlegaldata.io/` | "More information" and terms link of the API documentation. Empty: `DJANGO_SITE_URL`. |
| `DJANGO_THEME_DIR` | (empty) | Directory with `templates/`, `static/` and `scss/` that come before the shipped ones. Read in [replica mode](replica.md#theme). |
| `DJANGO_THEME_PRIMARY_COLOR`, `DJANGO_THEME_ACCENT_COLOR`, `DJANGO_THEME_HEADER_BG`, `DJANGO_THEME_HEADER_TEXT`, `DJANGO_THEME_PAGE_BG`, `DJANGO_THEME_TEXT_COLOR` | `#404040`, `#737373`, `#2b2b2b`, `#ffffff`, `#f4f4f4`, `#1f1f1f` | Base colours of the replica layout, as hex values. Shades, borders and gradients are derived from them. |
| `DJANGO_THEME_GRADIENT` | `true` | Gradients on the header and primary buttons of the replica layout. |
| `DJANGO_THEME_COLOR_SCHEME` | `light` | `light`, `dark` or `auto`. |
| `DJANGO_THEME_SCSS` | (empty) | SCSS file of the theme directory that is compiled into `/theme.css`. |
| `DJANGO_THEME_SASS_COMMAND` | `sass` | Sass compiler for `/theme.css`. |
| `DJANGO_THEME_LOGO`, `DJANGO_THEME_FAVICON`, `DJANGO_THEME_CUSTOM_CSS` | (empty) | Static paths of logo, favicon and one more stylesheet of the replica layout. |
| `DJANGO_THEME_SHOW_TITLE` | `false` | Show the site title next to the logo. |

The theme settings change the pages of a replica only; see
[Replica mode, Theme](replica.md#theme).

### Operator details for the static pages

| Variable | Default | Description |
|---|---|---|
| `DJANGO_OPERATOR_<KEY>` | unset | A detail of whoever runs the site, shown by a [static page](static-pages.md#operator-details) that writes `{{ operator.<key> }}`, e.g. `DJANGO_OPERATOR_NAME` for `{{ operator.name }}`. Any number of them; the key is free. |

## Logging

| Variable name | Default value | Comment |
| ------------- | ------------- | ------- |
| `DJANGO_LOG_FILE` | `oldp.log` | Name of log file (in the logs directory). |
| `DJANGO_LOG_MAX_BYTES` | `15728640` | Max size of `oldp.log` before rotation, in bytes (default 15 MB). Raise in production if rotation churns through history faster than you can analyze it. |
| `DJANGO_LOG_BACKUP_COUNT` | `10` | Number of rotated backups (`oldp.log.1` … `oldp.log.N`) to retain. Total disk usage is roughly `DJANGO_LOG_MAX_BYTES × (DJANGO_LOG_BACKUP_COUNT + 1)`. |
| `DJANGO_LOG_QUERY_TEXT` | `True` | Whether the logs may contain what users ask for. See below. |
| `DJANGO_LOG_REQUESTS` | `True` (`False` in replica mode) | Whether the application log has a line per request that names the caller. See below. |

### What the logs say about requests

By default the application log (`oldp.log` and the console) records the
arguments of every MCP tool call (`mcp_tool_start tool=… auth=… args=…`,
logger `oldp.mcp.tools`) and, when a search fails, the query that failed and
the error of the search backend. Tracebacks carry the messages of their
exceptions, and Django's error mails to `DJANGO_ADMINS` list the parameters,
cookies and headers of the failed request.

`DJANGO_LOG_QUERY_TEXT=False` is for a deployment whose users expect their
queries to stay unrecorded. With it:

| Where | What is left |
| ----- | ------------ |
| MCP tool calls | `mcp_tool_start` / `mcp_tool_end` with the tool, the caller (`anon`, `user:<id>`, `oauth:<client>`), the duration and the size of the result (`total=… results=…`, or `error=yes`). `args=<not logged>`. |
| Failed searches and tools | The class of the error (`error=RequestError`), not its message: search backends quote the query in their errors. |
| Rejected MCP messages (`mcp_request_rejected`) | Status, method, headers and the error code. The error text can quote the body and is dropped. |
| Tracebacks, from the application and from libraries | Files, lines, source code and the classes of the exceptions, without their messages. Done by the formatter of the log handlers, `oldp.utils.log_privacy.LogFormatter`; a handler added to `LOGGING` needs this formatter to get the same. |

Error mails are a separate setting:
`DEFAULT_EXCEPTION_REPORTER = "oldp.utils.log_privacy.RequestFreeExceptionReporter"`
takes the request (parameters, form data, cookies, headers) out of them, and
with `LOG_QUERY_TEXT` off also the messages of the exceptions. Replica mode
sets both.

The price is paid when debugging: an error is located by its stack, and what
input caused it has to be found out by reproducing it.

`DJANGO_LOG_REQUESTS=False` goes one step further, for a deployment that
keeps no record of who called what:

| Where | What is left |
| ----- | ------------ |
| MCP tool calls that work | Nothing: no `mcp_tool_start`, no `mcp_tool_end`. |
| MCP tool calls that fail | `mcp_tool_error` with the tool, the duration, the class of the error and the kind of caller (`auth=user`, `oauth` or `anon`), without the id. |
| Rate-limit hits (`mcp_throttle_hit`) | Scope and rate; the bucket or key is `<not logged>`. |

It is independent of `LOG_QUERY_TEXT`, and it covers the application only.
The access log of the web server in front is configured there. Requests
are still counted where [usage metering](usage.md) is on: per user and
day, not per request.

New log statements that carry user input use `loggable()` and
`describe_exception()` from `oldp/utils/log_privacy.py`. A test
(`oldp/api/tests/test_query_logging.py`) sends searches and tool calls with a
marker string, also against a failing backend, and fails if the marker turns
up in anything that is logged.

The setting covers what the application writes. Request URLs with their
query strings are also written by the web server and the WSGI server in
front of it (access logs), and SQL statements by the database (slow query
log, general log); those are configured there.

## Testing

| Variable name | Default value | Comment |
| ------------- | ------------- | ------- |
| `DJANGO_TEST_WITH_ES` | `False` | Run tests that require Elasticsearch. |
| `DJANGO_TEST_WITH_WEB` | `False` | Run tests that require web access. |

See [Testing](testing.md) for how these interact with the test configuration.
