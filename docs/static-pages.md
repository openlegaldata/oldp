# Static pages

`oldp.apps.pages` serves markdown files as static pages at `/pages/<slug>/`
(imprint, privacy policy, terms, ...).

- **Location:** files live in `MARKDOWN_PAGES_DIR`, where each `<slug>.md` becomes a page.
  - The default is `oldp/apps/pages/content/`.
  - Themes can point the setting elsewhere.
  - Deployments can override it with the `DJANGO_MARKDOWN_PAGES_DIR` env var, so the texts can live in a separate repository and be mounted into the container.
- **No file:** if no file exists for a slug, the view falls back to a database flatpage at `/<slug>/`, then to 404.
- **Markdown:** rendered with python-markdown and the extensions `meta`, `extra` (tables, fenced code, `attr_list`, `md_in_html`, ...), `sane_lists`, `smarty`, `toc` and `codehilite` (see
  [Code blocks](#code-blocks)).
- **Title:** an optional `title:` meta header sets the page title. Otherwise the first `# H1` is used, then the slug.
- **Caching:** parsed pages are cached per process and re-parsed when the file's mtime changes, so an edited file shows up without a restart.

## Code blocks

Fenced code blocks with a language are syntax-highlighted on the server by
[Pygments](https://pygments.org/) (python-markdown `codehilite`). The page
ships no JavaScript and makes no third-party requests:

````markdown
```bash
curl "{{ urls.api }}cases/?limit=10"
```
````

- **Languages:** any [Pygments lexer name](https://pygments.org/docs/lexers/), e.g. `bash`, `json`, `python` or `http`.
- **No language:** a block without one stays plain. There is no guessing.
- **Styling:** token colours are Pygments' light `default` style (`scss/oldp/_pygments.scss`). The box (margin, background, sideways scrolling of long lines) is in `scss/oldp/_pages.scss`.
- **Placeholders:** they work inside code blocks too (see below).

## Settings values in pages

Some pages mention values that are configured in Django settings, such as rate limits or the MCP endpoint URL. Hard-coding them means the page goes stale whenever a setting changes. Write a placeholder instead; it is filled at request time:

```markdown
Without an account you can make {{ limits.anon.count }} requests per
{{ limits.anon.period }}; with an account {{ limits.user.count }} per
{{ limits.user.period }}.

MCP server: `{{ urls.mcp }}`
```

renders (English, default rate limits, `SITE_URL=https://de.openlegaldata.io`) as:

> Without an account you can make 100 requests per day; with an account
> 500 per hour. MCP server: `https://de.openlegaldata.io/mcp`

### Available placeholders

| Placeholder | Value | Source |
|---|---|---|
| `limits.anon.count` / `.period` / `.raw` | e.g. `100` / `day` / `100/day` | `API_ANON_RATE` (env `DJANGO_API_ANON_RATE`) |
| `limits.user.*` | e.g. `500` / `hour` | `API_USER_RATE` (env `DJANGO_API_USER_RATE`; signed-in users, REST + MCP share it) |
| `limits.enriched.*` | e.g. `1,000` / `hour` | `API_ENRICHED_RATE` (env `DJANGO_API_ENRICHED_RATE`; profile completed) |
| `limits.mcp_anon.*` | e.g. `500` / `hour` | `MCP_TRUSTED_ANON_RATE` (env `DJANGO_MCP_TRUSTED_ANON_RATE`; the budget shared by anonymous users of a trusted connector such as Claude) |
| `limits.mcp_anon_ip.*` | e.g. `500` / `hour` | `MCP_ANON_RATE` (env `DJANGO_MCP_ANON_RATE`; per IP address, other anonymous MCP clients) |

The `limits.*` values are read from the settings on every request, so changing one of these environment variables (see [Configuration](configuration.md#rest-api-rate-limits)) and restarting the app updates every page that uses a placeholder. A page that spells a number out does not follow.
| `urls.site` | `https://…` | `SITE_URL` |
| `urls.api`, `urls.api_docs`, `urls.api_swagger`, `urls.api_schema` | API root, ReDoc, Swagger UI, OpenAPI JSON | `SITE_URL` + URL route |
| `urls.whoami`, `urls.mcp` | `/api/whoami/`, `/mcp` | `SITE_URL` + URL route |
| `urls.tokens`, `urls.signup`, `urls.profile` | API token page, sign-up, profile | `SITE_URL` + URL route |
| `version` | installed oldp version | `oldp.__version__` |
| `operator.<key>` | Details of whoever runs the site, e.g. `operator.name` | env `DJANGO_OPERATOR_<KEY>`, see [Operator details](#operator-details) |

How the values are formatted:
- **Language:** values are formatted in the page's language, set with an optional `language:` header (e.g. `language: de` next to `title:`). Without the header they follow the visitor's active language. A German page should set it, or an English-speaking visitor sees `1,000 pro hour`.
- `.count` is localized with a thousands separator: `1,000` in English, `1.000` in German.
- `.period` is the translated singular unit: `hour` in English, `Stunde` in German.

### Operator details

An imprint names whoever runs the site. So that the text of the page can be
shared between deployments while the details differ, a page writes them as
placeholders, and each deployment sets them in its environment: every
variable `DJANGO_OPERATOR_<KEY>` is the placeholder `{{ operator.<key> }}`
(lower case).

```bash
DJANGO_OPERATOR_NAME=Example e.V.
DJANGO_OPERATOR_STREET=Main Street 1
DJANGO_OPERATOR_CITY=12345 Sample Town
DJANGO_OPERATOR_EMAIL=office@example.org
```

```markdown
title: Imprint

# Imprint

{{ operator.name }}  
{{ operator.street }}  
{{ operator.city }}

E-mail: [{{ operator.email }}](mailto:{{ operator.email }})
```

- The part after `DJANGO_OPERATOR_` is free (letters, digits, underscores):
  set the details your pages use, for example `REPRESENTATIVE`,
  `REGISTER_COURT`, `REGISTER_NUMBER`, `VAT_ID`, `PHONE`,
  `RESPONSIBLE_FOR_CONTENT`.
- A value is one line of text and is HTML-escaped. Lines and links are
  written in the page, as above.
- A variable that is unset or empty leaves its placeholder on the page as
  written, like every unknown key: a missing detail is visible. Check the
  rendered legal pages for `{{` before going live.
- The values are read when the application starts; restart it after a
  change.

### Rules

- **Lookups only:** placeholders are plain lookups in the table above. This is not the Django template engine: no tags, filters or expressions.
- **Escaping:** values are HTML-escaped. A placeholder also works inside code spans, highlighted code blocks and the `title:` header.
  - Before parsing, each placeholder is swapped for an alphanumeric sentinel (`OLDPVAR…Z`), so Pygments cannot split it into tokens. After parsing the sentinel is replaced with the value.
- **Unknown keys:** an unknown key is **left on the page as written** and logged as a warning (`oldp.apps.pages.variables`), so a typo is visible rather than blank. A deployment smoke check can grep the rendered page for `{{`.
- **Not the first line:** do not start a file with a line like `Key: {{ … }}`. The `meta` extension would read it as a header field. Start with a title header or a heading.
- **Other pages:** pages without placeholders are served exactly as before.
- **New placeholders:** add them to `page_variables()` in `oldp/apps/pages/variables.py` and to this table.
