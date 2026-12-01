---
title: Configuration
description: Every PURSER_* environment variable, and which settings are runtime-editable in the Purser UI.
---

Purser is configured through `PURSER_*` environment variables (a `.env` file
next to the process also works). A subset can be **overridden at runtime** in
the Purser UI (under **Settings**: **General**, **Security**, **Connections**,
**Market data**, **Categories**, **Agents & API** and **Advanced**) or via the admin-scoped
`/config` REST API; overrides persist in the database and win over the environment.
**Settings -> Categories** has three tabs: **Categories** (with the review
setting), **Rules**, and, for an admin, **AI categorization**, whose **Test
connection** (`POST /config/ai/test`) checks a provider setup before you save it.

## Required

| Variable | Purpose |
| --- | --- |
| `PURSER_ENCRYPTION_KEY` | Fernet key for data encrypted at rest (raw bank envelopes, SimpleFIN access URLs, webhook secrets, narrative text). **Every role command fails fast without it.** Accepts comma-separated keys during [rotation](../../reference/cli/#purser-admin-rotate-key) — the first key encrypts. Generate with `purser keygen`. Record it: encrypted data is unrecoverable without it. Or keep it in a file and set `PURSER_ENCRYPTION_KEY_FILE` instead; see [Secrets in files](#secrets-in-files). |

## Secrets in files

Four secrets can come from a file instead of an environment variable. Set the
`_FILE` variable to the file's path and leave the plain variable unset:

| Variable | Holds the value of |
| --- | --- |
| `PURSER_ENCRYPTION_KEY_FILE` | `PURSER_ENCRYPTION_KEY`: one key, or `new,old` during a [rotation](../../how-to/backup-restore/#rotate-the-encryption-key). |
| `PURSER_DATABASE_URL_FILE` | `PURSER_DATABASE_URL`, which carries the database password. |
| `PURSER_OIDC_CLIENT_SECRET_FILE` | `PURSER_OIDC_CLIENT_SECRET`. |
| `PURSER_AI_API_KEY_FILE` | `PURSER_AI_API_KEY`. |

- The file holds exactly what the variable would. Spaces and line breaks
  around the value, including the final newline, are ignored.
- An empty variable counts as unset, for the plain form and the file form alike.
- Setting both forms of one secret stops Purser at startup: it never picks one.
- A file that is missing, not a regular file, unreadable or empty stops every
  role command at startup with one `error:` line naming the variable and the
  path (and, when permission is denied, the user id Purser runs as), before it
  binds a port or touches the database. The message never contains the file's
  content. It quotes the path only when the value is an absolute path in an
  existing directory; any other value is not shown, in case it is the secret
  itself, pasted into the `_FILE` variable by mistake. A Docker or Kubernetes
  secret that is not mounted gives that message too: the directory it should
  be in, such as `/run/secrets`, does not exist.
- The file is read once, at startup, like the environment: after you change it,
  restart Purser.
- Purser reads the file as the user it runs as: UID 999 in the published
  image. Make the file owned by that user with mode `0400`, or readable by a
  group the process has. Purser does not refuse a file other users can read,
  because Kubernetes and Docker Swarm mount secrets readable by all by default;
  keeping it tight is up to you.

What it changes: with a secret in a file, the container's configuration holds
only the path, so `docker inspect`, `docker compose config` and any tool with
read-only access to the Docker API no longer show the secret. What it does not
change: someone who administers the host can still read the file, or the
running process's memory, so restrict who can do that. With Docker Compose, see
[Keep the encryption key in a file](../../how-to/docker-compose/#keep-the-encryption-key-in-a-file).

## Environment-only

Infrastructure identity and a few server behaviours — never runtime-editable.

| Variable | Default | Purpose |
| --- | --- | --- |
| `PURSER_DATABASE_URL` | `postgresql+psycopg://purser:purser@localhost:5432/purser` | PostgreSQL DSN (psycopg v3 driver). Or `PURSER_DATABASE_URL_FILE`; see [Secrets in files](#secrets-in-files). |
| `PURSER_PUBLIC_URL` | `http://localhost:8000` | External base URL of the instance. Drives cookie security (`https://` = secure cookies), the OIDC redirect URI, and the MCP endpoint's Host/Origin allowlist (with `PURSER_ALLOWED_HOSTS`: requests for any other host get HTTP 421, and the answer names the address to use and how to allow another name). The [Helm chart](../../how-to/kubernetes-helm/) derives it from the ingress host. Serve Purser at the root of its host (`https://purser.example.com`): a path prefix (`https://example.com/purser`) is not supported, because the web UI, its icons, the API and `/mcp/` all use root-absolute paths. |
| `PURSER_ALLOWED_HOSTS` | unset | The machine's other names, comma-separated: exact host names or IP addresses, for example `192.168.1.20,homeserver,homeserver.local`. The MCP endpoint and the web UI's cross-site check accept them as well as the host in `PURSER_PUBLIC_URL` and `localhost`; links, connection steps and the single sign-on address keep using `PURSER_PUBLIC_URL`. The MCP endpoint accepts a name on any port; add `:port` to a name (`homeserver:8010`) only when browsers reach it on another port than `PURSER_PUBLIC_URL`'s. Wildcards are refused, because the endpoint's check exists to stop DNS rebinding, and a malformed entry stops Purser at startup with an `error:` line naming it. See [Another machine on your home network](../../how-to/docker-compose/#another-machine-on-your-home-network). |
| `PURSER_BIND_ADDRESS` | unset (`127.0.0.1` in the Compose file) | The address the deployment publishes Purser's port on. In the Compose file it is the Docker host interface the port listens on (`127.0.0.1`: this machine only; `0.0.0.0`: the home network), and Compose passes the same value to Purser, because the app cannot see the host's port mapping from inside its container. Purser only reports it: **Settings**, **General** (How Purser is reached), `GET /config/network` and `reach` in MCP `describe`. Unset, the report says the mode is not reported instead of guessing; an `https://` `PURSER_PUBLIC_URL` is reported as a reverse proxy. See [Docker host binding](#docker-host-binding). |
| `PURSER_HOST` | `0.0.0.0` | Bind address inside the container (or on the machine, without Docker). |
| `PURSER_PORT` | `8000` | Bind port. |
| `FORWARDED_ALLOW_IPS` | unset | The reverse proxies whose `X-Forwarded-For` and `X-Forwarded-Proto` Purser applies: addresses or networks, comma-separated (`172.30.80.1`, `10.0.0.0/8`). Unset or empty, Purser applies no proxy's forwarded headers, from any address, `127.0.0.1` included, and each request's client address is the connection's. List the proxy and nothing else: an address on the list can claim to be any client, so never use `*`, `0.0.0.0/0` or `::/0`, which trust every address (Purser accepts them but logs a warning at start, and **Settings**, **General** shows one). It keeps uvicorn's own name and syntax, so a value set for earlier versions still works; unlike uvicorn's default, unset no longer trusts `127.0.0.1` and `::1`. See [Sign-in throttling](#sign-in-throttling) and [Put Purser behind a reverse proxy](../../how-to/reverse-proxy/#forwarded-headers-and-forwarded_allow_ips). |
| `PURSER_LOG_LEVEL` | `INFO` | Log level. |
| `PURSER_MAX_REQUEST_BYTES` | `33554432` (32 MiB) | Largest request body accepted. A bigger one is refused with 413 before it is read, signed in or not. `0` turns the limit off; a reverse proxy's own limit applies as well. |
| `PURSER_QUICKEN_MAX_FILE_BYTES` | `1073741824` (1 GiB) | Largest Quicken for Mac data file the upload routes accept: `POST /import/quicken`, `POST /import/quicken/investments` and the preview of each. Those four routes take the file as a `multipart/form-data` upload, read it only after the caller is authenticated and spool it to disk, so they have their own limit; every other request, and any other content type on those routes, keeps `PURSER_MAX_REQUEST_BYTES`. The upload needs about twice its size in temporary disk space while it is read. `0` turns the limit off; a reverse proxy's own limit applies as well. See [Move from Quicken for Mac](../../how-to/move-from-quicken-mac/). |
| `PURSER_QUICKEN_READER_MAX_MEMORY_BYTES` | `4294967296` (4 GiB) | The most memory (address space) the separate process that reads a Quicken for Mac data file may use. Every import, preview and `purser import-quicken` run reads the file in a fresh process with its own limits on memory, CPU, file size, processes and time (a resource limit, not a sandbox), so a file that needs more than this is refused with code `too_large` and a message naming this setting. At worst (measured on dense synthetic files that are all rows) a file needs about 30 times its size in that process, so by that bound the default reads one of about 130 MiB; a file Quicken wrote usually needs far less (one real file of 58.8 MiB was read in 1.3 seconds with this process at 75 MiB at its peak). The server then holds its own copy of the result, about as large, which this setting does not cover, so the host needs about twice the reader's use in memory. Keep the setting well below the memory the container may use: with the Helm chart, whose API pod may use 1 GiB, the chart sets 448 MiB, enough to read (preview) a dense file of about 14 MiB. These sizes are for reading: importing the file (the commit) needs more memory in the server than reading it, which no setting here covers; on the chart, the import of a dense 14 MiB file exceeds the 1 GiB pod, so raise `api.resources.limits.memory` well above 1 GiB to import a file that large. At least 268435456 (256 MiB). See [Move from Quicken for Mac](../../how-to/move-from-quicken-mac/). |
| `PURSER_QUICKEN_READER_MAX_SECONDS` | `900` | The longest that process may take as a whole (its start, the reading and its answer): it is stopped after a minute plus two seconds per MiB of the file, and never later than this, and its CPU time is limited the same way. A file that takes longer is refused with code `too_large` and a message naming this setting. This is not the reader's own bound on reading the file's tables, a fixed minute plus a second per MiB that no setting changes and that refuses the file as one that "is not a Quicken for Mac data file Purser can read" (code `not_quicken`). It reads about 17,000 to 20,000 register rows a second. One file is read at a time per Purser process; another waits up to 30 seconds and is then refused in words (code `in_use`), so one large or crafted file can keep other imports waiting for up to this long. When the server cannot start the process at all, the answer is a 503 with code `unavailable`. At least 10. |
| `PURSER_IMPORT_MAX_ROWS` | `500000` | Most rows one file import takes, a split row counting one for each of its lines, at preview and at commit. A QIF or CSV file counts the rows of every account it holds, so one over the limit has to be exported in parts; a Quicken for Mac data file counts only the accounts the request imports, so accounts can be left out with `null` in `account_map` and imported later. A bigger file is refused with 422 as soon as the reader passes the limit, saying to import it in parts. Under the defaults, the costliest request measured on a busy 16-core host was a preview that took between about one and a half and two minutes and about 1.6 GiB above an idle server (250,000 rows in each of two accounts that override entries send to each other with `within_days` at its widest, the two sides dated days apart or no line finding its opposite amount; about 48 s with the sides on the same day, and about 1.6 GiB whenever each pair has its own amount); typical rows cost about 1.5 KiB each. `0` turns the limit off, and then a request's memory grows with its rows up to `PURSER_MAX_REQUEST_BYTES`; a negative value stops startup. A file also names at most 2,000 accounts and 20,000 categories (fixed). See [Import QIF and CSV](../../how-to/import-qif-csv/#size-limits). |
| `PURSER_IMPORT_MAX_OVERRIDE_CHECKS` | `10000000` | Most (line, entry) checks one import's `category_overrides` may cost, counted before any matching: per line, the entries whose payee text the line's payee contains. A request over it is refused with 422 naming the lines, the entries and the limit. At the default, the costliest requests measured took about 8 to 12 s of one processor on a busy 16-core host (5,000 lines whose payee contains the text of each of 2,000 entries); 300,000 lines with dozens of merchant entries count about 200,000 to 600,000, and 170 entries for one payee that differ by amount, over 6,000 of its lines, about 1,000,000 (about a second). Raise it for a large file with many broad entries. `0` turns the limit off, which brings back a matching cost of the rows times the entries; a negative value stops startup. See [Import QIF and CSV](../../how-to/import-qif-csv/#size-limits). |
| `PURSER_DISABLE_SCHEDULER` | `false` | Set on the API process when a dedicated `purser worker` runs the jobs. The Helm chart sets it on the API pods when `worker.enabled=true`. |
| `PURSER_PLAID_ENABLED` | `false` | Turns on the unreleased Plaid bank-feed provider for testing; not supported in this version. |
| `PURSER_DELIVERY_RETENTION_DAYS` | `30` | How long the delivery log is kept: finished webhook deliveries (the admin webhooks' and agents' event subscriptions', delivered or failed) and ended event subscriptions older than this are pruned nightly (08:30 UTC). At least 7 and at most 3650; a value outside that stops startup. A delivery still waiting is never pruned, and neither is anything a replay needs: events themselves are kept, so an agent that comes back with its cursor still gets them. See [retention](../events-webhooks/#retention). |
| `PURSER_WIDGETS_DIR` | `/app/widgets` | Directory of built MCP Apps widget bundles. |
| `PURSER_STATIC_DIR` | `/app/static` | Directory of the built web UI (SPA) bundle. Dev falls back to `frontend/dist` when this has no `index.html`. |
| `PURSER_DOCS_URL` | unset | Base URL of the deployed docs site. `search_docs` returns absolute links when set, site-relative paths when not. |
| `PURSER_BUILD_COMMIT` | set by the image build | The commit the image was built from, reported by `GET /healthz` (`commit`) and `purser --version`. The image's build argument of the same name sets it (the published images and a CI build pass the commit; a plain `docker build` leaves `unknown`), and so does the image label `org.opencontainers.image.revision`. It describes the build: do not set it yourself. A value that is not a hex commit id reads as `unknown`. |
| `PURSER_BUILD_TIME` | set by the image build | When the image was built (ISO 8601, UTC), reported by `GET /healthz` (`built_at`) and `purser --version`, set like `PURSER_BUILD_COMMIT`. |
| `PURSER_SOURCE_URL` | `https://github.com/mlamoure/purser` | Where this instance's source code is published. `GET /source` redirects here, and the web UI footer and `/llms.txt` point to it. If you run a modified Purser, set it to your own published source (see [Licence and notices](#licence-and-notices)). |

## Sign-in throttling

Environment-only. Password sign-in (`POST /auth/login`) counts failures per
email and per client address. At a limit, further attempts get
`429 Too Many Requests` with a `Retry-After` header (seconds) and the password
is not checked — see [Security model](../../explanation/security/#sign-in-throttling).
Counts live in memory, per process. `0` turns a limit off.

| Variable | Default | Purpose |
| --- | --- | --- |
| `PURSER_LOGIN_MAX_FAILURES` | `5` | Consecutive failed sign-ins for one email (case-insensitive) before its attempts are refused. A successful sign-in resets it. |
| `PURSER_LOGIN_IP_MAX_FAILURES` | `20` | Failed sign-ins from one client address, across all emails, before its attempts are refused. A success does not reset it. IPv6 addresses count per /64. |
| `PURSER_LOGIN_BACKOFF_SECONDS` | `30` | First lockout. It doubles with each further failure. |
| `PURSER_LOGIN_BACKOFF_MAX_SECONDS` | `900` | Longest lockout. |
| `PURSER_LOGIN_FAILURE_RESET_SECONDS` | `3600` | A count is forgotten after this long with no failure and no lockout in force. |

Changing your own password (`POST /auth/password`) checks the current password
against these same counts and limits. Redeeming a password reset code
(`POST /auth/password/reset`) is counted separately, per client address only,
with the backoff above but a fixed limit of 20 that `0` does not turn off; a
restart clears it. See [Forgot your password](../../how-to/forgot-password/).

The client address is the connection's peer. Behind a reverse proxy
(Caddy, nginx, Traefik, an ingress) every request comes from the proxy unless
Purser is told to believe the proxy's `X-Forwarded-For`: set
`FORWARDED_ALLOW_IPS` to the proxy's address or network, and list nothing else
— any address on that list can claim to be any client. Unset, Purser believes
no proxy, not even one on the same machine (earlier versions trusted
`127.0.0.1` and `::1` by default). Without it, the per-address limit counts
the whole instance's failed sign-ins together, so a password spray pauses
password sign-in for everyone until the lockout ends. SSO sign-in and agent
tokens are unaffected. The same address keys the limit on wrong setup codes.
See
[Put Purser behind a reverse proxy](../../how-to/reverse-proxy/#forwarded-headers-and-forwarded_allow_ips).

## Runtime-editable

Environment value is the bootstrap default; the Purser UI or `PUT /config` can
override each of these live. Secrets (`ai_api_key`, `oidc_client_secret`, `price_api_key`,
`price_fallback_api_key`) are
write-only and encrypted at rest.

| Variable | Default | Purpose |
| --- | --- | --- |
| `PURSER_SESSION_TTL_DAYS` | `7` | Absolute browser-session lifetime. |
| `PURSER_SESSION_IDLE_HOURS` | `8` | Sliding idle timeout for browser sessions. |
| `PURSER_AUDIT_RETENTION_DAYS` | `90` | Audit call/change rows older than this are pruned nightly (floor 7). Runtime-editable through `PUT /config` (`audit_retention_days`) only: the audit log shows the retention, and no control in the Purser UI changes it. |
| `PURSER_TRANSFER_AUTO_LINK` | `true` | Deterministic transfer auto-linking at import. Off = every candidate is confirm-first. |
| `PURSER_SPLIT_BACKING_AUTO_ATTACH` | `false` | Attach a bank row to the split's account line it is the other side of at import, without asking, when it is certain: one posted row of exactly the line's amount, near the split, fitting no other line, no transfer and no nearer paycheck from the same payer. Off = every case is a card in Needs attention, one click to attach; a wrong automatic attach leaves every balance right, so no check would notice it. Runtime-editable in **Settings -> General -> Split lines** or `PUT /config` (`split_backing_auto_attach`). See [When the other account's row arrives](../../how-to/split-transactions/#when-the-other-accounts-row-arrives). |
| `PURSER_AI_PROVIDER` | `none` | AI categorization provider: `none`; `local`, a model you run behind an OpenAI-compatible API (Ollama, LM Studio, vLLM, a llama.cpp server, a LiteLLM gateway); `openai`, a hosted OpenAI-compatible service; or `anthropic`. `local` and `openai` send the same requests; `local` needs its own `PURSER_AI_BASE_URL` and never uses the hosted default. See [Use a local model](../../how-to/local-model/) and [what Purser sends](../../explanation/privacy-and-agents/#what-purser-itself-sends-to-a-model-provider). Runtime-editable in **Settings -> Categories -> AI categorization** or `PUT /config` (`ai_provider`). |
| `PURSER_AI_BASE_URL` | `https://api.openai.com/v1` | The OpenAI-compatible address for `local` or `openai`, usually ending in `/v1` (`http://host.docker.internal:11434/v1` for Ollama on the Docker host). The default serves `openai` only: saving `local` without an address of its own is refused with 422. Ignored for `anthropic`. |
| `PURSER_AI_API_KEY` | unset | Provider API key (write-only secret), optional for `local`. **Clear key** on the settings card (`PUT /config` with `"ai_api_key": null`) stores "no key", which also overrides this variable; `DELETE /config/ai_api_key` returns to it. Or `PURSER_AI_API_KEY_FILE`; see [Secrets in files](#secrets-in-files). |
| `PURSER_AI_MODEL` | unset | Model name. The settings card's **Find models** lists the server's models (`POST /config/ai/models`). |
| `PURSER_AI_TIMEOUT_SECONDS` | `30` | Seconds to wait for one provider answer. A model on modest hardware can need 120 or more. 5 to 600 through the settings card or `PUT /config` (`ai_timeout_seconds`). |
| `PURSER_AI_MIN_CONFIDENCE` | `0.7` | The AI categorizer's confidence floor, 0 to 1: a category guess below it is not applied, so the row stays uncategorized (and a bank-sync row then [needs review](../../how-to/review-new-transactions/)). A guess that names one of your accounts (`[account]`, a transfer) needs at least 0.85 whatever this says. Runtime-editable in **Settings -> Categories -> AI categorization** (**Minimum confidence**, as a percentage) or `PUT /config` (`ai_min_confidence`). |
| `PURSER_AI_DAILY_LIMIT` | `200` | The most transactions Purser's automatic categorization (after a bank sync, and `POST /categorize/run`) sends to the AI provider in one day of the household time zone, newest first. The rest stay uncategorized and are sent on a later day; `0` sends none. Rules and your earlier choices for a payee are not limited, and neither is [asking the AI about transactions you choose](../../how-to/local-model/#ask-about-transactions-you-choose). 0 to 10000. Runtime-editable in **Settings -> Categories -> AI categorization** (**Daily limit**) or `PUT /config` (`ai_daily_limit`). |
| `PURSER_REVIEW_UNCATEGORIZED` | `true` | Flag bank-sync transactions with no category as [needing review](../../how-to/review-new-transactions/). Reconciliation adjustments are flagged whatever this says. Runtime-editable on the **Categories** tab of **Settings -> Categories** or `PUT /config` (`review_uncategorized`). |
| `PURSER_ATTENTION_UNCATEGORIZED_DAYS` | `90` | Needs attention counts an uncategorized transaction toward its total (the number on the **Needs attention** link, the Overview card's header and `needs_attention`'s `total`) only when its transaction date is today or one of this many days before it, in the household time zone (`90` counts today and the 90 days before). Every one stays listed, and **Uncategorized transactions** always shows the full count too; nothing is hidden. Counted by transaction date, never by arrival, so a first sync that brings months of history does not flood the count. 1 to 3650. Runtime-editable under **Settings -> Advanced** or `PUT /config` (`attention_uncategorized_days`). |
| `PURSER_OIDC_ISSUER` | unset | OpenID Provider issuer URL (e.g. an Authentik instance). SSO enables when issuer, client id, and secret are all set; password login always remains as fallback. |
| `PURSER_OIDC_CLIENT_ID` | unset | OIDC client id. |
| `PURSER_OIDC_CLIENT_SECRET` | unset | OIDC client secret (write-only secret). Or `PURSER_OIDC_CLIENT_SECRET_FILE`; see [Secrets in files](#secrets-in-files). |
| `PURSER_OIDC_AUTO_PROVISION` | `false` | Auto-create a member account for an SSO identity whose email matches no account, ignoring letter case (requires the provider to assert `email_verified`). Off by default: such sign-ins get "account not provisioned" — pre-create users in the Purser UI (**Settings -> Users**) instead. |
| `PURSER_GRAFANA_URL` | unset | Grafana base URL for deep links on tool responses; links omitted when unset. |
| `PURSER_PRICE_PROVIDER` | `none` | Daily closes for holdings entered in Purser (and SimpleFIN holdings reported with no value): `none` (no provider; enter closes by hand), `tiingo` (US stocks, ETFs and mutual funds) or `eodhd` (exchanges worldwide and US mutual funds). The provider sees ticker symbols only. See [Enter holdings in Purser](../../how-to/manual-holdings/). |
| `PURSER_PRICE_FALLBACK_PROVIDER` | `none` | A second provider asked for what the provider does not carry or fails to answer: `none`, `tiingo` or `eodhd`; choose one other than `PURSER_PRICE_PROVIDER` (**Settings -> Market data** and `PUT /config` refuse the same one). Runtime-editable through **Settings -> Market data** or `PUT /config` (`price_fallback_provider`). |
| `PURSER_PRICE_STALE_DAYS` | `7` | A position entered in Purser whose newest close is older than this many days is flagged `stale` (and `price.stale` fires once). 1 to 365. |
| `PURSER_FEED_STALE_DAYS` | `4` | A mapped SimpleFIN account whose bank balance date is more than this many days old is stale: `feed.stale` fires once per frozen date and `whats_new` lists it until the bank updates. 1 to 90. Runtime-editable through `PUT /config` (`feed_stale_days`). See [Connect a bank with SimpleFIN](../../how-to/simplefin/). |
| `PURSER_PRICE_CHANGE_MIN_AMOUNT` | `1.00` | A fixed-amount schedule's charge has a different amount when the difference reaches this amount or `PURSER_PRICE_CHANGE_MIN_PERCENT` of the scheduled amount, whichever is smaller. Runtime-editable through `PUT /config` (`price_change_min_amount`). See [Price changes](../../how-to/schedules-and-bills/#price-changes). |
| `PURSER_PRICE_CHANGE_MIN_PERCENT` | `2` | The percent half of that threshold, more than 0 and at most 100. Runtime-editable (`price_change_min_percent`). |
| `PURSER_PRICE_CHANGE_CONFIRM_AFTER` | `2` | How many of a fixed schedule's latest charges must agree on a new amount before it is a price change (1 to 6). Runtime-editable (`price_change_confirm_after`). |
| `PURSER_PRICE_CHANGE_DEFAULT` | `alert` | What a new price does on a schedule created without `on_price_change`: `alert`, `ask` or `ignore`. Runtime-editable (`price_change_default`). |
| `PURSER_EVENT_CALLBACK_ORIGINS` | unset | Where agents may have Purser send MCP event webhooks: exact `https` origins (scheme, host and port, no path), comma-separated, for example `https://agent-gateway.example.com,https://192.168.1.30:8443`. Empty by default, so webhook delivery is off until you name an origin; an agent can always poll for events instead. A callback URL is compared with the list by its origin exactly (a different port is a different origin), and the list is the destination check: your agent gateway may be on a private address on your home network, so Purser does not require a public one. An entry that is not an https origin stops startup with an `error:` line naming it. Taking an origin off the list ends the subscriptions that deliver to it. The check covers the whole origin: any agent with a `read` token may have Purser POST its signed verification challenge to any path on it, so list only an origin that does nothing but receive events (a dedicated port or host name for your gateway's event endpoint), never one that also serves an admin interface or other API. Runtime-editable through **Settings -> Agents & API -> Events** or `PUT /config` (`event_callback_origins`, a list). An origin an agent asked for need not be typed: the same tab lists it with an **Allow** button, and a token with the `admin` scope can allow it with `POST /events/callback-requests/{id}/approve`. See [Have your agent watch for events](../../how-to/watch-for-events/). |
| `PURSER_TIMEZONE` | `UTC` | The household time zone, an IANA name such as `America/New_York`. Its calendar date is "today" everywhere Purser reasons about days: due and overdue bills, matching's late bills, snoozes, the digest's week ahead, net worth and balance defaults, reconciliation's "no future dates", price and feed staleness, and the Grafana forecast view. Timestamps (audit log, fetches, sessions) are stored in UTC and shown in the household time zone by the Purser UI; the scheduled job times stay UTC (06:45 matching and the rest), except the daily SimpleFIN sync, whose time (**Settings -> Connections**) is a clock time in the household time zone and keeps it across daylight-saving changes; changing the zone keeps that clock time in the new zone. The default keeps an existing install on the day it already had. Runtime-editable through **Settings -> General** or `PUT /config` (`timezone`); an unknown zone is refused with 422, and an unknown `PURSER_TIMEZONE` stops startup. Any token with read scope gets the current ledger day and zone from `GET /clock`, for a client that dates its own writes. |

The price providers' **API keys** have no environment variables on purpose:
Purser is the party that sends them, so they live only in Purser's encrypted
settings (**Settings -> Market data**, or `PUT /config` with `price_api_key`
and `price_fallback_api_key`). They are write-only: responses report only
`price_api_key_set` and `price_fallback_api_key_set`.

The SimpleFIN **sync schedule** (daily / every 12h / every 6h / hourly) is
runtime-only — set it in **Settings -> Connections**.

**Ask me before** (`ask_before`: `never`, the default; `when_supported`;
`always`) is runtime-only too, with no environment variable: whether Purser
asks the person, in the agent's app, before a consequential write is their
choice, set in **Settings -> Agents & API -> Ask me before** or with `PUT /config`;
`DELETE /config/ask_before` returns to `never`. It is a courtesy confirmation,
not a security boundary: the answer is whatever the agent's app reports (the
audit records it as `reported_by: "client"`), so it does not hold against a
compromised agent runtime or a script holding the token, and the same writes
are open to a `write` token over REST without asking. See
[Ask before an agent writes](../../how-to/ask-before-writes/).

## Compose extras

The bundled `docker-compose.yml` also reads settings of its own from `.env`.
Purser itself never sees the first two; `PURSER_BIND_ADDRESS` it only reports:

| Variable | Default | Purpose |
| --- | --- | --- |
| `POSTGRES_PASSWORD` | `purser` | The sidecar database's password. Set it before the first start; see [Run with Docker Compose](../../how-to/docker-compose/#set-the-database-password). |
| `PURSER_HOST_PORT` | `8000` | The port published on the Docker host. Change it when another program uses 8000; the default `PURSER_PUBLIC_URL` follows it. Not the same as `PURSER_PORT`, the port inside the container, which stays 8000. |
| `PURSER_BIND_ADDRESS` | `127.0.0.1` | The host interface the port listens on, passed to Purser as well so it can report how it is reached. See [Docker host binding](#docker-host-binding). |

Of Purser's own variables, the compose file passes `PURSER_ENCRYPTION_KEY`,
`PURSER_ENCRYPTION_KEY_FILE`, `PURSER_PUBLIC_URL`, `PURSER_ALLOWED_HOSTS`,
`PURSER_BIND_ADDRESS` and `PURSER_TIMEZONE` through from `.env`; set any other in
an [override file](../../how-to/docker-compose/#keep-your-changes-in-an-override-file).
The two key variables reach Purser empty when `.env` leaves them out, and an
empty variable counts as unset, so Compose itself requires neither: without a
key, the containers start and Purser stops at startup with an `error:` line.

## Licence and notices

Purser is licensed under the GNU Affero General Public License, version 3 only
(AGPL-3.0-only). The AGPL asks a network service to offer its source code to
the people who use it, so every Purser screen, signed in or not, has a
**Source code** link in its footer. The link opens `GET /source`, a public
route that redirects to `PURSER_SOURCE_URL`; `/llms.txt` names the same URL
for agents, and the OpenAPI document carries the licence. Running Purser
unmodified, the default is correct. If you change the code and let others use
your instance, publish your changed source and point `PURSER_SOURCE_URL` at it.

Third-party licences ship with every build:

- `THIRD_PARTY_NOTICES.md` at the repository root lists every third-party
  component the image, the web UI and the docs site ship (name, version,
  licence, source), with their licence and notice texts. The container image
  carries it and `LICENSE` in `/usr/share/doc/purser/`.
- The web UI serves the licences of the code bundled into it at
  `/third-party-licenses.txt` (the footer's **Third-party licences** link).
- Each MCP Apps widget carries its bundled packages' licences in a comment at
  the end of its HTML.

## Removed variables

Purser ignores these and logs a warning at startup while one is still set.

| Variable | Replaced by |
| --- | --- |
| `PURSER_PRIVACY_PURCHASE` | Agents ask for privacy per call with `withhold`; see [Privacy and agents](../../explanation/privacy-and-agents/). |
| `PURSER_PRIVACY_AMOUNT` | Agents ask for privacy per call with `withhold`; see [Privacy and agents](../../explanation/privacy-and-agents/). |
| `PURSER_AI_REVIEW` | Nothing: Purser no longer clears rows with a model after a sync. A transaction needs review only for a reason; see [Transactions that need review](../../how-to/review-new-transactions/). |
| `PURSER_REVIEW_MAX_AGE_DAYS` | Nothing: rows no longer age out of review. The flag clears when the row is fixed; see [Transactions that need review](../../how-to/review-new-transactions/). |

## Docker host binding

The Compose file publishes Purser on `PURSER_BIND_ADDRESS` (default
`127.0.0.1`) and `PURSER_HOST_PORT` (default `8000`) of the Docker host. These
are Compose settings; Compose also hands `PURSER_BIND_ADDRESS` to Purser, which
shows the result under **Settings**, **General**: this machine only, the
home network at `PURSER_PUBLIC_URL`, a reverse proxy, or not reported. To use Purser from another
machine on your home network, set `PURSER_BIND_ADDRESS=0.0.0.0` and
`PURSER_PUBLIC_URL` to the host's address (for example `http://192.168.1.20:8000`) together,
and list the machine's other names in `PURSER_ALLOWED_HOSTS`; see
[Another machine on your home network](../../how-to/docker-compose/#another-machine-on-your-home-network).
Beyond the home network, keep the default binding and put your own HTTPS
reverse proxy in front (see [Put Purser behind a reverse proxy](../../how-to/reverse-proxy/)).
