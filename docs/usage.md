# Teams, plans and request counting

A server can count the requests of its signed-in users and give groups of
users a shared budget:

- A **team** is a group of users. A user is in one team at most.
- A team is on a **plan**. The plan sets the requests per hour and per month
  of all members together, how many members the team may have and how many
  API tokens each member may create.
- Requests are **counted** per user, team, day and surface (REST API, search
  API, MCP, and the content pages of a [replica](replica.md#content-pages)).
  The counts are the basis of the monthly quota and of a usage report.

A user without a team is not affected: the server's
[rate limits](configuration.md#rest-api-rate-limits) apply as before.

There are no admin pages for teams and plans. They are managed with the
commands below.

## What a member of a team gets

| | Without a team | In a team |
| --- | --- | --- |
| Requests per hour | The server's rate (`DJANGO_API_USER_RATE`, or the higher rate after completing the profile), per user | The plan's `rate_limit_per_hour`, for all members together. A plan without one leaves each member the server's rate. |
| Requests per month | No limit | The plan's `monthly_quota`, for all members together. A plan without one has no limit. |
| API tokens | `API_TOKENS_PER_USER_DEFAULT` | The plan's `max_tokens_per_user`, if set |

A limit set on a single API token (`APIToken.rate_limit`) or user
(`UserProfile.max_api_tokens`) still comes first.

The budget belongs to the user and the team, never to a credential. REST
requests with any of a user's API tokens and MCP requests with an OAuth
access token draw on the same budget; an MCP client that gets a new access
token every hour keeps its count.

## What a client sees

`GET /api/whoami/` and the MCP tool `whoami` show the plan:

```json
{
  "rate_limit": {"tier": "plan", "bucket": "team", "limit": 5000, "window_seconds": 3600, "used": 12, "remaining": 4988, "retry_after_seconds": null},
  "plan": {
    "team": "Example Firm",
    "plan": "standard",
    "active": true,
    "monthly_quota": {"limit": 200000, "used": 1520, "remaining": 198480, "resets_on": "2027-01-01"}
  }
}
```

`plan` is `null` for a user without a team. `used` and `remaining` are `null`
where requests are not counted, or while the count cannot be read.

A request over the hourly rate is answered with `429` and the code
`throttled`, as for every user. A request over the monthly quota is answered
with `429` and the code `quota_exceeded`:

```json
{
  "message": "The monthly quota of 200000 requests of Example Firm is used up. It is available again on 2027-01-01.",
  "code": "quota_exceeded",
  "quota": {"team": "Example Firm", "plan": "standard", "limit": 200000, "used": 200000, "resets_on": "2027-01-01"},
  "retry_after": 518400
}
```

`Retry-After` holds the seconds until the next month begins.

Requests of a team that is suspended are answered with `403`.

The token page and the dashboard show the team, the plan and the requests of
the month to every member.

## What is counted

A request of a signed-in user is counted once it has passed the rate limit.
Not counted:

- requests without credentials,
- requests refused by the rate limit, by the quota or because the team is
  suspended,
- `GET /api/whoami/` and `GET /api/version/`,
- MCP connection setup: `initialize`, `ping`, `tools/list`, the other list
  methods and notifications. A client that reconnects often would otherwise
  use up a quota without reading anything. A batch that also carries a tool
  call is counted.

Every other request counts as one, whatever it returns. The surface is `mcp`
for the MCP endpoint, `search` for `/api/cases/search/` and
`/api/laws/search/`, and `api` for the rest of the REST API.

On a [replica](replica.md#content-pages), a view of a content page (a case,
a law, a court, a list of them, a search) counts as one request on the
surface `web`. It draws on the same hourly rate and the same monthly quota
as the member's API requests. The start page, the account pages and the
legal pages are not counted. The website's pages are never counted.

Months are calendar months in the server's time zone (`TIME_ZONE`).

## Commands

```bash
# Plans
python manage.py usage_plan add standard --rate-limit-per-hour 5000 \
    --monthly-quota 200000 --max-users 10 --max-tokens-per-user 5
python manage.py usage_plan set standard --monthly-quota 300000
python manage.py usage_plan set standard --monthly-quota none    # remove a limit
python manage.py usage_plan list

# Teams
python manage.py team add "Example Firm" --plan standard
python manage.py team assign "Example Firm" jane@example.com joe@example.com
python manage.py team unassign jane@example.com
python manage.py team set "Example Firm" --plan large
python manage.py team suspend "Example Firm"
python manage.py team resume "Example Firm"
python manage.py team show "Example Firm"
python manage.py team list

# Counting
python manage.py flush_usage
python manage.py export_usage --month 2026-11
python manage.py export_usage --month 2026-11 --team "Example Firm" --by-day \
    --output /srv/reports/example-firm-2026-11.csv
```

- A limit that is not given is not set. Changing a plan applies to its teams
  with the next request.
- `team assign` refuses when the team is full (`max_users`). It looks up
  every address first, so a mistyped address assigns nobody.
- `team set` refuses a plan that allows fewer members than the team has.
- `team suspend` refuses the team's requests at the API, the MCP endpoint
  and a replica's content pages with `403`. Members can still sign in on the
  web, where the token page tells them. Nothing is deleted; `team resume`
  lets the team in again.
- Teams and plans cannot be deleted, because counted requests point to them.
  Suspend a team instead.
- On a [replica](replica.md), `replica_user add jane@example.com --team
  "Example Firm"` creates the user in the team; `replica_user list` shows
  each user's team.

### The usage report

`export_usage` writes CSV with one line per team, user and surface:

```
team,plan,monthly_quota,user,surface,requests
Example Firm,standard,200000,jane@example.com,api,1312
Example Firm,standard,200000,jane@example.com,mcp,208
,,,solo@example.com,api,17
```

With `--by-day` there is a `date` column and one line per day. Users without
a team have an empty team column. The requests of a user who was removed stay
with the team, under `(removed user)`. A request is reported under the team
the user was in when it was made. The command flushes the counters first
(`--no-flush` skips that).

## How the counting works

Counting must not write to the database on every request. The throttle
(`oldp.api.throttling.TokenUserRateThrottle`, which the MCP endpoint's
`MCPUserThrottle` extends) therefore counts in a **counter store**, and
`flush_usage` moves the counts to the table `usage_usagedaily`.

| Setting | Default | Comment |
| --- | --- | --- |
| `DJANGO_USAGE_METERING_ENABLED` | `False` | Count requests and enforce monthly quotas. Off: nothing is counted and no monthly quota is enforced; the hourly rate of a plan applies all the same. |
| `DJANGO_USAGE_REDIS_URL` | (empty) | Redis that holds the counters, e.g. `redis://usage-redis:6379/0`. Empty: the counters live in the memory of the process, which is only right for tests and a development server with one process. |

The counter store needs a Redis that **never evicts keys**
(`maxmemory-policy noeviction`) and that keeps its data over a restart
(`appendonly yes`). The eviction policy is a setting of a whole Redis server,
not of one of its numbered databases, so this cannot be the Redis of the
[cache](configuration.md#caching-redis--file-cache), which is expected to
evict. Run a second, small Redis for it. The Python package `redis` must be
installed (extra `redis`); a system check fails otherwise.

Keys in the counter store:

| Key | Content |
| --- | --- |
| `usage:pending` | Hash of the requests not yet in the database, one field per day, team, user and surface. |
| `usage:month:<team id>:<YYYY-MM>` | Requests of a team in a month, flushed or not. The quota is checked against it. Expires after 62 days. |
| `usage:batch:<id>` | A set of counters that a flush is writing. |

Run `flush_usage` every few minutes from cron. It is safe to run at any time,
while requests are served and more than once:

1. It renames `usage:pending` to `usage:batch:<id>` in one step. Requests
   counted from then on start a new `usage:pending`.
2. It writes the batch and its id to the database in one transaction.
3. It deletes the batch.

If a run stops between 2 and 3, the next run finds the batch, sees its id in
the database and only deletes it. If a run stops before 2, the next run
writes the batch. A batch is therefore added exactly once.

The hourly rate of a plan does not use the counter store. It is one counter
per team and hour in the cache (`throttle_team_<id>_<hour>`), where a lost
key only means that an hour's count starts again.

### When something fails

| What | Effect |
| --- | --- |
| The counter store cannot be reached | Requests are served and not counted. Every such request logs `usage_store_error` at `ERROR`. No request is refused because the counting is down, so a quota is not enforced during that time. |
| The counter store loses its data | The requests since the last flush are missing from the counts. The month counters are rebuilt from the database with the next request. |
| `flush_usage` does not run | Nothing is lost while the counter store keeps its data. Quotas are enforced as before; the usage table and the report lag behind. |
| The database is restored from a backup | The usage table has the state of the backup. Month counters that still exist in the counter store keep enforcing the quota with the newer numbers. |

## Data

| Table | Content |
| --- | --- |
| `usage_usageplan` | Plans and their limits |
| `usage_team` | Teams, their plan, whether they are active |
| `accounts_userprofile.team_id` | The team of a user |
| `usage_usagedaily` | Requests per team, user, day and surface |
| `usage_usageflushbatch` | Ids of the batches written in the last seven days |

The tables belong to the server they are on. They are not part of the
[export of public data](snapshots.md), and on a replica they are part of
what a backup of its accounts must contain.

The counts hold how many requests a user made on a day on a surface. They do
not hold what was asked.
