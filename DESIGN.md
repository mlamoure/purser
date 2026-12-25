# Purser — Design Document

**Self-hosted personal finance software, built to work safely with your own AI agent.**

Purser is a complete personal finance application that a person runs on their
own computer or server. Its apps, the web app and the native clients (§2.6),
cover accounts and their registers, bills and income, budgets, forecasts,
investments and loans, and a person can run their finances from them alone. The
person's own AI agent is a second way in, through MCP or REST, with a token the
person creates and the scopes they give it. Purser stores financial records,
performs calculations and exposes tools and context; it is not an AI and needs
no AI subscription. The optional model integration for categorization is off by
default.

This document is the ground truth for Purser's design and describes `main`.
Release status, and what is built but not yet released, is in `STATE.md`.

---

## 1. Design principles

1. **One API for the apps and the agent.** The web app and the native clients
   are full clients for a person; MCP and REST are the agent's interfaces. The
   apps use the same public REST API an agent does, never a private endpoint
   (decision 11). Tool ergonomics are part of the product: one tool call, with a
   compact response, answers any aggregate question, and an agent never sums
   rows in its context to get one. **Purser computes; the client interprets.**
   The optional server-side AI categorization follows its configured controls,
   a confidence floor among them, and the core works with AI disabled.
2. **Balanced postings and correction history.** A double-entry core sits behind
   a flat API. A transaction's postings sum to zero per currency, enforced in
   the application with a database trigger as backstop. Posted transactions are
   immutable; corrections are linked reversals.
3. **Retain source records.** Every bank-feed payload and every imported file's
   content is archived append-only before ledger processing (§7). Bank-feed rows
   link to their source records; a file import is recorded in the audit log, and
   manual entries and later corrections have their own audit history.
4. **The agent is the user's own.** It acts with the user's authority. Purser
   makes every write attributable and reversible, and every disclosure the
   agent's explicit choice, so a user can hand an agent their finances with
   scoped access, a full audit of reads and changes, and posted rows that are
   only ever corrected by linked reversals. Proposing instead of doing is a
   choice the agent makes per call when it acts on its own initiative (decision
   90). Being asked before a consequential write is a choice the person makes in
   settings, off by default, and never a ceiling on a token (decision 151).
5. **Match expected and imported transactions.** Expected transactions (manual
   entries and schedule instances) reconcile against imported reality. The
   posted amount always wins; the variance is recorded and useful.
6. **AI is optional.** Every feature is usable from the apps with no agent
   connected: an agent is an additional way in, never a requirement, and an
   operation reachable only through REST or MCP is a gap to close in the apps.
   Purser is fully functional with its own model integration disabled (§11).
   Model output carries provenance and is attributed and reversible like any
   agent write. What is the user's to decide, such as activating a rule or a
   detected schedule, stays a draft or a suggestion.
7. **Share the reporting data.** The web app draws each account's history and
   forecast, and MCP clients can render widgets. A stable read schema and shipped
   Grafana templates support broader reporting outside the app.
8. **The user's data stays under their control.** Purser, on the user's own
   server, is the only party that talks to the bank-feed provider. The
   connection's credential (a SimpleFIN access URL, a Plaid access token and the
   Plaid keys) is stored encrypted there and used only for those requests: no
   REST response, MCP tool or resource result, event, webhook, log line or model
   prompt carries it (§7, §9, §11). An agent reaches only what its token's scopes
   allow and reads only what it asks for; the person creates the token, chooses
   its scopes and can revoke it. Every REST request made with a token, every MCP
   tool call and every read of a financial resource is recorded in the audit log
   before its answer is released (§9 "Capture before release"), and the log is
   kept for the configured retention.
9. **Purser is the register.** Purser records what it is told and builds no
   guard, refusal, hold, flag or counter for a case nobody has seen in real use
   (decision 202). A mistaken or doubled entry is undone by reversing it, which
   every write already allows; a guard would also refuse what a person meant to
   record, and every later change would have to respect it. Two things are not
   such guards. Reconciling two real sources of the same money, such as a bank
   row and the entry it settles, is the product's work. The ledger's own
   invariants (balanced postings, immutable posted rows, append-only archives,
   the audit row, read-only closed accounts, units that never exceed a grant)
   are never relaxed. A defect is fixed however it was found, and a fix makes new
   use right rather than adding a fallback for old data.

## 2. System architecture

This section covers how Purser is built and deployed, what a day means, and what
every app shares: the chart reads, the web app's presentation rules and the rules
for native clients. An **app** is the web app or a native **client** (2.6). The
central rules:

- One image runs every role, and PostgreSQL is the only datastore.
- At most one scheduler runs, whatever the number of processes (an inert copy runs
  none, 2.1).
- "Today" has one definition, the household's (2.3).
- The server computes and an app draws: no app holds a figure of its own.

### 2.1 Stack and roles

| Part | Choice |
|---|---|
| Server | Python: FastAPI, SQLAlchemy 2.x, Pydantic v2, APScheduler in process |
| Database | PostgreSQL only, with `ltree` (category paths) and `pgcrypto` (UUIDs) |
| MCP | standalone FastMCP 4 (official SDK v2), streamable HTTP from the same process, with the same scoped tokens as REST |
| Web app | a static single-page app (Vite, React, TypeScript, shadcn/ui, Tailwind, TanStack Query, a client generated from the OpenAPI document), built with the image and served by FastAPI; no Node in the production image |
| Live reads | `/live`, one WebSocket on which a subscription is exactly a REST GET, answered by the same handler and authorization and pushed again when a write changes it (§10.9). Every app reads through it while it is open. |

**Roles.** `purser serve` runs the API, MCP, the web app and the scheduler;
`purser worker` runs every scheduled job and nothing else; `purser migrate`
applies the migrations. The default deployment runs `serve` alone. With the
optional worker, `PURSER_DISABLE_SCHEDULER` on the API keeps a second scheduler
from running, because the jobs take no lock against each other; the Helm chart
sets it when its worker is enabled. Every role migrates on startup, under a
session-level Postgres advisory lock held on the upgrade's own connection, so
roles that start together upgrade once.

**Data.** The ledger and the append-only JSONB archive of raw feeds share one
database.

- Amounts are `NUMERIC(20,4)`, never floats. Quantities and per-share prices are
  `NUMERIC(24,10)` (decision 239).
- Every decimal in a REST model is `purser.decimals.PlainDecimal`: a string at the
  value's own scale, never in exponent notation, with an unsigned zero. A new
  field uses it too, because Python's own `str` writes a ten-place zero as
  `0E-10`.
- Purser turns JIT compilation off on its own connections, not on the server: the
  planner overprices recursive walks of a correction chain and would compile them
  on every read.

**Currency.** Every amount and account carries an ISO 4217 code. Behaviour is USD
only, with no conversion; reporting tools take a `currency` that defaults to USD.
A transaction has one currency: a category of another currency is refused at
create and wherever a row is recategorized (an edit, a posted correction, a
transfer turned back into a category). The automatic passes, categorization and
applying a rule to history, skip such a target instead of failing on it.

**Feed paths** are of two kinds, chosen per account: a bank-feed provider
(background sync) and file import (files downloaded from the bank or exported from
Quicken). Both end in the same raw-first pipeline; §7 lists the members.

**An inert copy.** `PURSER_INERT=true` starts a copy with no scheduler in either
role and no outbound call but the OIDC sign-in, such as a restored backup beside
the live instance (decision 200).

- A new kind of outbound call must call `inert.refuse()` first, in its lowest
  request function. REST answers 409 with code `inert`. No caller above it may
  swallow the refusal or write before it, so nothing is recorded as failed or
  attempted; the docstring of `purser/inert.py` shows how.
- The one exception is the best-effort `terminated` notice of an MCP event
  subscription, which is skipped silently. Categorization treats the refusal as a
  provider that is down and still runs its rules and payee memory.
- `/healthz` and a banner in the web app say that the copy is inert.
- The switch is the whole mechanism. No command neutralizes a restored database,
  so its data stays as it was and the copy can later run live.

### 2.2 Processes and topology

**Listeners.** `purser serve` answers on two ports from one server application in
one event loop: plain HTTP on `PURSER_PORT` (8000) for browsers and agents, and
HTTPS on `PURSER_HTTPS_PORT` (8443) for native clients, with a certificate from
Purser's own authority (decision 362; §9 "HTTPS for native clients"). HTTPS starts
after HTTP, which owns the application's startup and shutdown, and stops before
it. HTTPS fails soft: a bind error, or an authority that cannot be read, is logged
with its cause as `https port not served`, and HTTP keeps serving.
`PURSER_HTTPS_PORT=0` turns it off, and an inert copy serves none.

**Several serve processes.** One Python process runs one request's Python work at
a time, so `PURSER_SERVE_PROCESSES` (1 to 32) runs that many behind the same two
ports (decision 376). It is opt-in: the default, and every documented deployment,
is 1.

- Above 1 the scheduled jobs must run in `purser worker`: `serve` refuses to start
  unless `PURSER_DISABLE_SCHEDULER` is set or the copy is inert.
- One parent migrates, prints the setup code, binds the ports and starts the
  children, and passes a stop signal to all of them. A child that dies stops the
  others and the parent exits 1, so the restart policy brings back every process.
- A process can open 51 database connections (a pool of 10, 40 more under load and
  its listener) and the worker about 10. When N × 51 + 10 exceeds what the
  database admits, the parent logs an error and still starts, because the extra
  connections open only under load.

A replica behind a proxy (the Helm chart's `api.replicas`, or Compose replicas)
holds its own state just as a process does:

| Shared through Postgres | Per process |
|---|---|
| sessions and tokens | the sign-in, setup-code and password-reset throttles: N processes allow N times the guesses |
| the setup code | the limits on webhook verification handshakes: N times the rate |
| the certificate authority | the server certificate and the HTTPS port's status |
| `/live` and agent-socket notices (`LISTEN/NOTIFY`) | the limits and re-runs of `/live`, the connection pool and the listener |
| the agent socket's one owner | the audit capture health in `GET /audit/options`: that process's failures only |
| the migration lock | the search text cache, which follows other processes' writes by itself, and the runtime settings cache (30 s) |

A settings change reaches the other serve processes with its live notice, not
after the 30 seconds: a process drops its copy on any notice that names the
settings topic, and never caches a read that began before the drop. Every settings
write must therefore be audited as `config`, which names all topics. The worker
has no listener and follows within the 30 seconds.

**Deployments.** Docker Compose is the default, with two containers, `purser` and
`postgres`. Setup downloads `docker-compose.yml` from the release tag and pulls
the image it names; nothing is built on the host, though the file keeps a `build:`
section for a source clone. The Helm chart (`charts/purser`) is the second
supported deployment, and every release is tested with it on a cluster (decision
155). Its bundled database is for evaluation only. That test does not cover
ingress controllers or TLS, managed clusters and their storage classes, database
operators, or more than one API replica, and the how-to says so. Images are built
natively for linux/amd64 and linux/arm64; a native macOS installation is not
supported.

**Releases** use calendar versions, `YYYY.M.PATCH` with no zero padding (also
valid semver and PEP 440). `pyproject.toml`, `purser.__version__`, the chart's
`appVersion` and the Compose files' image carry the same one, and the git tag and
the image tag are `v<version>` (`ghcr.io/mlamoure/purser:v<version>`).

### 2.3 Time and scheduling

**Instants are UTC; the day is the household's** (decision 105). With two
definitions of today, one page could call a bill late while another lists it as
coming.

- **Instants** (the audit log's `at`, `fetched_at`, `created_at`, token and
  session expiry) are `TIMESTAMPTZ`, written as UTC.
- **The ledger day** is the calendar date in the `timezone` setting: an IANA name
  from `PURSER_TIMEZONE`, with a runtime override, default `UTC`. Every
  calendar-day decision reads `purser.clock.ledger_today()`, and an instant
  becomes a day through `clock.ledger_date()`. Nothing takes a day from the host's
  local zone. The readmodel computes the same day in SQL (§3.1).

Such decisions include "today" for schedules and their default anchor, overdue and
next due, matching's aging and `bill.late`, suggestions and snoozes, recurrence
detection, the digest's week of bills, the default dates of net worth and
balances, a reconciliation's "not in the future", stale holdings, prices and
feeds, and the day an account closed. The day of a fetch's holdings and of a
bank's reported balance is the ledger day too (decision 402), so an evening sync
west of UTC values the holdings on the day it levels the cash.

Three things keep the UTC date on purpose:

- the dates of imported SimpleFIN rows, which are never re-dated, and the drift
  check's freshness gate, which compares with them;
- the SimpleFIN fetch window, whose bounds are epoch seconds at UTC midnight and
  whose 90-day reach counts back from now;
- a coin's daily close, because the exchange's day is a UTC day.

**Job times are UTC**, except two that are the household's clock time: the daily
SimpleFIN sync (decision 111), and `transactions.book_due` at 00:00, which moves
entries due that day to pending (decision 247).

### 2.4 Chart reads

Every chart in a Purser app is drawn from **one REST read that returns everything
the chart shows, already computed**: points, markers, alerts, tile values, the
windows on offer and the legend's facts (decision 332). An app decides only how to
draw them: line styles, colours, hover, keyboard, and the words for each `kind`
from the shared vocabulary ("Lowest", "Most owed"). It computes no figure: no
join, extreme, threshold check, percentage or remainder.

Each read has read scope and uses the calculation behind the matching API read and
MCP tool, never a second copy, so an agent and a chart agree on every figure. The
fields are in the OpenAPI document.

| Read | Chart | Same calculation as |
|---|---|---|
| `GET /accounts/{id}/charts/balance` | the account page's Balance card; Coming up (`history=off`) | `/balance/history`, `/forecast` |
| `GET /charts/net-worth` | the Overview's Net worth | `/networth`, `/networth/history` |
| `GET /charts/spending` | the Overview's Spending; the Spending page's tiles and categories | `/spending/summary` |
| `GET /budgets/{id}/charts/actual` | Budget against actual | `/budgets/{id}/status` |

The investment, payoff and equity charts draw §8's own reads. Sub-categories,
payees and spending by month stay on `/spending/summary`.

**Windows.** The balance and net worth reads share one ladder (decision 238):
`1m 3m 6m ytd 1y 5y 10y all`. A window is offered only when the history began before
its first day, since an uncovered one would draw flat zeros and an absurd
percentage; asked for anyway, it answers as `all`. `all` is offered once the
history began before today, and has no limit in years: a read samples at most 400
points. The default is `1y`, or `all` when a year is not covered. A change's
percentage is null when the opening is zero and from 1,000% either way.

**Account balance and forecast.**

- **What is asked**: a history window or `off`, and a forecast of 1 to 365 days or
  none; at least one of them. A closed account never forecasts.
- **One snapshot.** History and forecast are one committed state and one ledger
  day. While bank matching settles after a sync, a read with a forecast answers
  503 `forecast_updating` with `Retry-After`, as `/forecast` does.
- **Plotted sign.** On a credit card or a loan the values are what is owed: the
  ledger balance negated, with a band's low and high swapped, and a change reads
  the same way. A forecast's events keep the ledger's sign.
- **Today comes twice** with a forecast: the live balance the header shows, where
  the forecast opens, then today with what is due or overdue applied.
- **The lowest point** (the most owed) is the least ledger balance on the plot,
  the earliest on a tie. When sampling skipped the history's true low, its day
  joins the points, so the marker names a drawn point.
- **A scheduled day names its occurrences**: the payee (the description on a
  transfer), the amount, and the ids that Bills & income and Needs attention use,
  so an app draws the day's card and opens an occurrence from this read alone
  (decision 379).
- **Money added.** A brokerage account's history has a second line, "Starting
  value plus money added": the window's first value plus every deposit less
  withdrawal since, from its performance series (decision 325). The gain is the
  gap between the lines. Neither exists on forecast days, before the first value
  or on other accounts.
- **The end of the forecast** is a figure only when the forecast moves the
  balance.

**Alerts** come only with a forecast: below zero (an account that is not a card or
a loan), below the minimum balance (checking, savings or cash with one), and over
the limit (a credit card with one).

- An account whose live balance is already past a line gets that alert dated today
  and marked `opening`, even when a deposit due today lifts it back. Otherwise the
  alert is the first forecast day past the line. The chart, `/forecast` and the
  nightly shortfall scan share one rule for that day
  (`core.forecasting.first_below`); the scan ignores the opening condition and
  looks only at forecast days, today included. `/forecast` and MCP
  `forecast_balance` report an opening balance below the floor (the minimum
  balance, or zero) as `opening_shortfall`, never on a credit card.
- **Could dip** is a warning, not an alert: the low edge of the estimates falls
  under the minimum (or zero) although the point forecast stays above. It is left
  out beside an opening alert and on a card or loan.
- **A withheld limit stays withheld.** With amounts withheld, the credit limit,
  the distance over it and the whole over-limit alert are left out: the alert's
  day beside the owed amounts would bound the limit.

**Net worth.** The tiles are today's `GET /networth`, with liabilities negative.

**Spending by category.** The period's largest top-level expense categories (5 by
default, at most 200), then one bar for the rest unless that is zero. A share is a
whole percent of the period's total, rounded half up, and null when the total is
not positive; what is left over is a percentage of income only when income is
positive and nothing was overspent. A category missing from the previous period
counts as zero when that period's list was complete, and as unknown when it was
cut short. Balance adjustments are given beside the spending (§3.2 "Balance
adjustments").

**Budget against actual.** One bar for each top-most line, all on one scale,
grouped as expense, income and yearly; yearly lines are judged on the year to
date. §3.8 owns the states and the pace.

**When a read fails**, what already loaded stays on screen with the error. The
Balance card falls back to the history alone, a failed change of range leaves the
last chart dimmed, and the Budgets page draws its chart only for the period its
table shows.

**Legends, not sentences** (decision 416). No chart has an explanatory paragraph
under it. A legend names only what is drawn, a key appears only when it applies
("Estimate range" only when there is a band, "No scheduled transactions" when the
forecast is flat), and a key that needs explaining explains itself on hover and
keyboard focus. A possible dip is a warning line of its own. Nothing that belongs
to another surface, such as matches to confirm or schedule suggestions, appears on
a chart (decision 425).

**Scheduled days on the balance chart** work the same way in every app, by its
platform's means. No other chart has them.

- *One mark a day, under the chart*, in a row below the date axis, with a target
  at least 24 px wide. The forecast line keeps only today's dot, the ring of a
  labelled mark and the active point.
- *Pointer.* A vertical guide follows the pointer across the plot and the row.
  Within 12 px of a scheduled day it snaps to it (the nearest, the later on a
  tie); elsewhere it reads the nearest day.
- *Day card.* The day's occurrences by payee, or by description where there is
  none, with signed amounts, beside the balance after them.
- *Pinning.* A click or Enter on a day with a card keeps the card open and selects
  the day for the register. Esc or a click elsewhere closes it; a click on another
  such day moves it. A tap never pins: the card already stays after a touch, and a
  pin would stop the finger moving along the line.
- *Keyboard.* `[` and `]` move to the previous and next scheduled day and stop at
  either end. A live region speaks the card's text.

### 2.5 Web app presentation

These rules hold on every page of the web app. The native clients use the same
words and meanings.

- **Tooltips** come from one component, `components/Tooltip.tsx`, never the
  browser's `title`, which does not open from the keyboard or by touch (decision
  210). A **Hint** is a name or one short sentence, an **Explainer** says what a
  word on the page means, and a **Detail card** shows the figures behind a figure.
  A tooltip opens after 300 ms or on keyboard focus, stays open under the pointer
  and closes with Escape; a screen reader hears its words once. What a form
  control does in more than a sentence is visible text beside it.
- **A split's Detail card** groups its lines as Income, Expenses, Transfers and
  Other with subtotals (when all are of one kind, each line's share instead),
  marks an account line still waiting for its bank row, and ends on the bank
  amount.
- **Charts** (decision 216). Hovering never changes the page's layout: the header
  row has a fixed height and is the chart's live region, and the day card floats
  over the page and is visual only. History is a smooth solid line. On the balance
  line every day after today is dashed steps with no fill, so there dashed always
  means "has not happened yet"; a comparison line beside it has its own dash and
  legend key. An estimate is marked by its band and "≈", never by the line's
  style.
- **The account page's chart** holds history and forecast in one line (decision
  217). Checking, savings, cash and credit cards open at 3 months back and 30 days
  ahead, other types at a year with the forecast off. The ranges are in the page's
  address, absent at their defaults. Bills & income holds no chart.
- **Names** (decision 229). A transfer is named "Transfer to" or "Transfer from"
  and the other account, from the side in view. Bills & income names a schedule by
  its transfer, payee, category or account, in that order, and never by
  `schedules.name`, which is the memo when one is set. A pending manual row offers
  the same actions whether a person or an agent wrote it.
- **Bank providers** (decision 218). `lib/feedProviders.tsx` is the one list that
  Connections and the setup wizard read; a new provider is one entry there and one
  component on each page. A provider the server does not offer stays in the list
  as "Coming soon" and makes no request.
- **A row's own actions are in one "⋯" menu** at the row's end, named "More
  actions for ⟨row⟩" (decision 418), in the register, Bills & income, Positions
  and the Settings lists of symbols, rules, users and webhooks. Destructive
  actions come last, after a separator, and keep their confirmations. A form opens
  in or under the row with focus in its first control, and focus returns to the
  button when it closes. **A decision the row waits on stays a visible button**
  (activating a draft rule, mapping or ignoring a feed account, an agent's
  callback request), as do a form's Save and Cancel, a page's buttons and those on
  Needs attention cards.
- **Settings, Rules has a tab for each kind of rule** (decision 414): Categorize,
  where it opens, Rename and Transfers, each with its own address and the count of
  its rules that are not deleted. A link to a rule opens that rule's tab. A
  condition on a row's description reads "Bank text" (§4.9).
- **The sidebar's width is the person's** (decision 424, web app only). From the
  large breakpoint up its edge moves by pointer or keyboard between 14rem and
  30rem; a double-click or Enter restores 17rem. The page always keeps 47rem, so a
  small window limits what is drawn but not the width chosen. The browser
  remembers it, not the server, because a width suits a screen and not a person.
  The sidebar does not collapse to icons.
- **The icon** is the outlined P in white on a rounded tile of Purser's green,
  `#046c3d` (decision 429). One drawing is kept as three identical files
  (`frontend/src/assets/favicon.svg`, `docs/public/favicon.svg`,
  `purser/mcp/icon.svg`) with the rasters made from it, so a change changes all of
  them. The agent's icon is a different one, the robot (§10.8).

### 2.6 Clients

A **client** is a first-party native Purser app: one per operating system, each in
its own repository. **Purser for Linux** exists (repository
`purser-desktop-linux`, OAuth client `purser-linux`). The name **Purser for Mac**
(`purser-desktop-mac`, `purser-mac`) is reserved, and later clients follow the
same naming. The server's image, Helm chart, MCP server and skills are named
`purser`. This section holds what every client shares. A client's own `DESIGN.md`
holds what is specific to its platform, with its own decision log; on shared
behaviour this document wins.

- **A full app.** A client covers the web app's pages, setup and administration
  included, and works with no agent connected (§1, principle 6). It also carries
  the person's side of the agent relationship (§10.8): from any screen or row a
  person can ask their own agent about what they are looking at, the anchor
  travels with the question, and answers and change requests show live. Purser
  stays the relay.
- **One API.** A client needs only the public REST API and `/live` (decision 309).
  Each device signs in with its own grant (§9 "Signed-in devices"), connects over
  HTTPS (§9 "HTTPS for native clients"), subscribes to its reads (§10.9) and draws
  its charts from the chart reads (2.4).
- **Native, with the web app as the reference** (decision 310). A client uses the
  web app's vocabulary (register, cleared, needs attention, manual transaction,
  agent request), its pages and its flows, and follows its platform's interaction
  conventions. Charts show the same data and insights in every app; how they are
  drawn is consistent within an app and may differ between platforms.
- **Parity.** A change a person can see or do in the web app is built in every
  released client in the same round (decision 430), and a client feature the web
  app lacks comes to the web app too. `CLAUDE.md` holds the process; `STATE.md`
  says which clients are released and what each has.
- **The person's permissions.** A client supports every operation the API allows
  the person (decision 420). The server enforces role, scope, ownership, state and
  any proof an action needs. A public client identifier alone never establishes
  who is calling. §9 "Device permissions" covers approval.
- **Compatibility across one release** (decision 312). A client is released on the
  server's release day with the server's version. The server also accepts the
  previous release's clients, so a server that updates itself does not break them.
  A breaking API change therefore tolerates the old form for one release and has a
  `Release note:` line. A client reads `purser_version` and
  `purser_oldest_client_version` (the previous release) from discovery,
  `/.well-known/oauth-authorization-server`, and says plainly which side needs an
  update; the server does not enforce it. Clients carry the server's licence and
  are published the same way, one snapshot per release.
- **A group lists its favorites first** (decision 428). Wherever accounts are
  listed by group, a group's favorites (§3.4) come first in name order, ignoring
  case, each with a small filled star before its name; the rest keep the order of
  `GET /accounts`. A list an account is picked from keeps its order.

**What a client must not do:**

- use a private endpoint or plain HTTP;
- talk to the agent, or have an AI of its own: the person's agent answers;
- wrap the web app, or share a UI framework with another client;
- link to the web app for what it lacks: a page is in the client or not shown;
- show desktop notifications or report crashes (decision 311).

**Purser for Linux** is built with GPUI for every Linux desktop, not one
distribution: one layout everywhere, with an appearance that follows the desktop
(Omarchy's theme with live reload, otherwise the XDG Settings portal's colour
scheme and accent). A sandboxed desktop test suite (Hyprland, KDE Plasma and
GNOME) runs before each release. If the Orca screen reader cannot be made to read
it, the client moves to Qt.

## 3. Data model

This section says what Purser stores and which rules hold between the rows. The
migrations in `migrations/versions/` are the schema. `SCHEMA.md` is a reference
generated from them, with every table, column, type, default, constraint, index,
trigger, function and view, and a test fails when the two differ (decision 433).
What follows is what the schema cannot say: what a row is, which rules the
database holds, and what a column means where its name does not tell.

| Subsection | Covers |
|---|---|
| 3.1 | the tables, the rules the database enforces, columns that need explaining, the read views |
| 3.2 | categories and system accounts |
| 3.3 | the ledger: the flat form, transfers, splits, merges |
| 3.4 | the life of an account |
| 3.5 | derived balance tables |
| 3.7 | reconciliation |
| 3.8 | budgets |

There is no 3.6.

**Conventions every table follows:**

- **Ids** are UUIDs that Purser makes, except `historical_edits.id`, which is
  the caller's. A table with one row per account,
  transaction or connection uses that row's id as its key. A table that can hold
  only one row has a boolean key that must be true. Symbols, setting names and
  days are keys of their own.
- **Money** is `NUMERIC(20,4)`, quantities and per-share prices are
  `NUMERIC(24,10)`, and neither is ever a float. Rates, percentages and the
  total-return factor are `NUMERIC` with scales of their own. The only
  floating-point columns are `matches.score` and `ai_category_asks.confidence`. A
  decimal inside a JSON value is a string.
- **Currency.** An account, a posting, a schedule and a stored balance carry an
  ISO 4217 code. Behaviour is USD only (§2.1).
- **Instants** are `TIMESTAMPTZ`; days are `DATE` in the household's zone (§2.3).
  `created_at` is the start of the writing database transaction, so rows written
  together share it. In `position_events`, `lots`, `lot_dispositions`,
  `holdings_captures` and `share_movements` it is the clock at the insert, because
  the order within one write matters there.
- **NULL is "not known" or "does not apply"**, never zero. An unknown cost basis,
  price or balance date is NULL.
- **Paths** are `ltree`. §3.2 has the rules for them.
- **Encrypted columns** end in `_enc` and hold Fernet ciphertext; the ORM
  attribute drops the suffix, except where the code opens the value itself. SQL
  cannot search, sort or join on one. Where SQL must match the value, a keyed hash
  stands beside it (`*_bidx`, a **blind index**), and an id that SQL needs is kept
  in a column of its own. §9.10 has what is encrypted and why. A table with an
  encrypted column needs a primary key of one column, which key rotation uses to
  find the row; that is why `loan_rates` and `slot_certainty` have an `id` beside
  their natural key.
- **Who did it** is a token (`created_by`, `decided_by`, `actor_token_id`). A
  `session` token is a person and an `api` token an agent; NULL is Purser itself.
  Where a table also has an `origin` of `manual` or `agent`, it is that same fact
  kept with the row.

### 3.1 Tables, invariants and read views

#### The tables

Every table once, with the section that owns its behaviour.

| Table | A row is | Owner |
|---|---|---|
| **People, access and devices** | | |
| `users` | a person who can sign in | §9.1, §9.5 |
| `api_tokens` | a credential: a signed-in session, or a token for an agent or a script | §9.1 |
| `oauth_grants` | one signed-in device, a browser or a native app | §9.4 |
| `password_resets` | a person's outstanding one-time reset code | §9.3 |
| `setup_code` | the code that first-run setup asks for; exists only while there is no user | §9.2 |
| `certificate_authority` | Purser's own certificate authority | §9.7 |
| **Keys and settings** | | |
| `encryption_canary` | a known value under the current key, which ties the key to this database | §9.10, §10.6 |
| `encryption_keys` | one wrapped key for the keyed hashes, by purpose | §9.10 |
| `app_settings` | one runtime setting that overrides the environment | §9.11 |
| `ledger_clock` | the environment's time zone, for SQL | §2.3 |
| **Bank feeds and the archive** | | |
| `connections` | one stored credential at a bank-feed provider | §7, §7.1 |
| `ignored_feed_accounts` | a delivered account someone chose not to track; mapping it deletes the row | §7.1 |
| `raw_fetches` | one payload as it arrived: a fetch, a file, a capture | §7 |
| `plaid_items` | the Plaid side of a connection, kept after the link is removed | §7.7 |
| `plaid_link_sessions` | one attempt to link or repair a bank through Plaid, and how it ended | §7.7 |
| **Accounts and the ledger** | | |
| `accounts` | a real account, a category or a system account | §3.2, §3.4 |
| `payees` | one name a transaction can carry | §11.5, below |
| `transactions` | one revision of a transaction | §4 |
| `postings` | one leg of a transaction on one account | §3.3 |
| `transaction_memos` | a person's or an agent's note on a transaction | §4.9 |
| `transaction_voids` | one void of a pending or posted row, and its restore | §4.6, §4.7 |
| `historical_edits` | the receipt of one applied reviewed edit | §4.5 |
| `historical_edit_fragments` | a void that belongs to a reviewed edit and is restored only with it | §4.5 |
| `cleared_marks` | one side of a posted row that someone marked cleared | §5.21 |
| **Balances** | | |
| `account_running_balances` | an account's balance after one transaction (derived) | §3.5 |
| `balance_watermark` | the two dates from which derived balances are stale | §3.5 |
| `clearing_open` | one account's side of a row whose clearing is not settled (derived) | §5.20 |
| `net_worth_daily` | net worth on one day, in one currency (derived) | §8.12 |
| `account_reconciliations` | one reconcile: "the statement said X on D" | §3.7 |
| `account_starting_balances` | what an account's starting balance is derived from | §7.5 |
| `brokerage_true_ups` | one balance true-up, with the figures it used | §7.4 |
| **Splits and merges** | | |
| `merges` | a set of split entries settled by bank rows, or kept without any | §3.3 |
| `merge_entries` | one split entry of a merge | §3.3 |
| `merge_rows` | one bank row of a merge | §3.3 |
| **Schedules, matching and suggestions** | | |
| `schedules` | a recurring or one-time bill, income or transfer | §6 |
| `schedule_lines` | one split line of a schedule | §6.5 |
| `instance_certainty` | what is known about one occurrence's amount and date | §6.3 |
| `slot_certainty` | the same for a slot that has no occurrence yet | §6.3 |
| `instance_statements` | a card statement recorded on the payment that pays it | §6.7 |
| `matches` | one pairing of an entry and a bank row, whatever became of it | §5 |
| `suggestions` | one card in the inbox, kept after it is decided | §6.9 |
| **Rules and categorization** | | |
| `rules` | one instruction that runs on new rows | below, §5.16, §5.18, §7.1, §11.1 |
| `ai_category_asks` | one answer the AI provider gave about one transaction | §11.4 |
| **Investments** | | |
| `holdings_snapshots` | one symbol on one account on one day | §8.1, §8.2 |
| `positions` | one symbol on one account, with its events or lots | §8.2, §8.5 |
| `position_events` | one buy, sale, vest, count, transfer out or stock split | §8.2 |
| `share_movements` | one share movement as the feed provider stated it | §7.7 |
| `holdings_captures` | one applied broker list of lots or awards, or one batch of events | §8.2, §8.5 |
| `lots` | shares acquired together | §8.5 |
| `lot_dispositions` | shares that left one lot, or left without a lot | §8.5 |
| `awards` | one equity grant; nothing that values holdings or net worth reads it | §8.5 |
| `award_vests` | one dated vest of an award | §8.5 |
| `security_prices` | one close: symbol, day, source | §8.3 |
| `price_answered` | the dates a provider has answered for good, per symbol | §8.3 |
| `security_settings` | how one symbol is priced | §8.3 |
| `security_mixes` | one security's share of each asset class | §8.8 |
| `target_mixes` | the asset mix a person aims for, in one scope | §8.8 |
| **Property and loans** | | |
| `asset_details` | what a property account is; one for every such account | §8.10 |
| `asset_value_changes` | one recorded change in an asset's or a loan's value | §8.10, §8.11 |
| `loan_terms` | what the lender's note says | §8.11 |
| `loan_rates` | a rate from a date on | §8.11 |
| **Budgets** | | |
| `budgets` | a named set of targets | §3.8 |
| `budget_lines` | one version of one category's target | §3.8 |
| **Agent requests** | | |
| `agent_requests` | one thread between a person and their agent | §10.8 |
| `agent_request_claims` | one period in which an agent held a request | §10.8 |
| `agent_request_entries` | one message, activity line or answer | §10.8 |
| **Events and webhooks** | | |
| `events` | one thing that happened; durable, so a subscriber can replay | §10.6 |
| `webhook_subscriptions` | an administrator's webhook | §10.7 |
| `event_subscriptions` | an agent's MCP Events subscription | §10.6 |
| `event_callback_requests` | a receiver an agent asked for that is not allowed yet; allowing it deletes the row | §9.8 |
| `webhook_deliveries` | one event on its way to one of either kind | §10.6, §10.7 |
| **Audit** | | |
| `audit_log` | one call, or one change to one thing | §9.9 |
| `audit_receipts` | whether a call's answer was handed to the connection or cut off | §9.9 |

Event names are in code: `purser/event_registry.py` classifies the keys of every
type (§9.6), and `purser/event_catalog.py` declares the types agents can
subscribe to (§10.6).

#### Invariants the database enforces

The service checks a rule first and explains a refusal, because a refusal by the
database would quote the row. The database refuses what slips past it.

**Triggers:**

| Trigger | On | Refuses | Exception |
|---|---|---|---|
| `transactions_zero_sum`, `postings_zero_sum` | `transactions`, `postings` | at commit: a pending or posted transaction whose postings do not sum to zero in each currency | `expected` and `void` rows are not checked |
| `transactions_posted_immutable` | `transactions` | any update of a posted row | `status` to `void` together with `superseded_by`, in one write (§4.1) |
| `transactions_posted_undeletable` | `transactions` | deleting a posted row | none |
| `postings_posted_immutable` | `postings` | adding, changing or deleting a posted transaction's posting, or moving one into or out of it | the postings written in the database transaction that creates the row, so a transaction can be born posted |
| `postings_closed_account_guard` | `postings` | a new posting on a closed account | the accounts an explicit edit of posted history names for its own database transaction (§3.4). It sees inserts only |
| `raw_fetches_no_update_delete`, `raw_fetches_no_truncate` | `raw_fetches` | update, delete, truncate | none |
| `position_events_immutable` | `position_events` | any update: a correction is a reversal row | deleting is not refused, so events can go with their account |
| `share_movements_immutable` | `share_movements` | any update: a cancellation is a new row | the same |
| `holdings_captures_immutable` | `holdings_captures` | update, delete | none |
| `lots_guard` | `lots` | deleting a lot; changing its position, dates, shares, acquisition, ordinal, origin or what opened it; any change of a voided lot's basis, plan identity or void | the broker's reference and the plan identity may each be set once, from NULL |
| `lot_dispositions_immutable` | `lot_dispositions` | update, delete | a broker's closed lot may be voided, once |
| `instance_certainty_original_immutable` | `instance_certainty` | changing an `original_*` estimate | none |
| `slot_certainty_original_immutable` | `slot_certainty` | changing `original` | none |

A last trigger refuses nothing: `transactions_seed_stable_id` gives a new row its
own id as `stable_id` unless the writer carries an earlier one.

**Switching a guard off.** Outside a migration, two operations do, each inside its
own database transaction:

- the guarded deletes (`delete-account`, §3.4, and the purges of §7 "Operator
  repair commands"). They never touch `raw_fetches`;
- `rotate-key` (§9.10), which rewrites ciphertext on guarded rows, `raw_fetches`
  included.

Each keeps a list of the triggers it switches off. A new guarded table goes on the
first (`_POSTED_GUARD_TRIGGERS` in `purser/admin/account_delete.py`) when its rows
go with an account, and on the second (`_GUARD_TRIGGERS` in
`purser/admin/rotate_key.py`) when its guard would refuse rewriting an encrypted
column.

**Why facts about a posted row sit in side tables.** The guard freezes every
column of a posted transaction, new ones included. Whatever is learned or decided
about a row after it posts therefore has a table of its own: memos, voids, cleared
marks, merges, true-ups, value changes, starting balances. Memos and cleared marks
are keyed by `stable_id`, so they follow a correction by themselves. They have no
foreign key, because that id is not unique in `transactions`.

**Uniqueness and shape rules a reader might not expect:**

| Rule | Held by |
|---|---|
| A path is unique over every account, real or virtual | `accounts_path_uniq` |
| One ledger account per delivered account of a connection | `accounts_connection_external_uniq` |
| A system account is always virtual | `accounts_equity_virtual` |
| Hidden, closed, favorite and the feed settings exist on real accounts only | `accounts_virtual_*` |
| Kind, group and tax type are set on every brokerage account and on nothing else | `accounts_investment_brokerage` |
| Bank balance is cash: only with holdings entered in Purser. Balance true-up: only with feed holdings | `accounts_feed_balance_is_cash_manual`, `accounts_balance_true_up_feed_brokerage` |
| A content hash is unique in the whole table, void rows included. No account is in the key because the hash covers the row's account at its source, or the provider's own row id | `transactions_content_hash_uniq` |
| A posted row is corrected at most once; a further correction starts from the replacement | `transactions_reverses_id_uniq` |
| One live void per original | `transaction_voids_live` |
| One live match (proposed or confirmed) per entry and per bank row | `matches_expected_live_uniq`, `matches_posted_live_uniq` |
| One suggestion per fingerprint, whatever its status | `suggestions_fingerprint_key` |
| One starting balance per account; one true-up per account and fetch | the primary key; `brokerage_true_ups_once_per_fetch` |
| A reconciliation names an adjustment exactly when its amount is not zero | `account_reconciliations_adjustment_shape` |
| A repeated value-change reference is one change | `asset_value_changes_account_id_reference_key` |
| A feed fetch names its connection and nothing else does | `raw_fetches_source_connection` |
| A schedule is flat or a transfer, never both; statement sizing needs a transfer and both of its settings | `schedules_flat_or_transfer`, `schedules_cycle_*` |
| A slot's evidence cannot be confirmed by history | `slot_certainty_no_confirmed_history` |
| A rule has exactly the fields of its type (below) | `rules_*_shape` |
| One open position per account and symbol | `positions_open_symbol_uniq` |
| An event is reversed once and replaced once; a split has one cash-in-lieu sale; a cash row belongs to one trade | `position_events_*_once` |
| Each kind of event has only its own fields | `position_events_*_shape` |
| A capture's exact request is applied once per account and kind | `holdings_captures_request_once` |
| A lot has one origin, an event or a capture; per position, its reference is unique, and so are its date, plan and ordinal together (a voided lot frees them) | `lots_one_origin`, `lots_ref_uniq`, `lots_natural_uniq` |
| A disposition belongs to an event or to a capture; a broker's closed lot is recorded once while it is not voided | `lot_dispositions_one_origin`, `lot_dispositions_closed_once` |
| A vested vest has gross = net + withheld, and a lot exactly when net shares were delivered; a lot or an event belongs to one vest | `award_vests_vested_shape`, `award_vests_lot_once`, `award_vests_event_once` |
| Asset classes add up to exactly 100, so no partial mix can be stored; one target per scope | `security_mixes_sum`, `target_mixes_sum`, `target_mixes_one_per_scope` |
| One active budget; names unique ignoring case among budgets not archived; an archived budget is never active | `budgets_one_active`, `budgets_name_lower_key`, `budgets_archived_inactive` |
| An email is unique whatever its case; an SSO link is unique as issuer and subject | `users_email_lower_key`, `users_oidc_identity_key` |
| One new Plaid link waits at a time; its bearer values exist only while it waits | `plaid_link_sessions_one_new_waiting`, `plaid_link_sessions_bearer_only_while_waiting` |
| One open claim per agent request | `agent_request_claims_open` |
| One delivery per subscription and event, and each delivery belongs to one kind of subscription | two unique keys, `webhook_deliveries_one_subscription` |

**What the database leaves to the code.** These look enforced and are not:

- `(schedule_id, occurrence_date)` is not unique in `transactions`: an undone
  match leaves two rows of one slot. The materializer looks for the slot in every
  status before it creates a row (§6.2).
- An account has one holdings row per symbol and day only by the code's care. The
  one index is per account, day and position, on `manual` rows. It does not stop a
  second feed row, a feed row beside a manual one, or two positions of one symbol.
- `raw_fetches.content_hash` is not unique. An import looks for its file first.
- The type of a referenced account: a loan's `secured_by_id` is a property, a
  target's account a brokerage, a budget line's account a category.
- One standing buy per captured lot (§8.5), and one live merge per split entry or
  bank row (§3.3).

#### Columns that need explaining

A table or column not named here means what it says, or is explained where its
owner is.

**`users`, `api_tokens`, `oauth_grants`**

- `users.oidc_issuer` is kept without a trailing slash. NULL with a subject is a
  link from before issuers were stored; the next sign-in fills it (§9.5).
  `password_hash` is NULL for a person who only uses SSO.
- `api_tokens.kind` is set by the server: only sign-in makes a `session`.
  `integration_id` stays the same when a token is replaced, so the audit log sees
  one integration. `authorization_enc` records the original grant: who, when, which
  scopes and the token it replaced. `grant_id` is the device a session belongs to,
  NULL for an API token.
- `oauth_grants.activated_at` is NULL while the row is only an authorization code
  waiting for its exchange, and `expires_at` is then the code's. Afterwards it
  slides with each refresh of a native device, and for a browser is the session's
  absolute end. `scopes` are the person's own, read again at each refresh.
  `code_hash` stays after the exchange, to recognise a code used twice.
- `refresh_family` is random and fixed for the grant's life. A refresh token is
  `purser_rt_<family>.<secret>`, and only the current secret's hash is stored
  (`refresh_hash`), so a known family with any other secret is reuse and revokes
  the grant.

**`encryption_canary`, `encryption_keys`, `app_settings`, `ledger_clock`**

- `encryption_canary.key_acknowledged_at` is when the administrator said the key
  was recorded.
- `encryption_keys.purpose` is `blind_index`, `content_hash` or `payee_ref`.
  Rotation wraps the same keys again, so every hash and every payee reference an
  agent remembers stays valid (decision 36). A reference is `py_` and the first ten
  base32 characters of a keyed hash of the payee's id.
- `app_settings` holds a setting in `value`, or a secret one in `value_enc`, never
  both. A JSON `null` in `value` is a stored "nothing"; no row means the
  environment decides. `purser/appsettings.py` lists the keys.
- `ledger_clock.env_timezone` is rewritten at every start and by `purser migrate`
  from `PURSER_TIMEZONE`. It mirrors deployment configuration, so it is not
  audited.

**`connections`, `raw_fetches`, `plaid_*`**

- `connections.credential_enc` is SimpleFIN's access URL or a Plaid access token,
  decrypted only by the provider at the moment of a call. It is NULL on a removed
  connection.
- `backfill_cursor` is the oldest day asked for so far, NULL until the first
  backfill (§7.1).
- `raw_fetches.content_hash` is over the plaintext, so it does not depend on the
  key. An uploaded file (`qif`, `csv`, `lot_csv`) is kept verbatim. Everything
  else is JSON with sorted keys: SimpleFIN's answer, the bundle of one Plaid sync's
  calls, what a reader took from a Quicken file, a capture's request. A feed's fetch
  is read through `envelope.load` (§7).
- `plaid_items.products` is what Purser asks for, `billed_products` what Plaid last
  said it bills. `accounts` is the last known list, which the duplicate check
  reads. `plaid_link_sessions.accounts` is a count: how many the person shared.

**`accounts`**

- `description` is written for the classifier and used on categories (§3.2).
- `holdings_source_changed_at` is NULL until the source first changes. A fetch
  taken before the change belongs to the period before it. `manual_period_open`
  says that a hand-tracked period still waits for the importer to end it (§8.1).
- `secured_by_id`, on a loan, is the property that secures it (§8.10). Deleting
  the asset clears it.
- When an account was last reconciled is not a column: it is read from
  `account_reconciliations` (§3.7).
- Other settings: §3.4 for the life of an account, §6.7 `statement_close_day`,
  §7.1 the `feed_*` settings and `drift_basis_override`, §7.3
  `feed_balance_is_cash`, §7.4 `balance_true_up`, §8.1 the kind, group and tax
  type, §8.5 `lot_method`.

**`payees`**

- `name_bidx` is the blind index of the normalized name. Payee identity is
  equality on it, so no plaintext name is needed. It is not unique.
- `merged_into_id` makes this payee an **alias** of another. A rename applied to
  history sets it instead of rewriting `transactions.payee_id`, which a posted row
  cannot change. Clearing the column undoes it. An alias always points at a
  surviving payee: a new one points at the payee its target resolves to, the
  aliases that pointed at the renamed payee move with it, and one that would make
  a cycle is refused. Payee memory, a rule's payee scope and split cards read the
  **alias group**: the surviving payee and the payees that point at it.

**`transactions`**

| Column | Meaning |
|---|---|
| `id` | this exact revision |
| `stable_id` | the public id that all revisions of a transaction share (§4.8) |
| `reverses_id` | the row this one corrects: a reversal names the original, a replacement names the reversal |
| `is_reversal` | says so even after a purge has cleared `reverses_id` |
| `superseded_by` | on a void row, the row that took its place |
| `reopened_from_id` | on an entry that an undone match reopened, the exact revision it continues |
| `description_enc` | the bank's or the file's words, never a person's note (§4.9) |
| `content_hash` | the bank line's identity (§7). A correction leaves it on the original, and the reversal and the replacement have none. It moves only when a new row becomes the bank line: a pending row's posted copy, or a bank row brought back by an unlink or a restore (§4.8) |
| `source_fetch_id` | the feed fetch that delivered the row. A file import leaves it NULL (§7) |
| `schedule_id`, `occurrence_date` | the schedule and the slot the row fills, whatever its own date. A person's skip keeps the slot filled; a change of the rule releases it (NULL) |
| `schedule_pinned_at` | when a person or an agent edited the occurrence. The schedule no longer changes or voids it |
| `entry_terms_enc` | the matching terms and lines captured at entry (§3.5) |
| `entered_on` | the day a manual transaction was first entered. Set only on the copy an undone match leaves, whose `created_at` must stay its real one because search finds new rows by it |
| `remind_on` | the day Needs attention lists a late row again (§5.23). Nothing else reads it |
| `split_account_id` | the split marker (§3.3) |
| `split_line_date` | the date a split's account lines count and match from, kept when a bank row of another date takes the split over |

**`postings`, `schedule_lines`**

- `takes_difference` marks the one category line that takes a difference in the
  bank's amount (§6.5). `schedule_lines.from_loan_terms` has the amount worked out
  at entry (§6.5).
- `schedule_lines.account_id` becomes NULL when that account is deleted; the line
  stays, and §6.5 says what is written instead.

**`transaction_voids`**

- A void is live while `restored_at` is NULL, and a restore keeps the record.
  `purser.voids` holds the one test that everything choosing rows uses (§4.6).
- `original_id` is the row taken out, `head_id` the zero row (NULL for a voided
  pending), `bank_row_id` the first row of that bank line.
- `content_hash` and `account_id` let a replay apply the void again after a purge
  has deleted the rows and cleared the three ids. `created_by` is NULL when a
  replay did.
- `starting_given_*` is what the void took out of the starting balance's two sums,
  and `starting_taken_*` what its restore put back; NULL is nothing (§7.5).
- `posted_id` closes a pending's void because the bank posted the charge under the
  same identity (§4.7).

**`historical_edits`, `cleared_marks`, `transaction_memos`**

- `historical_edits.id` is the caller's retry key. `result_enc` holds the answer a
  retry gets, which row became which, and the inverse operations an undo runs.
- `cleared_marks` has one row per side, because each account of a transfer is
  marked on its own. `marked_on` is the day of the mark. Unmarking deletes the row,
  as removing a memo does, and who did it is on the audit row. A mark whose row was
  purged does nothing.

**`merges`, `merge_entries`, `merge_rows`**

- A merge is live while `unmerged_at` is NULL. `automatic` says Purser settled a
  certain pair itself; `converted` marks one made from the earlier split model
  (§3.3). `unmerge_reason` is `unmerge` for a person's own act, and otherwise names
  what ended it. `purge:remade:<id>` names the merge a replay made in its place.
- `merge_entries.split_root` and `merge_rows.row_root` are the first rows of their
  correction chains, so a correction or a new split leaves the merge standing.
  `row_root` moves to a pending row's posted successor.
- `merge_rows.bank_key` is the row's bank identity, `h:<content hash>` or, without
  one, `r:<first row's id>`. A replay finds the rows by it.
- `prior_category_id`, `starting_posted` and `starting_pending` are what an unmerge
  gives back.

**`account_starting_balances`, `account_reconciliations`, `brokerage_true_ups`**

- `account_starting_balances.transaction_id` is the current entry, and NULL while
  the amount is zero and none was posted. `posted_before` and `pending_before` are
  the account's sums over all dates when it was set, `horizon` the earliest row it
  then held, and `amount` what the entry is now (§7.5).
- `account_reconciliations.target_balance` and `adjustment` are in ledger sign. An
  account and date can have any number of records (§3.7).
- The register labels a row a balance adjustment because `brokerage_true_ups` names
  it.

**`schedules`**

- `name_enc` is a derived label and `memo_enc` the text a person wrote (§6.1).
- `next_due` is a cache, NULL when the schedule is paused or ended.
- `payment_amount` and `later_estimate` both NULL mean that the estimate basis
  sizes every payment (§6.7).
- `difference_account_id` is the line that takes the difference under `line`, and
  the category of its own line under `category`. NULL under `line` leaves the
  choice to §6.5.

**`instance_certainty`, `slot_certainty`, `instance_statements`**

- The `original_*` columns are the estimate the slot first had.
  `original_backfilled` marks one captured after the fact. `original_window` says
  what history it was computed from.
- `amount_state` and `date_state` NULL mean the rule decides. A state always comes
  with its value and its source, and counts only while the occurrence still has
  that value.
- `amount_overridden` is true when a person changed the amount and false when they
  only gave evidence. NULL is an older row that does not say.
- A later revision of an occurrence (a correction, a restored void) has no evidence
  row: it reads the newest earlier revision's, which stays where it was written.
- `instance_certainty` keeps its slot even after the transaction gives the slot up,
  and several rows can name one slot.
- `slot_certainty.amount_value` is what the evidence was given against, never a
  value the forecast uses. `materialized_into` names the occurrence that took the
  evidence over, and is NULL while the evidence is live on the slot.
- `instance_statements.statement_balance` is as printed, the amount owed. `source`
  is who recorded it, `human` or `agent`. When an undone match reopens the
  occurrence, the whole record is copied to the new row, `minimum_due` included.

**`matches`**

- `variance` is the posted amount less the expected one.
- An undone match is `rejected`; the row stays.
- `auto_rule` is the amount option an occurrence's match passed when it was made on
  its own. NULL is a person, or a one-off entry's exact fit (§5.7, §5.8).
- `review_reason` is why it was only proposed (§5.7).
- `restore_expected_status` is `pending` for a match on a pending transfer, so an
  undo brings the entry back as pending.

**`suggestions`**

- `fingerprint` is what makes two suggestions the same, and how a rejection is
  remembered. It never holds readable text:

| Kind | The fingerprint names |
|---|---|
| `schedule` | the account and the other party: an account, a payee by its blind index, or, with neither, a hash of the pattern's name |
| `match` | the schedule's slot, or the one-off entry's id, with the bank row |
| `transfer_pair` | the first rows of both correction chains, in either order |
| `split` | the first row of the bank row's correction chain |
| `split_backing` | the split's first row, the line's account and amount, and the bank identities of the rows, so a purge and a replay keep it |
| `trade_rule` | the account, the text's blind index and the direction |
| `sign_change` | the account and one of the reported rows' identities |

- `transfer_link` is a kind that nothing files any more. Old decided rows remain.
- `source` says what filed it: detection, an agent, a new account, a mark, or
  `automatic` for an accepted card that records what Purser settled itself.
- `confidence` is NULL when nothing scored the suggestion.
- `subject_account_id` and `counterparty_account_id` are, on a transfer pair, the
  accounts the money left and reached.
- `result_entity_*` is what accepting made.

**`rules`**

This is the rules engine's data model. Its matching is also used by the category
overrides of a file import (§7.2).

- **Conditions.** Every condition is optional, NULL sets none, and a row must meet
  all that are set. They are structured and **never a regular expression**: they
  run on every imported row, where a bad pattern could stall each sync; a person
  and the audit log must be able to read why one matched; and a pattern written
  against the bank's bytes breaks when the text is normalized or a sign inverted.
- **Text** is compared normalized on both sides and only at word boundaries, so
  `ridge` does not match inside `bridge toll`. `prefix` starts at the first word and
  ends on a boundary.
- **Amounts and `direction`** are the user's sign, after `feed_invert`. On a
  `transfer_link` rule the amount is compared without its sign.
- **`effective_from`** leaves out rows dated before it.
- **Order.** Within a type, `priority` (the lower first), then creation; the first
  match wins. The most specific rule does not win, because then editing one field
  would silently change which rule applies, and "why this rule" would have no
  single answer. Transfer rules have no order (§5.16).
- **`state`.** Only an `active` rule runs, and `rules.load_active` is the one
  loader. A new rule is a `draft` unless its creator activates it. Deleting one
  archives it, so audit rows can still name it.

What each type carries, and nothing else:

| Type | Action | Limits |
|---|---|---|
| `categorize` | `category_id`: a category, or a real account, which means `[account]` (§3.3, §11.1). `equity.securities` only for named feed accounts (§8.4), and no other system account | `amount_exact` or a range, not both |
| `rename` | `payee_name_enc` | the same |
| `transfer_link` | `pair_account_a` and `pair_account_b`, which are its scope | only `amount_exact`, `effective_from`, `window_days` (0 to 14, NULL the household's), and either `payee_scope_id` or a payee prefix, never both |

- `applied_count` counts the times a rule fired: once per row it shaped in an
  import or a categorization pass, per run over history, and per link it made. A
  preview never counts, and an unlink takes nothing back.

**`ai_category_asks`**

- The row belongs to the transaction as it was asked. When the answer corrected a
  posted row, the replacement has no ask of its own.
- `provider` and `model` are those of the moment, `ledger_day` the day it counts
  against, and `counted` whether it counts toward the limit at all (§11.4).
- `suggested_path` is what the model chose, a category path or the word
  `transfer`. It is NULL with `confidence`, exactly when the outcome is
  `no_answer`. On a `dry_run`, `outcome` is what applying would have done.
- No payee, description or amount is stored, and a row is never updated.

**`holdings_snapshots`**

- `source` is `feed`, or `manual` for the projection of a position's events
  (§8.2). `price`, `price_as_of` and `in_transit` belong to manual rows:
  `in_transit` is a trade's cash that is not on the account yet, already inside
  `market_value`.
- `cost_basis` is the holding's total. `market_value` NULL is no price.
- `lot_id` is always NULL. Lots are an optional layer beside the snapshots (§8.5,
  decision 8).

**`positions`, `position_events`**

- `positions.opened_on` is the earliest event date, and a reversal never moves it
  later. A position that a capture opened starts at the capture's as-of day, and may
  have no event.
- `position_events.quantity` is the new count for `set_quantity`, the shares moved
  for a buy, a sale or a transfer out, the net shares for a vest, and 0 for a
  split. A vest's `price` is its fair market value a share. `cost_basis` belongs to
  `set_quantity` only.
- `transaction_id` is the trade's cash row; on a reversal, the row that undid it.
- `replaces_id` puts a corrected event in the place of the reversed one in the
  day's order. `in_lieu_of` names the split a cash-in-lieu sale belongs to.
  `links_lot_id` names the captured lot a buy is the purchase of. It is set at the
  insert, and reversing the buy releases it (§8.5).
- `origin` `import` is a Quicken history (§7.6).

**`share_movements`**

- These are the provider's statements, kept as evidence. They are not position
  events, which belong to accounts whose shares are entered in Purser.
- `occurred_on` is the order's date when stated, else `posted_on`, the provider's
  own. `quantity` is signed. `amount` has the ledger's sign and is as stated, and
  `fees` is never folded into it.
- `symbol` is spelled as the account's snapshots spell it: as the holding, when this
  fetch has one of that security, else the ticker, else the security's name, else
  the tagged `UNKNOWN` of §7.7. `security_ref` is the provider's id for the
  security. A reader keys on it, because the symbol can change.
- `cash_identity` is the content hash of the movement's cash row. The link is read
  through it and not stored as an id, so a cash row that lands later, or is purged
  and replayed, is still found.
- `cancels_ref` is the provider's id of the movement a cancellation names, found by
  hashing it into an `identity_hash` on the same account.

**`holdings_captures`, `lots`, `lot_dispositions`**

- `holdings_captures.request_hash` is over the exact request, so a retry is
  answered from `result_enc`. `content_hash` leaves out the as-of day, the time
  read, the note and the row order, so a later list with the same content is a
  `repeat_of` that only refreshes. `plan_hash` is the preview it was committed
  under. `symbols` leaves out the ones skipped for a conflict. A batch of events
  (kind `events`) is recorded as `partial`, with the last event's date as `as_of`.
- `lots.quantity` is the lot when it began to count. `basis_per_share`,
  `cost_basis` and `basis_source` are all set or all NULL.
- `lots.plan_bidx` is the identity a capture matches a lot by, and `plan_enc` the
  name shown. They are apart so that a person can rename a lot, and either may be
  NULL alone. `plan_set_by_person` stops a capture from replacing the name, here
  and on `awards`.
- `lot_dispositions.lot_id` NULL is shares that were in no lot, or a closed lot of
  its own that Purser never held. Shares in no lot have no cost, gain or term. The
  rows of a reversed event stay and count for nothing.
- Four columns belong to a broker's closed lot only: `acquired_on`, `occurrence`
  (which of several identical sales it is), `wash_sale_adjustment` (shown, never
  applied) and `voided_at`.

**`award_vests`**

- `award_vests.quantity` is the units scheduled, and the `vested_*` columns are
  what happened. `vest_event_id` is NULL when the vest linked a lot that was
  already held, or when every unit was withheld.

**`security_settings`, `security_mixes`, `target_mixes`**

- `security_settings.price_by_hand` is what the API calls `skip_providers`.
- Changing `kind` also deletes the symbol's `price_answered` rows for every
  provider, so the dates are asked again of the new type's one. A changed alias
  deletes that provider's row only.
- `security_mixes.symbol` follows its own rule, not the ticker format (§8.8).
- `target_mixes` with neither an account nor a group is the target for all
  investment accounts.

**`asset_value_changes`, `loan_terms`**

- `asset_value_changes` has a row for every change recorded as an amount. The
  change itself is the transaction. `reference` is the caller's retry key, at most
  100 characters from a set with no spaces, so words go in the encrypted note.
- `loan_terms.adjustable` NULL is a fixed-rate loan. §8.11 says what the other terms
  mean when they are not given.

**`budgets`, `budget_lines`**

- A budget has no currency: its amounts are the ledger's.
- `budget_lines.amount` NULL ends the line from `effective_from` on.
  `month_amounts` has twelve elements, January first, and an empty one falls back
  to `amount`. A write with an `effective_from` that exists updates that version;
  any other date adds one.

**`agent_requests`, `agent_request_claims`, `agent_request_entries`**

- `anchors` has kinds and ids and `view` only the route, in plain form so they can
  be indexed. Labels, filters and facts are in `anchor_context_enc`.
- The encrypted fields are opened one at a time, so one that does not decrypt
  fails that field and not the whole queue.
- `lease_until` is when the claim lapses. `agent_request_claims.ended_by` is
  `answer`, `release` or `lapse`. `seq` orders a thread's entries.

**`events`**

- `payload_enc` is what happened as it was recorded. `dedup_key` is the plain
  identity that lets an event be emitted once; it is NULL for a type that needs
  none.
- `transaction_refs` keeps the public ids the event names and its part in a
  correction, so it can be replayed after a purge has deleted the rows.

**`webhook_subscriptions`, `event_subscriptions`, `webhook_deliveries`**

- `cursor_at` and `cursor_id` are the position in `events`. An admin webhook that
  is not judged before queueing (§10.7) uses the time alone, with a zero id.
- `watching_since` is when a webhook was made or last turned back on.
  `event_type_starts` is when a type an edit added begins; `*` stands for every
  type not named, and null for no limit.
- Webhook secrets, filters and header values are opened by the code and not by the
  ORM, so one that does not decrypt never stops the row from loading.
- `event_subscriptions.handle` is derived from the token, the URL, the event name
  and the arguments, so subscribing again finds the same row. It gives no access.
  `origin` is plain so it can be checked against the allowed list. `callback_key`
  is the token and URL whose verification is remembered. `token_hash` is the
  access token the subscription was made or last renewed with, and delivery ends
  when its token is another.
- `end_reason` `retired` means the event type left the catalog or the arguments no
  longer fit; `faulted`, that the row could not be read for 24 hours;
  `token_rotated`, that a device's access token was refreshed. `last_error` is a
  category, never the receiver's words, and `internal_error` is Purser's own fault.
- `unreadable_since`, on a subscription or a delivery, is when it first could not
  be read (§10.6). On a delivery that was passed over it stays, which tells a
  skipped event from a refused one, and `skipped_at` is when it was passed.
- A replay to an agent rewrites the delivery row the event already has, unless that
  row is still pending: it starts over with a new `created_at` and no attempts, and
  `unreadable_since` and `skipped_at` are cleared. A replay queued with
  `match_pending` rewrites only a `failed` row, so the record of a real delivery
  stays.
- `webhook_deliveries.match_pending` marks a delivery queued before its filters
  could be applied. When the event does not match after all, an agent's row is
  closed as failed and unsent, and an administrator's is deleted.

**`audit_log`, `audit_receipts`**

- `kind` is `read` or `write` for a call, with its detail, and `change` for one
  entity before and after. `request_id` ties them together.
- `seq` is the order rows were written in. `at` cannot give it, because it is the
  start of the writing transaction. It is NULL on older rows, so order with
  `audit.latest_first`.
- `replacement_id` is the row a change made, in plain form, so that a category's
  source can be looked up by it.
- `disclosed`, `data_types`, `account_ids`, `privacy_requested` and `identifiable`
  hold names and ids only, never values, and are plain so the log can be filtered.
  `data_types` and `account_ids` are on call and change rows. The other three
  describe calls, a signed-in person's REST calls included, and `disclosed` only
  MCP calls.
- No constraint lists the values of three columns. `channel`: `rest`, `mcp`,
  `resource`, `websocket` or `system`. `outcome`: `shared`, `empty`, `denied`,
  `failed`, or `changed` on a change row. `actor_kind`: `api`, `session` or
  `system`.
- A change row has the `channel` `system` when Purser itself made the change, and
  NULL when a token did: the call row with the same `request_id` has the channel.
- `detail_enc` holds who acted, with the scopes of that moment, and on a call row
  the inventory of what was returned, without the values (§9.9).
- A receipt is a second row, so no evidence of a call is ever rewritten.

#### Read views: the public reporting contract

The `readmodel` schema is for Grafana and anything else that reads the database
directly. It is a **public contract**: a view keeps its columns and their meaning
while the tables behind it change, tests pin the columns, and a view may gain a
column but never lose one. A change that would break a reader makes a new version
under a new name, which is why `v2_transactions_flat` stands beside `v1_` views.

**Access.** The role `purser_read` may use this schema, select from its views and
call `readmodel.ledger_today()`. It has no grant on any table. It is created
without a login, and the operator enables one.

**Rules for every view:**

- **No encrypted column is exposed.** SQL cannot decrypt, so
  `v2_transactions_flat` has no payee and no description.
- **Today is the household's day** (§2.3). `readmodel.ledger_today()` reads the
  runtime time zone, else `ledger_clock`, else UTC, never the zone of the reading
  session. It runs with its owner's rights, so the role needs no access to the
  settings.
- **A split reports its own leg**, without a category, and is never a transfer.
- **Spending leaves out balance adjustments** (§3.2). The flat view lists their
  rows, each on its date.
- Void and expected rows are left out, except that the forecast reads expected
  rows. Closed and hidden accounts are not left out.
- Only `v1_net_worth_daily` says a currency.

| View | A row is |
|---|---|
| `v2_transactions_flat` | one current pending or posted transaction |
| `v1_spending_by_category_month` | one expense category in one month |
| `v1_net_worth_daily` | one stored day of net worth |
| `v1_forecast_daily` | one real account on one day, from today to 60 days ahead |
| `v1_holdings_latest` | the newest snapshot of one symbol on one account |
| `v1_budget_month` | one budget's amount for one category in one month |

**`v2_transactions_flat`**

- A correction chain shows as its current row, so a voided posted row reads as
  `0.0000`.
- `category_path` is NULL for a transfer, a split, and any row with more than one
  category leg. A row on a system account shows that account's path.
- `is_transfer` is true for exactly two real legs and no category leg. The amount
  and the account are then those of the side the money left.

**`v1_spending_by_category_month`**

- The total is the sum of the category's own postings, pending and posted, by the
  transaction's date. Spending is positive and a refund lowers it. A parent does
  not include its children: use the path for that.
- `transaction_count` counts ledger rows, so a corrected transaction counts its
  original and its reversal too. Their amounts cancel in the total.

**`v1_net_worth_daily`** is the stored table (§8.12). Purser's own reads compute a
day live while a change waits to be stored, and this view cannot, so it can be
behind until the consumer has run (§3.5).

**`v1_forecast_daily`**

- It is each account's postings of every date, plus its expected rows as their day
  comes. An overdue expected row counts from today.
- It is simpler than the app's forecast (§6.10). It knows only occurrences that
  have a row, adds no holdings, and does not leave out an entry whose proposed bank
  row already counts.

**`v1_holdings_latest`**

- The newest snapshot is the newest dated today or earlier, so rows written ahead
  for cash that lands later are not the latest yet.
- It is taken for each symbol by itself, so a symbol that has left the account's
  newest set still shows its last row. Compare `as_of`.
- A feed row with shares and a value of 0 or none is worth its shares times the
  stored close in effect on its date, as in the app (§8.3). It is NULL without a
  close, or when the value does not fit the column.
- The cost basis is the stored one, not the lots' (§8.5).

**`v1_budget_month`**

- The amount is the one §3.8 gives the month. A monthly version gives its amount,
  or that month's own. A yearly one gives its amount times the month's share of the
  year's days, rounded half to even to four places.
- A month in which nothing is in effect has no row.
- Months run from January of the budget's first year to December of the year after
  this one, or of the budget's first year when that is later.
- Archived budgets are listed too; filter on `is_active` for the one in use.
- It holds targets only. Join it to the spending view on the month, with the
  spending path at or below the budget's path. That join knows nothing of coverage
  or carve-outs (§3.8), so its figures can differ from the budget report, which is
  the authority.

A test compares this view with the Python arithmetic, so the two change together.

### 3.2 Categories and system accounts

#### A category is an account

There is no categories table. A category is an `accounts` row with
`is_virtual = true`, a `type` of `category_expense` or `category_income`, a
`parent_id` and an `ltree` `path`. A spending rollup is one indexed subtree query
(`path <@ 'expenses.dining'`). The flat API names categories by path; the posting
graph treats them as accounts.

#### Paths

Every path a caller supplies (a new account's, a "path or id" reference, the
inside of a bracket, a subtree filter) is checked by `core.ledger.validate_path`
before any SQL casts it:

- one or more labels joined by single dots, at most 65,535 labels, never empty (an
  empty subtree filter would match everything);
- each label 1 to 1,000 letters, digits, `_` or `-`.

A violation is a 422 naming the segment. Beyond ASCII, `ltree` follows the
database's locale, so text the validator accepts can still be refused there. That
refusal also answers as a 422 (a tool error over MCP), as a backstop only. Any
other unexpected database error answers with the server's one-line reason over
MCP, never the statement, its parameters or the row, and as a 500 with no detail
over REST.

#### The shipped set

The set of categories is curated and finite. The AI classifier (§11.1) is
constrained to it, and neither the classifier nor an MCP tool ever adds to it.

- Purser ships 102 categories (`purser/core/categories.py`), with a structure
  adapted from the Plaid Personal Finance Categories taxonomy. Its transfer and
  tracked-loan-payment groups are left out on purpose: those are transfers here.
- The set is seeded once, skipping paths that exist, so an install keeps its own
  tree and a default a person deleted never comes back. A category added to the
  shipped set later is seeded by its own migration, that path alone, once, and
  only under a parent that exists (`categoryseed.seed_categories`).
- Every category carries a one-line `description`, in Purser's own words and not
  Plaid's, written for the classifier and shown to people.
- People add, rename and re-describe categories; `POST /categories` is a
  write-scoped REST route with no MCP tool. A file import creates the categories
  its mapping names (§7.2, §7.6), and a close creates a missing adjustment
  category (§3.4).
- A category's path never changes and it never moves, because schedule templates
  store category paths. A real account can move (§3.4).
- A category can be deleted only while unused. The service refuses, naming the
  reason, when it has a child category, a posting, a schedule that uses it as its
  category, a line in any budget at any version (the refusal names the budgets),
  or a rule that puts rows in it (the refusal names the rules). A deleted rule does
  not count: its row is kept as `archived` for the audit log, and the delete clears
  its category, audited on the rule. Such a rule cannot be restored; a new one is
  made instead (decision 443).

#### System accounts

A virtual account of a system type (only `equity`) balances Purser's own entries.
There are five, each seeded by a migration and created again, audited, if missing:

| Path | The other side of | Who writes there |
|---|---|---|
| `equity.securities` | a securities trade's cash | the holdings service, a row marked as a trade, the balance true-up, a feed that states its trades, the Quicken investment import (§7.6); §8.4 lists them |
| `equity.revaluation` | a change in a hand-valued asset's value or a loan's balance | a recorded value change, a reconcile (§3.7), a feed's reported balance (§8.10, §8.11), the close of such an account (§3.4) |
| `equity.capital` | money put into a hand-valued asset that no tracked account paid | only a value change of kind `capital` (§8.10) |
| `equity.opening_balances` | an account's starting balance | the starting-balance service (§7.5), and the opening balances a file import (§7.2) or the Quicken investment import (§7.6) reads |
| `equity.split_clearing` | a settled split entry's money, between the split's date and its bank row's | merges, and split writes that carry a merged line (§3.3) |

A system account is virtual like a category: outside the running balances and the
transfer shapes, and outside net worth, except `equity.split_clearing`, which net
worth counts. It is not a category (decision 103):

- Category listings, on every surface, leave it out. It cannot be renamed,
  deleted, edited or moved.
- Everything that lets someone choose a category refuses it: the flat form, split
  lines, a split payment's remainder, category edits, a close adjustment, budget
  lines, rules, schedules, the classifier and payee memory. The one way to put a
  row on `equity.securities` by choice is the securities-trade mark on a
  feed-holdings brokerage account, by a person, an agent or a rule (§8.4). It is
  never named as a category path.
- The whole `equity` subtree is the system's. No category or account is created
  there and no account moves there.
- Reports that select by path read category types only, so trade cash is never
  spending or income whatever subtree a caller names.

The register labels such a row by what it is, and §8.4 says when a row on
`equity.securities` is read-only.

#### Balance adjustments

`expenses.reconciliation_adjustments` is the one category for corrections of a
balance. It is an ordinary expense category, which a person may choose and whose
rows are edited like any other, but it corrects the record of a balance, so it is
**never spending or income** (decision 182). These put a line there, and nothing
else does:

- a reconcile, for its difference (§3.7);
- a file import, for lines its request names balance-only (§7.2, §7.6): a loan's
  first balance and payoff, a reconcile plug, a cash plug;
- a loan's feed row that pays the debt down, when no rule or payee memory names
  its category (decision 403, §8.11);
- a person or an agent, a rule of theirs included.

The rule for reports:

- Every report of spending or income leaves its subtree out unless the caller
  names that subtree. That covers the spending summary and baseline, category
  rollups, budgets and the spending read view.
- It is not dropped silently: the spending summary, a rollup and a budget view
  each state the balance adjustments beside their totals. A budget line on it is
  refused.
- Its rows keep their dates, so balances are unaffected.
- Payee memory never learns it and the AI categorizer is never offered it. Either
  would send a payee's next ordinary row out of spending without anyone being
  asked.

An imported line there is never flagged for review; a reconcile's adjustment is
(§3.7).

### 3.3 Hybrid ledger

API and MCP clients submit a flat row; the server stores balanced postings. This
subsection covers what a flat row expands to, transfers, split loan payments,
split transactions, and the merges that settle a split's account lines.

#### The flat form

```json
{ "account": "card", "date": "2026-07-01", "amount": "-14.00",
  "payee": "Corner Bistro", "category": "expenses.dining" }
```

The server expands this to a balanced pair (`card −14.00`,
`expenses.dining +14.00`). A transfer is one transaction with two real legs; a
split loan payment adds exactly one category leg. (A *real leg* is a posting on a
real account, a *category leg* one on a category.) Reads return the flat view;
postings are available on request.

#### Bracket transfers

In the flat view a transfer's category is the other real account in brackets, as
in Quicken: `[assets.savings]`. Setting `category` to `[<account path or id>]` on
an update converts the row into a transfer to that account. In order, it:

1. joins an existing transfer with a matching side that no bank row backs;
2. else links with a live one-sided counterpart on the target account (§5.11);
3. else converts in place: a pending row's category leg is re-pointed, a posted
   row becomes a reversal and a transfer-shaped replacement.

A plain category on a transfer converts it back, and `account` names the side that
keeps the row. A conversion is its own operation: no other field changes in the
same call. A transfer that carries linked bank rows must be unlinked first. A
transfer is not re-pointed to a third account in one step: convert it back, then
convert again.

#### Editing a transfer

| Transfer | Amount | Date |
|---|---|---|
| Expected or pending, no linked bank rows | edited in place; both legs move | edited in place |
| Expected or pending, with linked bank rows, or a split loan payment | refused, because the bank rows are the amounts: unlink first | edited in place |
| Posted, made by hand, no bank row behind either side | the reviewed edit (§4.5) | the same |
| Posted, with linked bank rows | refused as a plain edit: unlink, or use the reviewed edit, which names the link it releases and needs consent | the same |
| Posted, a bank row that was converted to a transfer | refused: convert it back to a category | the same |

- An amount is the leg of the side that `account` names; the other leg takes its
  negation, so the row stays zero-sum by construction. A planned schedule
  occurrence defaults to its schedule's account; any other transfer must name a
  side.
- The direction is fixed: a sign that would reverse the transfer is refused,
  quoting the leg.
- A posted transfer's payee can be changed by a plain update, as a correction that
  keeps both legs.

**A hand-made transfer** was made by a person or an agent, or entered from a
schedule, has the PLAIN shape below and has no bank row or converted bank row
behind either side. Its amount, date and payee are edited from either account's
register, and both legs always move together, since editing one side alone would
leave the accounts disagreeing (decision 230). Once posted, the reviewed
correction writes the reversal and a replacement between the same two accounts,
which is again a hand-made transfer. Reads say which rows these are
(`TransactionOut.transfer_editable`), so a client does not infer it.

#### Split loan payments

A loan payment's two bank legs do not cancel. Checking shows the whole cash
outflow, the loan shows only the principal it was paid down by, and the difference
is interest or fees. It is one transaction with exactly three postings (decision
62):

- the paying account's exact bank amount;
- the loan account's exact bank amount;
- one balancing posting of `−(cash + principal)` to `remainder_category`, an
  expense category and never an uncategorized placeholder. It is zero-sum by
  construction, because the remainder is the negated sum of the two bank legs.

The whole payment is never posted to the loan with an offsetting interest entry:
that would put a number on the loan its bank never reported, and the loan's
register would stop mirroring its bank rows.

- **Bounds**: `0 < principal < |cash|`. Equal legs are an ordinary transfer, for
  which `remainder_category` is refused. A principal at or above the cash would
  book negative interest. A violation is a 422 naming the bound.
- **Explicit only.** A person or an agent confirms one, with write scope, by
  confirming the transfer with a `remainder_category`. No rule, automatic link,
  bracket conversion or classifier makes one.
- Unlinking restores both bank rows exactly (§5.11), and an account purge unlinks
  first. It cannot be recategorized or re-pointed: unlink it and confirm again.
- A loan-payment schedule's occurrence matches it through the cash leg.

#### What counts as a transfer

A row is a transfer exactly when it has no split marker and its postings form a
shape Purser creates:

- **PLAIN**: two real legs on different accounts that cancel.
- **SPLIT**: the three postings of a split loan payment.

Touching two real accounts is not the test, and neither is the shape alone: a
split with one category line and one `[Account]` line has exactly the SPLIT shape,
so the marker is read first. One classifier (`core.transfer_shape`) serves the
flat view, MCP, unlink, conversions, the purge and the matcher. Confirming a
transfer refuses a split on either side, after resolving corrections to their
current rows.

#### Split transactions

A split spreads one bank amount over two or more **lines**, for example a
paycheck's gross pay, taxes, benefits and the part that goes to a 401(k) (decision
118). Each line is a category (an uncategorized placeholder included, a system
account never) or another open real account, written `[Account]`, never the
split's own.

- The lines sum exactly to the row's amount, in the flat form's sign. The row's
  own real leg keeps the bank's amount and each line books its negation, so the
  postings are zero-sum by construction. No line is zero.
- **The split marker** is `transactions.split_account_id`, the split's own
  account. It makes the row a split and names its own leg, which an `[Account]`
  leg can exceed. Every classifier reads it first. A reversal carries it too.
- The matcher sees a split only through its own leg: a net-pay schedule can match
  there, an expected row on a line's account cannot.
- One request takes at most 50 lines, memos of at most 500 characters and 50
  backing rows, on every surface, because each line and each row costs a lookup or
  a lock.
- At most one category line may be marked to take a later difference in the bank
  amount (§6.5 owns the difference rule).

**Who writes one.** A person or an agent, with write scope. Purser writes a split
on its own only from lines a person or an agent already chose: a schedule's lines
are written when an occurrence is entered (decision 308), are applied to the bank
row that a planned occurrence matches (§6.5), and a split follows its pending row
or entry onto the bank row that replaces it (§5.9, §7.1).

**What a write does.**

| Row | Result |
|---|---|
| Posted | a reversal and a replacement. The bank's identity stays on the original, so importing again adds nothing. |
| Pending, manual or from the bank | changed in place. A bank pending's split carries on only when Purser links the posted row to it. |
| Expected, transfer, trade cash, value change or a merge's record row | refused, naming what to do |
| On a closed account, or with a line to one | allowed only as a correction of a posted row (§3.4) |

- Removing a split returns the row to one category: the one given, else the
  uncategorized placeholder for its sign.
- A line's `backing_ids` names bank rows that settle it: the line and those rows
  are merged after the split is written.
- A flat edit of a split's amount or category is refused, naming the split path.
- The categorize pass, the classifier, a rule's apply-history and the transfer
  pool leave splits alone.
- Spending reports count each category line under its own category. An `[Account]`
  line is money moved, never spending.
- A split has no single category. Seen from a named real account, a split's amount
  is the net of its postings there, a real zero included, and search reads the
  same net. With no account named it shows its own leg.
- A QIF file's `S[X]` lines are imported as transfers instead (§7.2). One row with
  a real leg per account was rejected there: it would need an import identity and
  a cutoff for each account inside one transaction.

#### Split entries and merges

An `[Account]` line is a **split entry**. It counts in that account's balance and
in net worth from the split's date, and the account's own bank row later settles
it. It is not a manual transaction, and the matcher's rules for those do not apply
to it. An entry keeps the date it was entered with when a bank row takes the split
over on another date.

A **merge** settles one or more entries with one or more bank rows of the same
account whose total is **exactly** the same (decision 185). A rounding difference
stays an explicit line on the split.

- Each settled entry's leg moves from the account to `equity.split_clearing`, and
  each bank row's category leg moves there too. A posted row is corrected; a
  pending one changes in place.
- The account's postings are then the bank's rows on the bank's dates. The rows
  are the **record** and list what they cover; the settled entries leave that
  register. A merge of several rows shows on its latest row's date.
- The split's own account, its income and its spending never move, and reads still
  show a settled leg as its `[Account]` line.
- Clearing holds the money between the two dates and nets to zero once both have
  passed. Net worth counts it, so history never dips.
- A record row has a system leg, so the matcher, the transfer pool, rules and
  schedule detection leave it alone. A merged split is still a split.

Folding the bank row into the split was rejected: one contribution covering two
paychecks counted twice, and the bank's dates were lost.

**Which rows can settle an entry**: a live, single bank or imported row on the
account, pending or posted, with one category, whose leg is not zero. It must not
be a transfer, a split, trade cash, voided, corrected, already a record, or
matched to a scheduled or manual entry (unmatch it first). Such a row is an
**unconfirmed row**. A merge names at most 50 entries and 50 rows on one open
account, and is refused where Purser cannot tell how much of an entry the starting
balance already counted.

**Starting balances follow.** A split write, a removal, a merge and an unmerge
each let the starting balance of every account they touch adjust at once (§7.5).
An entry dated before that starting balance is history it already counts, and the
register says so.

**Concurrent writers.** An automatic pass never waits for a split, row or card a
person holds; it leaves it for the next pass. A person's merge and a sync cannot
deadlock, although a sync holds its accounts for the whole fetch.

#### One row for one entry

A bank row for one entry is an ordinary match (decision 186). While the household
option `auto_match` is `when_certain`, Purser settles a certain pair on its own;
under `recommend` it settles nothing and every pair is a card. The step runs in
each sync, after the rows are imported and before transfers are linked, balances
compared and the true-up made, and first in the daily matching job. It looks at
entries of the last **45 days**, so a first pass over a long history settles
nothing old.

First come pairs that an active `transfer_link` rule covers (decision 241): the
rule names both accounts, its tests hold, and the pair is the only exact fit of
both sides inside the rule's window. Then come the certain pairs:

- the row is exactly the entry's leg and dated from **7 days before to 14 days
  after** the split;
- no other entry could take the row, except entries interchangeable with this one
  (one account, one amount, one payer's alias group). Among those the oldest entry
  takes the earliest row, which is balance-neutral;
- there are no more exact rows than entries.

Either kind also needs all of these:

- the row is posted;
- no other live, unsplit row from the payer on the split's own account is as near
  to it in date as the split;
- the transfer planner finds no counterpart for it;
- nobody rejected or took back the pair, under any bank identity the row has had,
  its earlier pending included.

An automatic settlement is recorded as an accepted `split_backing` card, listed
under Done for you with Undo. For 7 days it is checked again: if a transfer
counterpart has arrived, Purser takes the settlement back, re-opens the card and
never settles that pair on its own again.

Everything less certain is a card (§6.9): one for each entry and exact row, or,
for an entry with no exact row, for a whole same-day set of rows from one fetch
that sums exactly (a feed that sends one row per fund). Accepting it merges them,
and a merge a person makes of exactly what an open card offers accepts that card.
Activating a transfer rule also settles the entries it covers, whatever
`auto_match` says, because the person confirmed their number.

#### Several entries for one row

One bank row can cover several paychecks. Purser never merges that on its own and
never offers it as a card: regular contributions repeat one figure, so only a
person or an agent can say which checks a row covers (decision 227). A person
merges any set by hand, with a dry run first. Needs attention (§10.4) lists only a
**supported combination**:

- one unconfirmed row that no open one-to-one card offers;
- two or more waiting entries of that account, none of them offered by a card,
  each in the row's direction and with the row inside its 7-before to 14-after
  window;
- legs that sum exactly to the row's.

When several sets fit, the choice is fixed: the fewest distinct splits, then the
smallest total of days from the row, then the lowest ids. The search is bounded to
the 12 nearest entries a row and 8 entries a combination. Each row is read on its
own, so an entry can stand in two combinations until one is merged. A combination
carries its evidence, which is exactly what the merge takes. The register lists
every waiting entry and unconfirmed row, for a merge chosen by hand.

#### Waiting entries

An entry **waits** when all of these hold. The register, the merge list, the
account's reconciliation and the sync all read this one set.

- A person or an agent made or edited its split, a split of a file-imported row
  included, or a schedule entered it. A split that is only as a file imported it
  does not wait.
- Its account is open and connected to a feed, and is not a loan or a property.
- It is dated on or after the account's coverage: the later of the starting
  balance's horizon and `feed_start`, else the earliest day the feed has reached.
- Nothing settled or kept it.

| Entry's state | Effect |
|---|---|
| Waiting | The brokerage true-up holds its leg back when dated on or before its balance date (§7.4). The drift check names it (§7.3). |
| Kept | No longer waits; the true-up may correct it. |
| Before coverage | Counted by the starting balance, or older than the feed reaches. |
| Account with no feed | Simply its transaction. A file import's row still settles it. |
| Loan or property with a feed | Never waits: the account follows its lender's figure (decision 406, §8.11). A lender's row of exactly its amount still settles it. |

The register marks a split "no matching row yet" once a waiting entry of it is
more than 7 days old.

**No counterpart.** A waiting entry dated more than 14 days before today, whose
window has therefore closed, and which no unconfirmed row fits, alone, in a
combination or by an open card, is historical with no counterpart (decision 228).
It never appears in Needs attention; the register lists it in the account's
reconciliation with Keep. It is computed on each read, so a fitting row that
arrives later clears it. How long an entry has waited is never itself a reason to
list it.

#### Keep

Keep says "the feed won't send this row". It records a merge of kind `kept`,
changes no balance and ends the wait. When the entries' lines book to several
accounts, `account` must name the one whose lines are kept (decision 408). Unmerge
takes a Keep back.

#### Unmerge

Unmerge is exact:

- each split's legs go back to the account, and the entries wait again;
- each row gets back the category it had, or the uncategorized placeholder for its
  sign when that category is gone;
- the starting balance gets back exactly what the merge took out of it.

The record stays on file with the reason. A person's unmerge of a one-to-one
settlement is remembered as a rejection, so Purser never settles that pair again.

While a merge of bank rows stands, these are refused with Unmerge named: removing
its split, voiding its split or a record row, splitting a record row, and changing
a record row's amount, date or category. Changing the split's lines:

- on a pending split, refused, except that the same lines sent with other
  `backing_ids` replace a merge of that one entry;
- on a posted split, allowed when every settled or kept line keeps its account and
  amount, and the merge stays. Any other change needs an unmerge first, or the
  reviewed edit of §4.5, which unmerges with consent.

A Keep ends when its split is removed or, on a pending split, when the split's
lines change. A merge never refuses a reconciliation.

An account purge unmerges first. A feed purge unmerges the merges whose rows it
deletes, and the replay makes them again by the rows' bank identities when all of
them return. The retired-rows purge refuses a set that a live merge holds.

#### Pending record rows

A pending row can be a record. When the bank posts it at the same amount, the
merge moves to the posted row. When it posts for another amount or disappears, the
merge is undone, the entries wait again and Needs attention says so for 7 days.
This runs in every sync, after pending rows are reconciled.

#### Leftovers from the earlier split model

- At every start, before serving, Purser converts any split line whose bank rows
  were voided into the split under the earlier model into a merge, with balances,
  income and spending unchanged. A line it cannot convert (a closed account,
  changed backing) is marked Kept and stays as it is (decision 221).
  `purser merges preflight` reports beforehand what will convert. The conversion's
  removal is tracked in #1150.
- A one-to-one settlement still emits `transaction.split_backing_added` and
  `transaction.split_backing_removed` beside `merge.created` and `merge.removed`,
  and the true-up still writes `held_for_split_cards` and `split_cards` beside
  `held_for_split_entries` and `split_entries` (§7.4). New consumers use the merge
  names.
- The migration that added merges refuses a downgrade while any merge of bank rows
  stands; restore the backup made before the upgrade instead.

### 3.4 Account lifecycle

These settings and operations apply to real accounts only; the database refuses
lifecycle marks on a category. `hidden_at`, `closed_at` and `favorite_at` are
nullable timestamps. Every change needs write scope and is audited with before and
after.

#### Settings

| Setting | Applies to | Rule |
|---|---|---|
| Name, description | every account | Display text, but the name is also matching input: transfer linking (§5.11) and detection for a new card or loan (§6.8) look for it in bank text, so a rename changes which rows signal a transfer. |
| Floor (`min_balance`) | `checking`, `savings`, `cash` | The threshold of the nightly shortfall scan (§6.10). Any sign, in ledger sign. It governs warnings only; clearing it takes the account out of the scan. |
| `type` | `checking`, `savings`, `cash` | Changes among those three only. They behave alike wherever a type is read, so nothing in the ledger moves. Other accounts keep the type they were created or mapped with. |
| `credit_limit` | credit cards | Positive, in the card's currency. The available credit the bank reports is a separate figure. |
| Favorite (`favorite_at`) | every account, hidden or closed too | Display only and household-wide. Clients list a group's favorites first; `GET /accounts` keeps its order. |
| Hidden (`hidden_at`) | every account | Display only. It drops the account from the default `GET /accounts` listing (`include_hidden` shows it) and nothing else: the account still syncs, categorizes, counts in net worth and can be a transfer target. |

Other sections own their settings: statement close day (§6.7), asset, loan and
investment details (§8.1, §8.10, §8.11), the balance true-up (§7.4) and feed cost
basis (§7.1). Clearing a setting takes an explicit null over REST and an empty
string over MCP; leaving it out changes nothing.

MCP `update_account` sets these but **never `path`**, and refuses a category.
Outside integrations map accounts by path, so a move stays a deliberate REST or
interface act and never a side effect of an agent's rename.

#### Move

A move gives the account a new path and takes its whole subtree along (decision
72). Descendants keep their relative paths, and the account's `parent_id` becomes
the account at the new parent path, if there is one. Refused:

| Case | Answer |
|---|---|
| malformed path (§3.2); under itself; a category, or a subtree holding one; into `equity` | 422 |
| under a category root, the first label of any category's path: category rollups there would count the account's postings | 422 |
| an account outside the subtree at the new path or beneath it | 409, so a move never adopts another account as a child |

A real account's root carries no meaning: net worth classifies an account by the
sign of its value and behaviour keys off `type`, so `assets` to `liabilities` is a
relabel. Everything stored refers to accounts by id, so history and balances
follow and nothing is marked for recomputation. The one exception is an open
suggestion's draft, which names accounts by path and is re-pointed in the same
transaction. Decided suggestions, events and audit rows keep the path they were
written with.

#### Close and reopen

Closing ends new bookings. In order, a close:

1. refuses when an active schedule or a live pending transaction is on the
   account;
2. voids its expected rows;
3. brings a nonzero balance to zero, before the account becomes read-only:
   - a hand-valued asset or a loan takes a value change against
     `equity.revaluation` and no category (decision 116);
   - any other account takes one ordinary posted transaction to the
     `adjustment_category` the caller names (created if the path is missing).
     There is no default, and without one the close is refused;
4. checks that the balance is exactly zero;
5. unmaps the account from its feed (§7.1).

**A past date.** A close can be as of a past day (decision 168): `closed_at` is
noon of that day in the household zone, never later than now, and the closing
adjustment is dated that day, so nothing is dated after the close. It is refused
in the future and before the account's last pending or posted transaction. Without
a date it is now.

**Read-only.** One write path enforces it for every new posting (in-place edits,
corrections, transfers, imports and status changes included), with a database
trigger behind it. Automatic passes skip closed accounts, so no job fails on one.
The exception is a person's or an agent's explicit edit of posted history (§4.4,
§4.5), which may write the correction pairs and restored rows it needs there. The
close date and the closing adjustment stand, so such an edit can leave a balance
on the closed account.

**Net worth.** From the close date the account's holdings no longer count and its
postings are zero. Every day before stays as it was (§8.12).

**Reopening** clears `closed_at`. The account accepts writes again and can be
mapped to a feed again.

#### Deleting a duplicate account

This is not a lifecycle state and not an API route. It is a guarded admin command
(`purser admin delete-account`, decision 34), because a hard delete frees content
hashes for import again, which a void never does. It also deletes the account's
reconciliations and every suggestion that names the account.

### 3.5 Derived balance tables

`account_running_balances` and `balance_watermark` hold derived data. They are
never authoritative and can be rebuilt from postings at any time. They are
separate tables because a posted row is immutable (§4.1), so a balance column on
it could not be updated.

#### What counts

Pending and posted rows count; expected ones do not. A due manual transaction and
an entered occurrence are ordinary pending rows, so their postings count on every
account they touch, including each `[Account]` line of a split. A brokerage
true-up (§7.4) and a lender's value change (§8.11) leave a pending manual
transaction or due bill out of their comparison, because its bank row will settle
it. Trade cash stays in that comparison when the feed leaves out trade proceeds.

An entered occurrence keeps its `schedule_id` and `occurrence_date`, so its slot
stays occupied, and `entry_terms_enc`, an encrypted copy of the matching terms and
split template as they were at entry. Corrections, undo, restoring a void and
unlinking a transfer carry them along. §6.4 owns when an occurrence is entered.

#### Running balances

`account_running_balances` holds, for each real account and each current pending
or posted row with a posting on it, the row's `delta` and the `balance` after it.

- **Order**: `(date, created_at, transaction id)`. The id matters, because
  `created_at` is the same across one import batch. The register uses the exact
  reverse, and the order is written once, in `purser/balances.py`, so on screen
  each balance is the one below it plus the row's amount, and the newest equals
  the account's balance, pending included.
- **The balance on a day** is the last stored row dated on or before it, or 0
  before the first activity.
- Only the head of a correction chain is stored. A voided posted row is a
  correction to zero, so its head stores a delta of 0 and needs no special code.
- Virtual accounts are left out: a running sum of a category means nothing.

**A known difference** (decision 37). A correction that moves a posted row's date
leaves the original posted on its old date. Between the two dates, net worth,
which sums every row, still counts the original, while the register, which reads
chain heads, does not. This is deliberate: the correction states what was always
true.

#### Keeping them current

`balance_watermark` is one row with two independent cursors. Every write that
affects a balance lowers them, in its own transaction, to the earliest date it
touched (`balances.mark_dirty`).

| Cursor | Consumed | Guarantee |
|---|---|---|
| `running_dirty_from` | in the same transaction, just before commit | a register read is never stale, and a bulk import recomputes once |
| `networth_dirty_from` | after commit, by `networth.consume_watermark` | a stored net-worth row at or after the cursor is treated as absent and computed live, so a read is never stale even before the consumer runs |

- The net-worth consumer stores the days from the cursor to today in committed
  parts. After a failure it marks again from the part that failed.
- Writes that can move history or holdings start it at once: imports, syncs, price
  fetches, close and reopen, holdings changes, value changes and the admin
  commands that rewrite history. A single transaction, a reconcile or an MCP write
  only lowers the cursor. The nightly job is the backstop for all of them.
- The nightly job also stores the last days of net worth again (from two days
  before today), whatever the cursor says, in case a writer missed its mark. It
  consumes a leftover running cursor and compares each account's newest stored
  balance with its postings. A mismatch is logged, everything is rebuilt and net
  worth is marked again from the first day.
- **Changes that set no mark**, correctly: expected to void and back (expected
  rows are outside the balance), rename, hide, favorite, an account move (postings
  refer to ids) and category edits.

#### Balances over time

- **Per-change series.** One account's opening balance plus every change in the
  window equals the last point. It reads postings for every account type, because
  holdings have no per-change grain.
- **Sampled series and charts.** A chart of one account reads its *reported*
  balance (§8.12), never this table alone, which for a brokerage account is only
  its cash (decision 120). Points are 1, 2, 3, 7, 14, 30 or 91 days apart, the
  shortest step that keeps the window within `max_points` (400 by default), and
  the start is clamped to the account's first activity.
- **Extremes** rank the end-of-day balance of every day with activity, not only
  the sampled days, so thinning a series never loses a high or low (decision 63).
  They ignore steps within a day: a day's rows are ordered by when they were
  recorded, so a gross-pay leg stored before its same-day deductions is not a
  high. A brokerage account also ranks the days its holdings or its close moved
  the reported balance.

#### Potential net worth

`GET /networth/potential` (read scope) adds the gross value of unvested equity
awards to what the household owns. It values the unvested units known today at
recorded prices as of the ledger day, before tax and conditional on vesting. It
returns the owned figures and the potential ones apart.

- It is not a forecast, and it feeds nothing else: not balances, holdings,
  forecasts or net-worth history. It writes nothing.
- Closed accounts are left out and hidden ones included, as in net worth.
- The potential totals are **null** when any part is unknown: an award whose
  remaining units are unknown (one with no scheduled units included), a missing
  price, or an award not in USD. The known part is still returned, marked partial.
  Units known but with no schedule count.
- A stale price keeps its value, with a warning and its date.
- A client shows potential figures only when unvested awards exist, and only
  formats what it receives.

### 3.7 Account reconciliation

"The statement balance of account A at the end of day D was X" is an explicit,
audited write. A reconcile posts one transaction that brings the balance on D to
the bank's figure, and that is all it is (decision 215). It can be done for any
date up to today, any number of times, in any order. Nothing is checked again
afterwards, and nothing is refused because an account was reconciled.

#### Which accounts, and where the difference goes

| Account | Compares | The difference posts to |
|---|---|---|
| Checking, savings, cash, credit card | the balance | `expenses.reconciliation_adjustments` (§3.2) |
| Brokerage tracked by hand | cash only, and the caller must say `component=cash` | the same |
| Brokerage with feed holdings | refused | |
| Property | its value | `equity.revaluation`, as a value change |
| Loan | the amount owed | `equity.revaluation`, as a value change |
| Category, closed account | refused | |

Reconciling brokerage cash never includes owned securities or unvested awards, and
never changes holdings, awards, prices or feed settings. The answer and the audit
row name the component compared.

#### The figure and the basis

- **Statement sign in, ledger sign inside.** `statement_balance` is the figure as
  printed: positive is money held, or for a credit card or loan the amount owed.
  Purser converts it. Passed through as is, a card's figure would commit an
  adjustment of about twice the balance. Answers echo `statement_balance`; every
  other amount is in ledger sign.
- **Basis.** Each reconcile names one of §7.3's two bases: `posted` (its
  `posted_only`; the default, a statement's balance) or `pending_inclusive` (a
  bank's "current balance"). The ledger balance on D is the sum of current rows
  dated on or before D in that basis: §3.5's definition, restricted by status and
  computed live.

#### The adjustment

- The difference is the target less the ledger's balance on D. When it is not
  zero, Purser posts one ordinary transaction dated D, origin `system`: the
  *adjustment*. A posted row counts in both bases, so the target is exact in
  either.
- Its description gives the figure, in the account's statement sign, and the date,
  with the person's optional note on where the figure came from.
- The reconciliation is recorded either way. A zero difference records an amount
  of 0 and no transaction.
- The record, the adjustment, the audit row and the `account.reconciled` event
  commit together. Two reconciles of one account never read the same register, and
  a reconcile cannot deadlock with a sync that is inserting rows.
- A dry run is the same computation, stopped before the first write.
- It is refused only for bad input, a future date, a closed account or an account
  type the table refuses.

#### Repeats and order

- The same date again posts whatever difference remains. A retry with the same
  figure posts nothing; another figure or the other basis posts the difference
  from the first.
- An adjustment dated D moves every later day, so reconciling an earlier date
  after a later one moves the later one off its figure. Nothing else reports that
  for a property or a loan without a feed, so the guidance is to reconcile the
  oldest date first, and the answer includes `balance_today`.
- A reconcile dated before a feed account's starting-balance horizon is cancelled
  at the next reseat, which counts it as older history (§7.5).

#### Undo and "last reconciled"

- An adjustment is voided and restored like any row (§4.6, §4.7). A property's or
  loan's value change cannot be voided; it is reversed as a value change (§8.10,
  §8.11). The record stays in either case. The retired-rows purge (§7, "Operator
  repair commands") refuses an adjustment and says to void it.
- `last_reconciled_on` is the newest date among the records that still stand. A
  record with no transaction always stands; one whose adjustment no longer moves
  the account does not, and restoring it makes it stand again. It is information
  only.
- **The one exception.** The starting balance's automatic change of basis (§7.5)
  stays off while the account has a record that stands. The person's reconcile
  already absorbed the pending difference that the change would post again.

#### Review

An adjustment needs review (§4.10) while it is still in the balance-adjustments
category and nobody has accepted it, so a person sees every plug whoever asked for
it (decision 141). It is explained by recategorizing or splitting it, or accepted
as it is, with an optional note of up to 200 characters. Accepting takes any row
of the adjustment's lineage and is idempotent. A property's or loan's value change
needs no review. The matcher leaves adjustments out: their system origin would
otherwise let a plug match a bill of the same amount.

#### Cleared marks

On an account with a bank feed, a reconcile marks cleared (§5.21) every posted
side dated on or before D that no bank row backs, in either basis: the rows the
statement covered (decision 393). Pending rows, manual transactions waiting for
their bank row and waiting split entries are left waiting. The answer counts the
marked rows, on a dry run too, and the audit row lists them. Voiding the
adjustment leaves the marks.

### 3.8 Budgets

A budget is a set of **tracking** targets on existing categories, measured against
the ledger. It never assigns money, holds a balance, writes to the ledger or
creates a category. Envelope budgeting is out of scope (§13). The maths is
`purser/core/budgets.py`, pure and Decimal only; `purser/budgets.py` is the one
service behind REST and MCP.

| Term | Meaning |
|---|---|
| **Line** | A target on one category, at any level, with a `monthly` or `yearly` period. |
| **Version** | A line's target from a date on. Edits add versions, so past periods are not rewritten. |
| **Top-most** | A line that totals count: one with no budgeted ancestor, or one carved out of it (below). |

#### Budgets and scenarios

- At most one budget is active. The others are scenarios to copy, compare and
  activate. Activating one deactivates the other in the same transaction.
- Archiving the active budget leaves none active. An archived budget must be
  restored before it is activated or its lines are edited. Deleting is refused
  while active.
- Names are unique, ignoring case, among unarchived budgets (409), so an archived
  name can be reused. Restoring into a taken name is refused unless the same call
  renames it. An unknown name is refused with up to five existing ones.
- `starts_on` is the first of a month, the current ledger month by default, and
  never changes. A monthly line has no target before it.
- A copy starts when its source does unless told otherwise, so the two compare
  month for month. Each line keeps the version in effect at the copy's start,
  dated to it (January 1 of its year for a yearly line), and every later version.
  Deleting the source leaves the copy.

#### Lines and versions

- A line targets a category only. A system account, a real account, an unknown
  path and the balance-adjustments category (§3.2) are refused. Amounts are never
  negative: an income line reads money received.
- The version in effect for a month is the latest dated on or before its first
  day. A version is dated the first of a month.
- **Yearly versions are dated January 1.** A yearly line is judged on the whole
  calendar year, including the year the budget starts partway through; earlier
  years have none.
- A change between monthly and yearly takes effect on a January 1 only, unless the
  line had ended in between.
- A monthly version may carry twelve `month_amounts` for seasonality; an empty
  month falls back to `amount`. An edit that leaves them out keeps them; an
  explicit null clears them.

Where a write with no `effective_from` takes effect:

| Write | Monthly line | Yearly line |
|---|---|---|
| A line given when the budget is created | the budget's start | January 1 of that year |
| A later edit | the current ledger month, never before the budget's start | January 1 of the current year, never before the start's year |
| An edit of an **upcoming** line, whose versions all lie ahead | where the line starts | where the line starts |

An earlier date restates history on purpose, but never before the budget starts
(for a yearly line, its first year).

- **Current lines.** A line's current version is the one in effect today, or at
  the budget's start if that is later. An upcoming line is listed apart and not
  counted. In a budget that itself starts later, lines are read at their first
  version.
- **Batches.** A write changes only the lines it lists and is atomic: one invalid
  line refuses the batch and is named. It holds at most 1,000 lines. The answer
  says what each line did (`added`, `changed`, `ended`, `removed`) and from when.
- **Ending a line** drops its later versions and writes an ending version, so its
  history stays. Removed on or before its first version, the line is deleted. A
  yearly line ends on a January 1 only: with no date, that is this year's, so this
  year's target goes too. To keep it, end the line next January 1.

#### Budget and actual

- **Budget of a range.** A monthly version contributes each month's amount times
  the share of that month's days in the range; a yearly one its amount times the
  share of the year's days. Whole months and years are exact, adjacent ranges add
  up, and rounding happens only in the output.
- **Actual** is the sum of the category postings in the line's subtree, pending
  and posted, dated in the window. It uses the same conditions as the spending
  reports (`ledger.reporting.category_legs`), so they cannot disagree. Expense
  lines read spending as positive, income lines money received as positive.
  Refunds reduce their category; transfers and balance adjustments never count.

#### Coverage

A line's actual counts only on days it has a target in effect. A monthly line
covers from its first version's month, never before the budget's start, until it
ends. A yearly line covers every day of each year it has a target for. Budget and
actual use the same coverage, in every view, the history and the daily check.
Activity in the subtree outside it is **unbudgeted** for those days. A row judged
on less than its window names the span it covers.

#### Hierarchy and the carve-out rule

A line covers its category's subtree. Its nearest budgeted ancestor is its parent,
and it is a **sub-allocation**, when the two share a period and the ancestor
covers every month the line does. Otherwise it is **carved out** of that ancestor:

- It is judged on its own and counts as top-most. On the days it covers, its
  subtree leaves the ancestor's actual, scheduled amounts and "everything else".
  The ancestor's budget stays exactly what the person set.
- A line older than an ancestor added later is carved out too, because a
  sub-allocation's months must lie inside its parent's for totals to add up.

So among the top-most lines exactly one counts each posting in a covered subtree,
and covered plus unbudgeted is all category activity in the window. Totals count
top-most lines only. A parent with sub-allocations also reports **everything
else**: its budget and actual less theirs. Sub-allocations that add up to more
than their parent are a warning (`over_allocated`), never an error, and a
carved-out line never counts toward it.

**Unbudgeted** is expense activity that no covering line counts. It is reported as
a total with its five largest categories, and the expense totals also state the
actual with it included.

#### Views

| View | Monthly lines | Yearly lines |
|---|---|---|
| Month (default the current ledger month) | judged on the month, each with a year to date | listed apart: the year's budget against the actual from January 1 to the month's end |
| Year | judged on the year | judged on the year |
| Range, at most 3,660 days | prorated, no pacing | prorated, no pacing |

- `variance` is budget less actual throughout.
- In the month view one hierarchy spans both groups, so a yearly line under a
  monthly one is carved out of it.
- A `category` filter keeps the lines and unbudgeted spending inside a subtree. A
  line whose parent lies outside counts as top-most there. The deepest line above
  the subtree that covers it is reported apart as the covering line, with its
  activity in the subtree against its own whole budget. That spending is covered,
  not unbudgeted, and totals leave it out.

#### Pacing and state

Pacing exists only when the period holds the ledger day.

- `expected_to_date` is the budget for the elapsed part of the period, today
  included. `vs_expected` is the actual less that. It is for a reader to interpret
  and never changes a state.
- `scheduled_remaining` is what active category schedules still expect in the
  period. It is read from the forecast's own list (§6.10) and keeps only
  occurrences **dated in the period**: open ones, overdue included, and later ones
  through the period's end, less those a proposed match already covers. One
  overdue from an earlier period does not count. Neither do skipped occurrences,
  transfer schedules or a schedule's `[Account]` lines. An occurrence counts on
  the lines that would count it as an actual.
- `left` is budget less actual less `scheduled_remaining`; with no pacing, budget
  less actual. `per_day` is `left` over the days remaining, today included, for
  monthly expense lines in the month view with something left.

| Line | State | When |
|---|---|---|
| Expense | `over` | the actual is above the budget |
| Expense | `projected_over` | the actual plus `scheduled_remaining` is |
| Income | `above_plan` | more was received than planned. Information only: never counted, ranked or coloured as an overage, and never an event. |
| Either | `on_track` | otherwise |

**Rounding.** Each row's figures are rounded to cents first, and everything
derived is computed from the rounded figures. Totals are sums of rounded top-most
rows, so what is shown always adds up. Income and expenses are totalled apart,
with the net.

#### History

A budget's history covers 1 to 60 months (default 12) ending with the current one,
which is marked partial. Coverage and the carve-out rule apply month by month. A
yearly line is prorated by days, and a month in which a line has no target is
marked not covered.

#### Suggestions from history

A suggestion reads 3 to 36 months (default 12) and gives one row per category, at
any level, with activity in the lookback or an active schedule in its subtree. A
row's figures cover its subtree.

- Only complete calendar months count. The current month is left out, and so is a
  partial first month of history. A month without activity counts as zero. With no
  complete month the answer says so.
- The yearly figure is the last twelve complete months whatever the lookback,
  annualized when there are fewer.

| Case, first that applies | Suggested |
|---|---|
| Schedules expect more a month than the figure below | monthly, at the scheduled monthly equivalent: a floor for both periods |
| Active in **more than half** of the complete months | monthly, at the median month (a mean is skewed by one large purchase) |
| Otherwise | yearly, at the yearly figure |

A figure that rounds to nothing gives way to the first of these that does not: the
yearly figure, the whole lookback annualized, the median month. When none is
positive (refunds net it out) there is no suggestion, so a category is never
suggested at 0. Each suggestion names the figure it used.

#### The daily check

`budgets.threshold_check` runs at 07:25 UTC, after the sync and matching it reads
and before net worth is materialized. It judges the **active budget only**,
through the month view, and emits `budget.threshold` for each expense line that is
`projected_over` or `over` (decision 145).

- It fires once per category, period and level, so a line projected over and later
  over fires twice. A line already reported `over` is not reported
  `projected_over` later. The key has no budget in it: activating another budget
  repeats nothing the household has heard.
- Sub-allocations fire in their own right. Income lines never do.
- In the first 7 days of a month (`LATE_POSTING_DAYS`) the previous month is
  judged too, so a month that went over through late postings still alerts.
- Reading a budget's status never emits. The payload carries no budget name.
- `whats_new` reports one line per category and period, an `over` replacing its
  earlier `projected_over`: up to three, largest overage first.

#### What a caller can withhold

- With `description` withheld, a budget's name and notes are left out, in a
  refusal too.
- With `amount` withheld, a line's own figures are left out: its target,
  everything derived from it, and what its schedules still expect; in a
  suggestion, the scheduled and suggested amounts. Actuals, history facts and
  totals are aggregates and stay.
- The event and `whats_new` follow the same rule. `whats_new` also leaves out the
  overage, which with the actual would give the target back.

Reads need `read` scope and accept `active` for the budget; writes need `write`
scope and an id over REST, where alone a budget can be deleted. The read view
`readmodel.v1_budget_month` (§3.1) gives the amount in effect per budget, category
and month for direct SQL.

## 4. Transaction lifecycle & immutability

This section covers what a transaction's status means, how a row is entered,
edited, voided and restored, and what stays the same while that happens: its
public ID, its memo and its history. The central rules:

- **A posted row never changes.** It is corrected by a reversal and a replacement,
  and voiding it is a correction to zero. It becomes `void` only when another row
  supersedes it, as in a match, a transfer link or an unlink. The database refuses
  any other change.
- **A transaction keeps one public ID** through every correction, split, void and
  restore.
- **Nothing is deleted.** Dead rows stay as the record of what happened.

§5.1 defines *bank row*, *bank line*, *entry*, *occurrence*, *manual transaction*,
*pending manual transfer*, *match* and *link*. A *merge* settles a split's account
line with its bank rows (§3.3); it corrects posted rows and never voids one. This
section adds:

| Term | Meaning |
|---|---|
| **Revision** | One stored row of a transaction. A correction adds revisions. |
| **Correction** | A posted original, its *reversal* (the negated postings) and its *replacement*, all posted, linked by `reverses_id` and written together. |
| **Current row** | The live end of a correction chain: the row that is edited, listed and counted. |
| **Superseded** | Void, with `superseded_by` naming the row that took its place. |
| **Lineage** | A transaction's revisions, plus the rows it carried on from, such as the pending row a posted row replaced. |
| **Zero row** | The replacement a void of a posted row writes: the same account and category, at `0.0000`. |

### 4.1 Statuses and transitions

| Status | Meaning | In balances |
|---|---|---|
| `expected` | not entered yet: a planned occurrence, a manual transaction dated ahead or a transfer recorded by hand as `expected`, an uncleared row from a file (§7.2). Amounts can be estimates. The matcher and the forecast read it. | no |
| `pending` | entered or reported, not posted: a bank row the bank lists as pending, an entered occurrence, a manual transaction whose date has come, a pending manual transfer | yes |
| `posted` | final and immutable | yes |
| `void` | kept as lineage only | no |

`pending` never means "waiting for a person's approval": the status a write
principal asks for is honoured (decision 90). An uncleared file row is `expected`,
never `pending`, because the rule for dropped pendings below would void it.

| From | To | When |
|---|---|---|
| `expected` | `pending` | the entry is entered (4.3) |
| `pending` | `expected` | an edit moves a manual transaction's date ahead of today |
| `expected` | `posted` | it is marked paid or posted by hand, or a later file marks it cleared (§7.2) |
| `expected` | `void` | it is matched to a bank row, linked into a transfer or skipped, its schedule drops the slot (§6), or one of its accounts is closed (§3.4) |
| `pending` | `posted` | it is posted by hand, or a posted bank row joins the transfer (§5.12) |
| `pending` | `void` | it is matched, linked, replaced by its posted bank row, dropped by the bank, or voided by a person or an agent (or again by a replay, 4.7); or it is a pending transfer that a link made, and it is unlinked |
| `posted` | `void` | only in the cases below, with `superseded_by` set in the same write |
| `void` | none | terminal. A restore, an unlink or an undone match writes a new row. |

**When a posted row becomes void:**

- a transfer link, or a match with an entered transfer (§5.13), joins it to a
  transfer;
- it is a transfer that a link made, and it is unlinked;
- it is a recorded trade's cash, and the bank's own row takes its place;
- it is a bank pending that a person converted to a transfer and then posted by hand,
  and a fetch brings its posted copy under a changed identity (§7.1);
- it is a bank pending that someone posts by hand while a sync is already replacing it
  with its posted row;
- undoing a reviewed edit (4.5) attaches it again to a split left from the earlier
  split model (§3.3).

Otherwise a bank pending posted by hand stays: when the bank posts it under the same
identity, no second row is imported (§7.1).

**Rules:**

- Posting by hand needs write scope. It is refused for an `expected` entry with an
  account that has a feed, and for a pending manual transaction or an entered
  occurrence that still waits for its bank row there: find and match that row
  instead (§5.23). A pending manual transfer can be posted.
- Original, reversal and replacement all stay posted, and the pair nets to zero. A
  posted row is corrected at most once; a further edit corrects the replacement.
  The register shows the current row only.
- A one-sided row that a person or an agent entered never stands for the bank's row
  in a match, whatever its status. A correction of a bank row still does.

**A pending the bank drops.** Banks drop pendings that never post, and a ledger
that keeps them drifts. When a fetch no longer lists a pending bank row, the row
is superseded by its posted row if there is one, and otherwise voided with an
event. §7.1 owns which pendings a sync checks again, how the posted row is found,
and the exceptions, such as a pending someone posted by hand. A match on the
pending moves to the posted row or is released (§5.10). Voiding a matched pending
by hand releases the match the same way.

### 4.2 Dates

Every date a caller or a file gives a ledger write must be between **1900-01-01 and
2100-12-31**.

- **Checked**: a new row a person or an agent enters, in any form; an edit that
  moves a date; a reconciliation's `as_of`; an account's closing dates; a
  schedule's start and end dates; a card statement's date. The check is in the
  service that REST and MCP both call.
- **File readers** treat a date outside the range as unreadable. A QIF or CSV
  refusal names the line.
- **Not checked**: dates Purser computes (occurrences, forecasts, a starting
  balance), rows a bank feed sends, and an `UNTIL` inside a schedule's rule.
- A correction or a void keeps the date of the row it corrects, so a stored row
  outside the range can still be fixed. Date arithmetic on stored rows stops at
  the first date Python represents, so no stored date can stop an import.

### 4.3 Entering a transaction

Entering changes the existing row from `expected` to `pending`. From then on every
account it touches counts it.

**A planned occurrence** is entered in one of these ways (decision 250):

| How | When |
|---|---|
| Automatically | its date has come and its schedule is active with automatic entry on. This runs after matching, so a bank row that has already arrived is matched first (§5.2). |
| Enter | a person or an agent asks, on any date |
| Date edit | the edit moves it to today or earlier, and automatic entry is on |
| Mark paid, or Post | when the schedule has lines, it is entered and posted in one step. Without lines it is posted as it is. Both are refused while a proposal holds the occurrence. |

- When the schedule has lines, entry writes them as the row's split in the same
  step (decision 308). §6 owns how lines and differences are placed.
- An occurrence with a live match or proposal stays planned, however it is asked
  for. Automatic entry, Enter and a date edit leave it as it is. Mark paid and Post
  are refused until the match is confirmed or rejected (decision 442): the
  proposed bank row already counts, so posting the occurrence too would count the
  money twice. The sentence names the bank row by its date; `match_proposed`,
  `match_id` and `posted_id` are beside it for an agent.
- Entry captures the schedule's matching options and lines. A later edit of the
  schedule does not change an entered occurrence.
- An entered occurrence is edited and voided like any transaction. Skip and Reset
  are for planned occurrences only.

**A manual transaction** on one real account is pending from its date on. Dated
ahead, it waits as `expected` and is entered when its date comes. Editing the date
decides this again. If it is created as `posted`, it is posted. A transfer recorded
by hand keeps the status it was given whatever its date, `pending` by default; §5.4
says when an `expected` one is refused.

### 4.4 Editing

| Row | How an edit is applied |
|---|---|
| `expected`, `pending` | in place |
| `posted` | by a correction, needing write scope |
| `void` | refused: it is lineage |

- **An occurrence.** Editing a planned occurrence's amount, date or category pins
  it, so its schedule no longer changes it. A payee is a label: editing it does not
  pin (decision 79), though on a posted row it is a correction like any other edit.
  A skip keeps the slot filled, so the occurrence does not come back. §6 owns Reset
  and when a slot is released.
- **A transfer.** An amount edit in place moves both legs, and is refused while the
  transfer carries linked bank rows. A plain edit of a posted transfer can change
  its payee or convert it (§3.3), but not its amount or date: those go through the
  reviewed edit, or, for a bank row that was converted to a transfer, through
  converting it back to a category first.
- **The bank's text** (`description`) is not editable. REST and MCP refuse the
  field on manual writes; imports write it.
- **A plain edit of a posted row never removes a relationship.** One that would
  unlink a transfer, undo a match or release a split's bank row is refused and names
  the reviewed edit.
- **A merge's record row** (§3.3) changes only by undoing the merge.

### 4.5 The reviewed edit

The reviewed edit corrects a posted transaction when the change reaches other rows.
It has two steps, and both need write scope:

1. `POST /transactions/{id}/edit-preview` changes nothing. It names every row the
   edit reads or changes, the relationships that must be removed, and the change to
   each real account's balance.
2. The apply step takes the preview's token, and explicit permission when a
   relationship is to be removed. It is refused if anything the preview read has
   changed since. A retry with the same key returns the first result.

- **What survives.** A transfer, a match or a merge stays when the edit is
  compatible with it. Everything else is listed for removal. When the amount or the
  date changes, a match with a schedule's occurrence stays only if the new amount
  fits the schedule's amount match and the new date is within its `match_days`
  (§5.7). A match with a one-off entry is then always listed for removal.
- **A transfer.** A hand-made one, or an entered occurrence, with no bank row behind
  it is corrected on both legs together, from either account (decision 230). A
  linked one releases its bank rows first, with permission.
- **Fragments.** Several imported rows that are one real transaction, such as a
  deposit the old software stored in pieces, can be put back together as one split.
  The caller names each source row, because two rows on one date, such as regular
  and bonus pay, may be different transactions. All must be posted, come from an
  import and share an account. A paycheck that nets to zero is allowed: its split
  lines offset each other and are not zero.
- **All or nothing.** Corrections, releases, the new split, its matches and the
  receipt commit together. Bank originals and their import lineage keep their
  amounts and dates.
- **Undo.** The receipt can be undone, which recreates the earlier entries and
  relationships, unless one of the affected rows has changed meanwhile. A receipt
  survives an account purge and then only records that the edit happened. The
  migration that added receipts cannot be downgraded once one exists; restore a
  backup from before the upgrade.
- **Closed accounts.** An edit of posted history may write to a closed account
  (§3.4). A void or a restore may not.

### 4.6 Voiding

One action, `POST /transactions/{id}/void` or MCP `void_transaction`, takes out a
row that should not count (decision 174). It asks for no reason and takes an
optional note of up to 500 characters (decision 427). What it does depends on the
row:

| Row | What happens | Restore |
|---|---|---|
| `expected` | skipped: it becomes void. A note is refused. | none |
| a pending manual transaction still waiting for its bank row on an account with a feed | the same as `expected` | none |
| any other pending row | it becomes void, with a record in `transaction_voids` | yes |
| posted | corrected to a zero row, with a record | yes |

**A posted row** is voided when, for example, the bank delivered one charge twice in
a shape the import guards cannot recognise, or lists a row only for information, such
as interest already inside a loan payment. The original stays posted and keeps its
bank identity, so no sync, backfill or import brings the line back. Purser does not
ask which row this one repeats, so it does not stop someone voiding both copies;
Restore undoes either.

**Refused**, with the remedy in the message:

| Row | Remedy |
|---|---|
| a posted row whose bank line has a live match | reject the proposal, or undo the match |
| a posted transfer, unless it is hand-made or an entered occurrence and no bank row backs it | unlink it, or convert it back to a category |
| a pending transfer with linked bank rows | unlink it |
| a split with a merged line, or a merge's record row, pending or posted | undo the merge |
| any other posted split | remove the split |
| a pending split with bank rows voided into it, left from the earlier split model (§3.3) | remove the split |
| a recorded trade's cash | reverse the trade |
| a row marked as a securities trade | give it a category first |
| a brokerage true-up | turn off the account's balance true-up; a void would only be put back at the next sync (§7.4) |
| a starting balance | remove it, or reconcile the account to a statement (§7.5) |
| a change in an asset's or a loan's value | reverse the change |
| any other row with a system leg, or a posted row that is not one real leg and one category leg | none |
| a row on a closed account | reopen the account |

- A posted transfer that may be voided has both real legs set to zero, and a
  restore brings both back. Neither account's starting-balance figures move.
- A reconciliation's adjustment on a bank, card, cash, savings or brokerage-cash
  account is voided like any row, which is how a reconciliation is taken back
  (decision 198). Its record stays but stops counting for "last reconciled" while
  the void stands (§3.7). No other void is held back because its date was
  reconciled.
- A void of a posted row takes out of the account's starting balance exactly what
  that holds for the bank line, and a restore puts it back. If Purser cannot tell
  how much that is, it refuses the void rather than guess; setting the starting
  balance again clears the refusal (§7.5).
- A void with a record emits `transaction.voided`, and a restore emits
  `transaction.restored`. A skip emits neither.
- **A void and a match of one bank line exclude each other.** Whichever commits
  first wins, and the other is refused with the reason. Two voids, or two restores,
  sent at once never write a second copy.

**One voided predicate.** `voids.voided_clause` is the one test of whether a row is
voided. It covers the zero row, the row it voided, the first row of that bank line,
and a voided pending. Everything that chooses rows excludes them with it: matching,
transfers, split backing, schedule detection, categorization, rules, review, the
import guards, the trade checks and the digest. New code that reads rows for a
decision uses it too. A write to a zero row is refused with the restore remedy.
Lists leave out zero rows and voided pendings unless `include_voided` is set.

### 4.7 Restoring

**A posted void** is restored by one more correction, back to the original's
postings, payee and bank text. The new row takes the original's origin, except that
an import's becomes `system`, since no fetch wrote it.

**A voided pending** comes back as a new pending row that takes over the bank
identity, so the next fetch sees an open pending. It is refused when the bank has
already posted the charge under another identity, since both would count: a posted
import row of the same amount within 7 days, written after the void, that no other
pending claims, while the latest fetch no longer lists the pending. A row that
posted before the void is another charge and blocks nothing.

Also refused: a second restore; and a fragment a reviewed edit absorbed, which
comes back by undoing that edit (4.5). Voiding a restored row again writes a new
record.

**A voided pending never holds back its posted form.** The void says this pending
line should not count, and nothing about the charge the bank posts later.

- When the bank posts it under the same identity, or with its reference masked
  (§7.1), the posted row counts, as it would for an open pending. The void closes as posted, and the person is told once
  (`transaction.void_posted` and the digest). If it is a duplicate, they void the
  posted row.
- While the bank still lists it as pending, it stays voided.
- The sign-change guard (§7.1) follows the same rule. It skips the flipped copy of
  a voided posted row, and imports that of a voided pending.

**Voids survive a feed repair** (§7, "Repairing a feed import"). The purge refuses a
posted void unless corrections are included. The void's record outlives the purged
rows, and when a replay brings the bank line back, the importer voids it again. The
register then reads as before, and Restore still works. A record that could never
come back, because it was restored or its row has no bank identity, goes with its
rows. Deleting an account deletes its void records.

### 4.8 Identity

A client uses the ID Purser first gave a transaction, for as long as it exists
(decision 243).

- Corrections, splits, voids and restores carry the ID to the new revision.
- A pending row's ID continues on the posted row that replaces it. If that row was
  already in the ledger when a later sync links the two, it keeps its own ID, and
  the pending's ID leads to it.
- Any older revision's ID is accepted and acts on the current row. Only History and
  the Audit log name exact revisions.
- §5.1 says which ID a match or a link keeps.

**Rows brought back.** Unlinking a transfer and restoring a pending bring back a void
row as a new row, with its earlier status and ID. So does removing a split left from
the earlier split model, whose bank rows were voided into it (§3.3). The bank rows of
a merge stay live and need no bringing back.

- The bank identity (`content_hash`) moves to the new row, because the new row now
  is that bank line. Imports skip the line, and a later fetch finds it. The old row
  points at the new one, so it backs nothing any more.
- A split loan payment comes back as both bank rows exactly as they were, and its
  interest or fee posting is voided with it.
- Only bank rows, and manual rows linked as a side, come back this way. An entry
  that a transfer matched is not one of them: when the transfer is voided, its match
  is released and the entry reopens (§5.9). Bringing it back as well would count
  the payment twice.
- An unlink stops only automatic links of the pair. A person can always link it
  again (§5.11).

### 4.9 Bank text and memo

A row has two texts. The **bank text** (`description`) is what the feed or the file
gave it, before any rename. The **memo** is a person's or an agent's own note, at
most 500 characters (decision 413).

- **An annotation.** A memo can be set, changed or removed on any live row of any
  status. It touches no posting, status or revision, so a posted row gets no
  correction. A change is audited and appears in History; a call that changes
  nothing writes nothing. When one edit has a memo and other fields, the memo goes
  on the row that results.
- **It follows the transaction**, because it is kept by public ID: through
  corrections, splits, voids, restores and unlinks.
- **It is carried to a row of another identity** that supersedes this one, if that
  row has no memo: from an entry to its bank row, a pending to its posted row, a
  bank row to the transfer it joins, the incoming side to a linked transfer, and a
  recorded trade's cash to the bank's row. Undoing the match or the link takes a
  carried memo away again, unless a person or an agent has changed it since. If the
  bank row was linked into a transfer in the meantime, undoing the match leaves the
  memo on the transfer. A merge's record row keeps its own.
- **Occurrences** are created with their schedule's memo as their own. A change of
  the schedule's memo reaches the live occurrences that still have the old one. A
  schedule edit that creates unpinned occurrences again drops a memo a person set on
  them; a pinned occurrence keeps its row and its memo.
- **No generated text.** A row entered by hand without a memo has none, and reads
  by its payee or name.
- **Search.** Plain words and `memo:` find memos, including those of split lines;
  `desc:` finds bank text. Rules never read a memo.
- `withhold=description` withholds both texts.
- A guarded purge deletes the memos no remaining row carries, and a replay does not
  bring them back, because its rows have new IDs.

### 4.10 Transactions that need review

A row needs review for exactly two reasons (decision 141):

| Reason | Applies to | Clears when |
|---|---|---|
| `uncategorized` | a bank-sync row whose category, or any split line, is `expenses.uncategorized` or `income.uncategorized` | anything categorizes it: a rule, payee memory, the AI, a person or an agent |
| `reconciliation_adjustment` | the row a reconcile posted, while it still books to `expenses.reconciliation_adjustments` | it is recategorized or split away, or someone accepts it (§3.7) |

- The reason is read from the row and never stored, so there is nothing to mark,
  carry or copy. A row a rule filed is not "unreviewed": nothing is wrong with it.
- `uncategorized` follows the `review_uncategorized` setting
  (`PURSER_REVIEW_UNCATEGORIZED`, on by default). The adjustment reason is always
  on, and wins if both apply.
- Only the current row is asked, and only when pending or posted. Expected and void
  rows, corrected originals, reversals and voided transactions never need review.
- A **bank-sync row** is one whose lineage contains a row a feed fetch wrote. The
  current row alone does not tell: a person's edit of a posted bank row makes a
  replacement with no fetch, and it is still that bank line. The walk back does not
  cross a transfer link or a match.
- So these are never flagged for a missing category: rows a person or an agent
  entered, file imports, linked transfers, and Purser's own entries (starting
  balances, true-ups, trade cash, value changes).

**One review predicate.** `review.flagged_rows` is the only test. Lists, search
(`is:needs-review`), counts, the review batch, the digest and Needs attention all
read it, and no client works it out from origin or category. Needs attention counts
only the uncategorized rows inside its look-back window but lists them all (§10).
The review summary also counts two things the predicate does not flag: other live
rows with no category, so that backlog stays visible, and `agent_pending`, a legacy
count of pending rows an API token wrote, which nothing in Needs attention reads
(decision 226).

The review batch returns the newest rows first, 10 by default and at most 25. A
fixed row leaves it by itself.

### 4.11 A transaction's history

One read, `GET /transactions/{id}/history` or MCP `get_transaction_history`, says who
or what created a transaction, when, and every later change, newest first (decision
181). It answers whenever the transaction itself can be read. `purser/history.py`
owns it, and clients show only what it returns.

**What it covers.** The lineage: every correction, and the pending row that the
posted row replaced. Any revision's ID gives the same answer. A transfer link and a
match end a lineage, as does a bank row voided into a split left from the earlier
split model: a transfer made of two bank rows has its own history, and a bank row
matched to a manual transaction lists the match as a change, not the other row's
history. An entry reopened by an undone match continues its own history, the match
and its undoing included.

**Who created it** is read from the lineage's first row, never the current one: a
bank row that an agent recategorized was still created by the feed. The source is a
person, an API token, the bank feed, a file import or Purser itself, and for Purser
what kind of entry it made. This is stored with the row and does not expire. Only
the channel (app, REST or MCP) and who ran a file import come from the audit log and
are lost with it. The bank text shown is the latest one, and a row Purser made has
none.

**It never guesses a maker.** If the walk back stops before the first row, `created`
comes from the row that first bore the public ID, or is null when that row is gone.

**Changes** come from the audit log's change rows about the lineage, its matches and
its accepted adjustment.

- Bookkeeping is left out, and two audit rows that one action wrote are shown as
  one. An action the module does not know is shown in plain words, never dropped.
- A category, a rename or an automatic link says how it was chosen: by which rule,
  from the payee's earlier rows, as a loan payment, or by the AI with its confidence
  (decision 410). An archived rule is still named.

| Limit | Value |
|---|---|
| Changes per page | 20 by default (MCP 5), at most 50 |
| Change rows read for one lineage | 2,000, newest first |
| Steps a lineage walk takes | 64 |
| Age of changes | `audit_retention_days`, 90 by default |

`may_be_incomplete` is true when any of the last three may have cut something off.

**Names.** A person's name goes to everyone who may read the transaction. A token's
own name and revocation go only to a caller who may manage that token (§9). A
browser sign-in is always shown as its person, and the session's name is never
returned.

**Withholding.** Text is written with the call's `withhold` applied. A payee becomes
its reference, and an amount, a bank text, a memo or a note is left out; a rule
reads "by a rule" when descriptions are withheld. When amounts are withheld, quoted
text and names also lose the lineage's amounts in every spelling, and free text
loses every other number that looks like an amount. What was returned and what was
left out are recorded for the call, so `withheld` and the audit's record of shared
data stay true for text that no declared field covers (§9).

## 5. Matching engine

This section covers how Purser decides that a transaction someone recorded or
scheduled and a row the bank sent are the same transaction, and that two rows are
the two sides of one transfer. It also holds the register's clearing marks and the
late bills, which read the results. The central rules:

- **The bank row wins.** After a match its date and amount stand, and the entry
  gives it meaning: payee, category or split lines.
- **One bank line matches one entry**, and each occurrence is matched once.
- **Nothing is decided on a guess.** Automation matches or links only a certain
  pair, and only when the household allows it. Every other plausible pair is a
  proposal or a card that a person or an agent answers.
- **A person's decision stands.** Automation never overrides a rejection, an
  unlink, a pair sent back to review or a category someone chose. A person or an
  agent can always match or link a pair explicitly.
- **Everything automatic is recorded and reversible**: audited, announced by an
  event, visible in the register, and undone in one step.

The rules for the criteria, scores and pairs are pure functions in
`purser/core/criteria.py` and `purser/core/matching.py`. `purser/matching.py` applies them to the ledger, and
`purser/transfers.py` owns linking.

### 5.1 Terms

| Term | Meaning |
|---|---|
| **Bank row** | A row the bank's feed or a file sent, pending or posted. A transfer made of bank rows is a bank row too. |
| **Bank line** | A bank row with every correction of it. The current row of that chain carries the line; originals and reversals never match anything. |
| **Entry** | A row recorded ahead of the bank: an occurrence, a one-off entry or a pending manual transfer. It is open until it is matched, posted, skipped or voided. |
| **Occurrence** | One instance of a schedule. It is *planned* (`expected`) until it is *entered* on its date (`pending`, §4). Its *slot* is its place in the series. |
| **One-off entry** | An open entry no schedule made: a manual transaction, or an uncleared row from a file import. |
| **Manual transaction** | An open row a person or an agent entered (origin `human` or `agent`, no schedule): one on a single account, `expected` or `pending`, a split included; or a transfer still `expected`. The code calls it a `hand_entry`. |
| **Pending manual transfer** | A transfer a person or an agent recorded as `pending`. It is not a manual transaction: it counts on both accounts, and each side on an account that sends its own rows waits for its bank row (5.12). |
| **Match** | The decision that an entry and a bank row are one transaction. The code calls this settling. A match is *proposed* or *confirmed*; either state is *live*. |
| **Proposed** | Waiting for an answer. The proposal has a card in the inbox (§6). |
| **Returned** | A proposal a person or an agent put back to be looked at again. Automation never answers it. |
| **Withdrawn** | A proposal the engine took back. This is not a rejection and leaves no memory. |
| **Link** | Joining two rows into one transfer: two one-sided rows merge, or one row joins a transfer's waiting side (the code calls the second an absorb). |
| **Waiting side** | A transfer's side on an account that no bank row stands behind yet. A side with one is *backed*. |
| **Held** | A one-sided bank row with a live match to a transfer entry. It waits for the other account's row and can link only with that. |
| **Carry** | Moving a match to the row that replaced its bank row. |
| **Fit** | A pair with exactly the right amount, inside its date window: a one-off entry and a bank row, the two rows of a transfer, a waiting side and a row, or a split line and a bank row. The *only fit both ways* is a pair in which neither row fits anything else. An occurrence is held to its schedule's criteria instead (5.5), and its pair is *certain* or not (5.7). |
| **Cleared** | A real account's side of a row is in the bank's balance (5.20). |
| **Sends its own rows** | Said of an account with a feed that is not a loan or a property. A row there can be waited for (5.14). |
| **Synced account** | An open account with a feed that is checking, savings, cash, a credit card, or a brokerage whose reported balance is its cash. This is narrower: a brokerage reported at market value sends its own rows but is not synced. |

`POST /expected/{id}/settle` is **Mark paid**: it posts an entry that has no bank
row (5.23). It is not a match, despite the code's word.

**Identity.** Public IDs survive every match and link (§4). A matched bank row
keeps its ID, and undoing the match reopens the entry under the entry's earlier
one. A transfer made of two rows takes the outgoing row's ID; while they are
linked either ID reaches it, and unlinking gives each row its own back. A row that
joins an existing transfer reaches that transfer. A split and the bank row behind
one of its account lines each keep theirs, because both are live (§3.3).

### 5.2 Thresholds, windows and settings

| Name | Value | Meaning |
|---|---|---|
| Payee weight | 0.45 | share of the score for agreement on the payee |
| Date weight | 0.35 | share for the date; the term loses a sixth per day apart |
| Amount weight | 0.20 | share for closeness of amount |
| Ambiguity margin | 0.10 | another suggestion this close makes a suggestion ambiguous |
| Occurrence date window | 5 days either way | which bank rows an occurrence can match or be suggested |
| `match_days` (schedule) | 0 to 5, default 3 | the date distance at which the date agrees |
| `entry_match_days` (household) | 0 to 14, default 5 | the date window of a one-off entry |
| Late grace | `entry_match_days` + 2 | 7 days by default, 2 to 16 (5.22) |
| `transfer_window_days` (household) | 0 to 7, default 5 | how far apart a transfer's two rows may be |
| Recommendation band | up to 7 days | a pair past the transfer window is only recommended |
| `window_days` (transfer rule) | 0 to 14, default the household's | the rule's own window for its pair |
| Transfer card age | 60 days | an older pair stays in the candidate list without a card |
| Variance event | above 25% | the share of the expected amount past which a match emits `variance.threshold` |

Household settings are in `app_settings`. The household setting `auto_match` is
`when_certain` (default) or `recommend`; 5.7 and 5.11 say what it governs.

**When it runs.** A pass runs after every feed sync, daily at 06:45 UTC, and on
`POST /matching/run`. The scheduled pass works in this order, because each step
claims rows the next must not see:

1. Attach bank rows that back a split's account line (§3.3).
2. Match entries.
3. Link transfers, and file cards for what is left.
4. Commit, and only then enter due occurrences (§4). A bank row that has already
   arrived is matched or proposed before its occurrence can be booked beside it
   (decision 304). An occurrence whose decision was busy is not entered.

After a sync, categorization runs next, so a matched row already has its entry's
category.

### 5.3 Candidates

A bank row can be matched to an entry when all of these hold:

- It is the current row of its bank line, pending or posted.
- It is on one of the entry's accounts, in that side's direction and currency, and
  inside the entry's date window.
- No live match sits anywhere on its bank line.
- It is not a one-sided row on a loan or a property with a feed, when the entry is
  a scheduled transfer (5.14).
- It is not void, not a trade's cash or the bank row a trade linked, and not a
  balancing entry of Purser's own (§3.7).
- It has not been rejected for this entry's slot, and no person has undone its
  match there (5.9). The rejection follows the bank line through corrections and
  the posted row that replaced a pending, in any order, and into the transfer the
  row merged into.

A transfer between two real accounts is a candidate whoever linked it, because a
scheduled card payment must match the transfer its two bank rows became. It
matches only a transfer entry between the same two accounts, never a flat one.

A pair is judged on the account they share, so a one-sided bank row and a transfer
compare alike. A transfer entry is tried from each of its accounts and the better
result counts.

### 5.4 Manual transactions and other one-off entries

A manual transaction on a single account counts in the balance from its date,
before the bank reports it. The copy that undoing a match leaves keeps the entry's
origin, author and the day it was first entered (`entered_on`), so it is still a
manual transaction. An uncleared row from a file import (origin `import`, §7.2)
matches by the same rule but is not a manual transaction.

A one-off entry matches by **exact amount and date** and has no criteria
(decision 222). A bank row fits it when it has exactly the entry's signed amount
on the entry's account and is dated within `entry_match_days`. The payee plays no
part and is never required: a person types the exact amount, while the bank's text
rarely resembles the payee they typed. A bank row of any other amount is no
candidate.

| Fits | Outcome |
|---|---|
| The pair is the only fit both ways | certain (5.7) |
| The entry has several fits, or another open entry could claim the row | the nearest-dated fit is proposed as `ambiguous` |
| None | nothing; the entry stays open |

Another claim on the row is one of these, unless the row was rejected for it:

- another one-off entry the row fits, even one that holds a proposal on another
  row. Two purchases of one amount with two bank rows are two questions, because
  which is which decides which category lands on which row. Once a person answers
  one, the other is the only fit;
- an occurrence the row matches or would be suggested for (5.5).

An open proposal on a row that no longer fits stays for a person, unless the
entry's only fit arrives and replaces it (5.6).

**Transfers recorded by hand.** A transfer waits for the bank as `expected` only
when both accounts send their own rows (5.14). When exactly one does, the server
refuses to create it so, or to convert a one-off `expected` row into it, and says
to record it as pending instead: as `expected` it would match that account's
one-sided row and the other account would lose its side. A pending transfer counts
on both accounts at once, and the bank's row joins its waiting side (5.12)
(decision 223). Occurrences and a file import's uncleared transfers are not
refused.

A feed connected or removed later can still leave an `expected` one-off transfer
with one sending account. No one-sided row is a candidate or a rival for it. It
can match a bank transfer between its two accounts; otherwise it becomes late, and
the person deletes it and makes the bank row the transfer, or matches the two
explicitly.

### 5.5 Scheduled occurrences

Each candidate is held to the **three criteria of the schedule** (6.1), which
answer separately: the bank's text, the amount and the date (decision 456).

| The candidate | Outcome |
|---|---|
| meets all three | matches on its own when nothing competes for the pair (5.6, 5.7) |
| meets the bank's text, whatever its amount and date | is suggested |
| meets the amount and the date, but not the text | is suggested, as "is this ...?" |
| anything else | nothing: no card, and a person can still find it (5.23) |

Under "any amount" every amount agrees and so says nothing. There the third line
needs the very amount expected. A date alone never suggests a row.

Nothing else decides. A person can read off the schedule which bank rows will
match, and the form's preview (6.1) shows them, because both ask
`core.criteria.check`.

- **The payee is the schedule's.** "Looks like the payee" looks for the words of
  the schedule's payee, whatever a person calls one occurrence.
- **An entered occurrence** keeps the amount option, the days and the bank texts it
  was entered with.
- **A transfer between two real accounts** agrees on the text by its accounts, or,
  when the schedule lists bank texts, by the text of the bank row on either of the
  two accounts. The account names alone never satisfy a listed text.
- **An explicit match** needs no criterion, and offers to add the bank's text to the
  schedule (6.1).

A short text accepts more than one payment: "Water" agrees with every row that has
the word. A longer `contains` text or an amount range narrows it. When one payee's
name is inside another's, a row with the longer name meets both schedules and is a
question until the shorter one's text is narrowed.

**The score** orders the candidates and is stored on the match. It is the weighted
sum in 5.2, from 0 to 1. The payee term is 1 when the bank's text agrees, and
otherwise the likeness of the two payees; the amount term is 1 less the gap over
the larger amount. Amount weighs little, so a row that agrees on payee and date
stays ahead at another amount. The score never decides whether a row matches or is
suggested.

### 5.6 Contention between candidates

An entry has at most one live match, and so has a bank line.

**The best candidate** of an occurrence is one that meets all three criteria, before
any that does not. The score orders the rest.

**Ambiguity.** When any bank row meets all three criteria, the occurrence is judged
over every row that does, not only the best one. It is ambiguous, and so only
proposed, when:

- two of those rows are on one account. The two sides of one transfer are on two
  accounts and do not compete;
- one of them also meets the three criteria of an open occurrence of another
  schedule;
- one of them matches, or would be suggested for, an earlier open occurrence of the
  same schedule; or
- one of them fits a one-off entry exactly.

Which row ranks first only chooses the one the proposal shows.

These are counted over the ledger's facts, not over what is still free: a row or an
occurrence that an open proposal holds competes as much as any other. So an
unanswered card never turns a question into a match. A row with a confirmed match
competes for nothing, and neither does a pair that was rejected or undone, so an
answered question is not asked again.

When the best candidate is only a suggestion, it is ambiguous when another
candidate, or another occurrence's claim on the same row, scores within the margin
of 0.10 or above it.

**An occurrence stands back from a row another claims better** (decision 214).
When another occurrence has the better claim, one that meets all three criteria
before one that does not and then the higher score, the first takes nothing in
that pass, not even its next choice. Only an occurrence with no live match stands
back, and only one with no live match, and for which the row was not rejected, can
push another back, apart from the case below. An equal claim goes to the earlier
date. Among occurrences of one schedule the earliest open one has the row whatever
the scores, since a payment pays the oldest due first. One-off entries neither
stand back nor push an occurrence back.

Occurrences that hold a machine's proposal are decided first, then the rest by
date, so read order never matters. A known limit: among three occurrences with one
payee each can stand back for the next, and the row waits for the third's payment
or for a person.

**A machine's proposal keeps a row only from equals.** An occurrence gives up its
proposal when the row does not meet its three criteria and meets those of another
occurrence that would take it. That one has no live match, or only a machine's
proposal on a row that does not meet its own criteria. Until it has the row, the
first does not take it back. So what matches in the end does not depend on which
occurrence got a proposal first, and a change to a schedule's criteria has the
same result whichever one holds it. Two occurrences whose criteria the row meets
stay a question.

**A clearly better row replaces a machine's proposal** (decision 213). When the
best pair for an entry is on another row and is not ambiguous, the engine
withdraws its earlier proposal and proposes the better row, or matches it when
certain. A row that meets all three criteria is always better than one that does
not, contested or not. Otherwise a slightly better or contested row replaces
nothing. The old row is an ordinary candidate again. A returned proposal is never
replaced; a snoozed one can be.

**Two competing proposals** (decision 419). When two occurrences of different
schedules each hold an ambiguous proposal and each could take the other's bank
row, with no third involved, the person assigns each bank row to one occurrence.
Purser checks both again, confirms both or neither, and never swaps them on its
own. Only two matches confirmed together can be sent back together.

### 5.7 When a match happens on its own

This is the only place that decides it. A pair is matched without being asked
about when it is **certain**, `auto_match` is `when_certain`, and it is not one of
the scheduled transfers held back below.

**Certain**, for an occurrence, means that the bank row meets all three of the
schedule's criteria (5.5) and that the pair is not ambiguous (5.6).

| `amount_match` | Accepts | Default for |
|---|---|---|
| `exact` | the scheduled amount only | a fixed amount |
| `within` | a difference of at most `within_amount` or `within_percent`; either is enough | |
| `any` | every amount | an estimated amount, and a card payment sized from its statement |

Changing a schedule between fixed, estimated and statement-sized without naming an
option sets the new kind's default. On `any`, another charge from the same payee
inside the window can match the occurrence, so `within` suits a payee that sends
other amounts too (decision 197).

**Certain**, for a one-off entry, means the only fit both ways (5.4).

**The household setting.** Under `recommend` nothing matches, links or joins on
its own: every certain pair is a proposal or a card, and changing a schedule's
criteria matches nothing (decision 186). It governs matches, transfers, split
entries and a rule's `[account]` answers. The exception is links whose count a
person has just confirmed (5.16).

**What is only proposed.** The first row that applies gives the reason stored with
the proposal (`review_reason`), which the card shows when it changes what to
check:

| Case | `review_reason` |
|---|---|
| Something competes for the pair (5.6) | `ambiguous` |
| Certain, but the household setting is `recommend` | `recommend` |
| Certain, but a one-sided row on an *entered* scheduled transfer, which the join refused (5.13), or one of the held-back scheduled transfers below | none stored |
| The bank's text does not agree | `payee` |
| The text agrees, the amount does not | `price_changed` |
| The text and the amount agree, the date does not | `difference` |

The API also names `estimate`, which only older proposals carry.

A pair that a person or an agent put back is `returned`, whatever the rows above
would say.

**Scheduled transfers held back.** A certain pair is still only proposed when:

- both accounts send their own rows and the one-sided bank row is pending at the
  bank, which will send it again as a new row, or has a category a person or an
  agent chose;
- the match would turn the bank row into the transfer (5.14) and a person or an
  agent chose its category;
- the occurrence is still planned, its schedule enters it automatically, the bank
  row is one-sided, and at least one account sends no rows of its own: a match now
  would drop the side that entry is about to record; or
- the bank row is already a transfer between two synced accounts, and one side has
  no posted bank row behind it.

### 5.8 Proposals and the decisions about them

The match is the truth and its card in the inbox mirrors it (§6), so snoozing a
card changes no figure. A proposed bank row is already in the balance, so the
forecast and the upcoming bills leave its entry out and say how many they left out
(decision 76). For a pending transfer's proposal the forecast counts the bank
row's amount once on each account the row posts to; the entry's side on the other
account counts until the proposal is decided.

What a person or an agent can do:

- **Accept** (5.9). An explicit match of the very pair proposed accepts it.
- **Reject.** The pair is not matched or proposed again for that slot. That covers
  the bank row's later versions, the transfer it is linked into, and the rows a
  rejected transfer gives back when it is unlinked. A later decision replaces it:
  an explicit match of the pair, or sending it to review.
- **Match any pair.** An explicit match takes a pending or posted bank row on the
  entry's account, in the same currency and direction and between compatible
  accounts, at any distance in amount or date. It is refused for a void line, a
  trade's cash, a bank line that already matches another entry, and a row proposed
  for another entry, which the refusal names.
- **Undo** a confirmed match (5.9).
- **Send back to review.** The match is released and the pair proposed again as
  `returned`; undoing a rejection proposes it so too. Both are refused when the
  bank line has been matched to something else since.

Every match an occurrence got on its own records the amount option it passed
(`auto_rule`). Those at another amount than the scheduled one are listed for 7 days
for review.

Changing a schedule's payee, amount option, days or bank texts decides its planned
occurrences' open machine proposals again at once. One whose bank row now neither
matches nor would be suggested is withdrawn and its occurrence decided afresh,
whatever `auto_match` says; one that is now certain is matched under `when_certain`.
A pass does the same for every occurrence. A one-off entry's proposal stays for a
person (5.4). An entered occurrence keeps the options it was entered with.

Every pass first withdraws a proposal that can no longer be accepted (its bank
line is matched elsewhere, its bank row is void, its transfer no longer matches,
or its entry is no longer open because the schedule was paused, ended or moved), a
returned one included. Its entry, if open, is decided afresh, and its bank row is
free for another.

**A new price.** Accepting a `price_changed` proposal on a fixed schedule offers
the posted amount as the schedule's new one. Purser never offers `any` for a fixed
schedule, because "any amount" is no answer to a new price. A fixed schedule's
changed price, and an estimate moved by a match, both emit
`recurring.price_changed`.

### 5.9 What a match does, and what undo restores

A confirmed match voids the entry under the bank row and records the score and the
variance. Other proposals that name either row are withdrawn. The bank row keeps
its identity, date, amount and bank text, and takes what the entry said:

| Field | The bank row takes | Unless |
|---|---|---|
| Payee | the entry's payee | the entry has none, or a person or an agent chose the bank row's |
| Category | the entry's category | the entry has none, or a person or an agent chose the bank row's category or split it |
| Split lines | the entry's lines (§6) | the same |
| Memo | the entry's memo, when the bank row has none (§4) | |

- A category from a rule, payee memory or the AI is not a person's choice, so the
  entry's replaces it. An uncleared import row gives its bank row only its memo.
- A transfer entry gives no category. It holds the row for the other side or turns
  it into the transfer (5.13, 5.14).
- Account lines keep their amounts, because each is another account's money. A
  difference between the entry and the bank goes where the schedule says: to one
  category line, to an added one, or to a question (§6).
- A category from a manual transaction or a schedule counts as a person's from
  then on: no rule applied to history and no later entry replaces it. When
  automation had already chosen the same category, the match still records it.
- A person's choice of a category or a payee on a pending bank row counts for its
  posted row and beats the entry's. A choice made on the posted row itself beats
  both.
- The row's history names the source: the manual transaction and its author, or
  the schedule and whoever confirmed the match.
- A proposal accepted after its bank row was corrected gives the category to the
  line's current row.

**Who chose a category** has one reading (`purser/hand_entries.py`), shared by a
match, `category_source` (§11.7) and a rule applied to history. It goes back
through the bank line's audit rows, newest first, and the first that chose the
category decides:

- A categorization is automation's, unless its source is a manual transaction, a
  schedule or a person.
- An edit is the person's choice when it changed the category or named the one the
  row already had, which confirms it. A correction records which
  (`category_selected`). One without that key may have been a confirmation, so it
  is read as one.
- Nothing else chooses a category. An edit of something else, an undone edit, a
  restored void or an unlinked transfer leaves the category an earlier row had,
  with that row's source. An undo names the row it gives back (`original_id`).
- With no record left (the audit log is pruned), a row whose own origin is `rule`
  is automation's and any other row keeps its category, because replacing a
  person's choice is the one wrong answer.

**Split entries.** An account line of the entry can match that account's own bank
row before or after the entry itself is matched. That match follows the line onto
the bank row with its date, amount and clearing state, and returns to the reopened
entry's line on undo. An entry whose lines come only from the schedule's template
reopens flat, and matches on lines first made on the bank row are released.

**Undo** releases the match, however it is reached. The entry reopens as a fresh
row in the same slot, with its earlier public ID, status, amounts, lines and
estimate marks, and can be matched again. When a person or an agent undoes an
occurrence's match, that is also a rejection of the pair (5.8): no pass makes or
proposes it again, and another bank row still can match. Undoing that rejection
proposes the pair on the reopened entry. A match released for any other reason, such as a
voided or unlinked bank row, is no rejection.

The bank row gets back what the match changed, field by field. One a person or an
agent chose is never replaced:

| Field | Goes back | Stays |
|---|---|---|
| Category, lines or transfer | to the category the row had before, in place of what the match gave | when a person or an agent chose the category, before the match or on the pending row, or changed the category or the lines since |
| Payee | to the payee the row had before, when the match changed it | when a person or an agent chose the payee since, taking it off included |
| Memo | removed, when the match gave it | when someone has changed it since |

- A reviewed edit (4.5) that was undone chose nothing. An edit changed back by
  another edit, as the register's Undo after a category change does, is a choice.
- A choice on a pending row counts for its posted row.
- A payee the row no longer has from the match is left alone.
- A payee that goes back alone leaves the category's source as it was.
- Neither goes back when the bank row is no longer live, and no category goes back
  when the match recorded no earlier one.

Undo is refused while a transfer the match made still carries a linked row: that
row is unlinked first.

### 5.10 When the bank row changes

A match may name a row the bank later replaces or drops. A void row matches
nothing, so the match moves or ends.

| What happens to the bank row | Confirmed match | Machine's proposal | Returned proposal |
|---|---|---|---|
| Corrected | stays; the line carries it | stays; decided on the current row | stays |
| Pending posts as a new row | carried to it | withdrawn; the entry is decided again at once | proposed again on it as `returned` |
| Linked into a transfer the entry covers | carried to it | withdrawn; decided again at once | proposed again on it as `returned` |
| Pending vanishes from the feed | released; the entry is due again | withdrawn; the entry waits for the next pass | withdrawn |
| Pending voided by a person | the same | the same | withdrawn |

- A carry keeps the variance, and a machine's proposal on the posted row gives way
  to it.
- The match is released instead when the posted row already matches another entry,
  is a trade's cash, or is not the transfer the match made. If another writer
  merely holds the posted row, the next pass makes the match on it whatever the
  score, because the decision was already made.
- A returned proposal needs no score to follow its row: only a person closes it
  (decision 220). If the new row cannot take it, the entry is decided as any
  other.
- A confirmed match to an entry the new transfer does not cover stays as decided.
- An occurrence keeps its pin here: the bank row changed, not the occurrence.

**What an estimate learns.** An estimated schedule learns from confirmed matches,
each read once at the posted row its bank line leads to now, as one amount from
the schedule account's side. A pending row is provisional and a void row matched
nothing, so neither counts (decision 69). The estimate moves, and
`recurring.price_changed` fires once per schedule, when the row posts, whoever
posts it.

### 5.11 Linking transfers

A transfer usually arrives as two one-sided bank rows. Two rows can be a pair when
they have exactly opposite amounts, on two different open accounts, in one
currency, within a window of days.

The rows considered are the current one-sided rows of the bank lines whatever
their category, manual rows (below) and held rows (5.13). Never a corrected
original, a split, a void row, a trade's cash, a row on a closed account, or a row
with a live match to an entry that is not a transfer: a bill's payment never
leaves its bill. Credits that read as income, such as a refund, a dividend or
interest, are left out of the candidates and cards.

**Which pairs link on their own.** All of these must hold:

- `auto_match` is `when_certain`.
- Both rows are **posted**. A pending row comes back from the bank as a new row,
  and linking it first would count that side twice.
- Neither row has a category a person or an agent chose, which an unconfirmed link
  would discard.
- The pair is **the only fit both ways** (decision 205), counting pending rows,
  manual rows and waiting sides. A pending row whose posted row is already here is
  the same bank line, not a second fit. Two fits are two recommendations. A link
  already made is not undone when a second candidate arrives.
- The pair has not been unlinked or rejected.
- Something names it as a transfer. The first that applies is recorded as the
  link's **signal**:

| Signal | Condition |
|---|---|
| Transfer rule | an active `transfer_link` rule covers the pair and its window (5.16) |
| Named account | a categorize rule's `[account]` answer on one row names the other's account |
| Name | either row's text has a transfer word as a whole word (`transfer`, `xfer`, `tfr`, `payment`, `pmt`, `pymt`, `autopay`) or the other account's name |
| Schedule | an occurrence of an active transfer schedule covers the pair (5.13) |

An `[account]` answer that names a different synced account stops the link. An AI
answer changes nothing about whether two rows may link (§11).

**A link the import file names** needs none of these signals and is not held to
the only fit both ways. When a file books one side of a transfer and names the
other account, that row links with the nearest opposite row there inside the
household window, before the pairs above are considered. The other conditions
hold, and a held row is never taken (§7.2).

**The stages.** Each stage sees only the rows the stage before left without a
partner, so a wider window never changes what a narrower one decided:

| Stage | Reach | Links on its own | Otherwise |
|---|---|---|---|
| 1. Household window | `transfer_window_days` | yes, with a signal | every fit is a candidate, nearest first |
| 2. Rule window | a transfer rule's wider window, for its accounts only | yes, on the rule's signal only | every fit is a candidate |
| 3. Recommendation band | 7 days | never | one partner per row, posted rows first |

A person or an agent can link any two rows whatever their dates (decision 195). An
`[account]` category they set looks for the other row only inside the household
window (§3.3).

**What a link does.** Two one-sided rows become one transfer, and the originals
are voided under it; no balance moves. **Unlinking** restores each row with its
bank line, category and memo. It voids a transfer the link made, releasing any
match on it, and leaves one that a row had joined with that side waiting again.
The pair never links on its own again.

**Manual rows** (decision 242). A row a person or an agent entered, posted,
pending or still open, can be a side when no bank row is behind it. A person's
correction of a bank row is a bank row, not a manual one.

- It is offered, never linked, with one exception: a posted manual row links on
  its own in a pair an active transfer rule covers. The rule is that person's
  decision, so there it also overrides a category they chose.
- Two manual rows that both still wait for the bank never pair, since neither bank
  has reported the money.
- An open manual transaction whose own bank row has arrived is left out: that row
  stands for it.
- Linking one that is not posted gives a pending transfer, counted on both
  accounts.

**Unequal sides.** Every automatic path needs exactly opposite amounts. A loan
payment whose two sides differ is linked only explicitly, naming the category that
takes the difference (§3.3).

### 5.12 Waiting sides

A transfer side that no bank row backs waits for one. A bank row joins it when it
has exactly the side's amount on the side's account, within the transfer window of
the transfer's date. **Its text plays no part**: the waiting side already names
the account, the amount and the date (decision 196). The row is voided under the
transfer, which posts when a posted row joins it; a transfer made from a bank row
that is still pending posts only with that row.

- **On its own** only under `when_certain`, for a posted bank row with no category
  a person or an agent chose, as the only fit both ways. Every other fit, up to 7
  days away or inside a rule's window, is a card.
- A pending manual transfer with one sending account takes a row only inside
  `entry_match_days`. Neither a rule nor the recommendation band widens that.
- **Backed** is read from the ledger, not a flag: a bank row was voided into the
  side, or the transfer is itself a converted bank row, on the account it came
  from. A manual row backs nothing, so a side filled by one still takes its own
  bank row. A side never takes two manual rows, nor an open manual transaction.
- A row is never joined to a transfer that its own file import booked. The file
  lists both, and its balance counts both, so they are two movements
  (decision 172).
- A side on an account that sends no rows never closes, so a repeating manual row
  can fit last period's transfer as well as its own pair, and is then a card.

### 5.13 Scheduled transfers

An occurrence of a transfer schedule names two real accounts (§6). **The first
certain bank row, on either account, matches it**, before or after it is entered,
with no wait for the other bank (decision 422). The other account's row joins
later. The exception is a loan or a property with a feed: a one-sided row there is
never a candidate, and can only join the transfer's side (5.14).

| The occurrence is | The first one-sided bank row | The other account's row |
|---|---|---|
| planned | matches it when 5.7 lets the match happen on its own, and is otherwise proposed. Either way the row is held, unless the match makes it the transfer (5.14). | links with the held row; the match is carried to the transfer |
| entered | joins its waiting side as the first receipt and sets the amount, when it is certain (5.7), dated within `match_days`, and may join on its own (5.12). Here being certain takes the place of the exact amount. | joins the other side at exactly that amount |

A bank transfer already linked between the two accounts matches the occurrence
whole, planned or entered: it keeps its rows and identity, and the entry is voided
under it. So does one for a pending manual transfer with no bank row yet
(decision 303). An entry that already has a receipt takes no second bank transfer.

**A held row** pairs only with a row on the occurrence's other account and never
joins another transfer. Two held rows do not pair, unless both hold only machine
proposals for scheduled transfers. A linked transfer matches one entry and nothing
else. Categorization leaves a held bank line alone, its posted successor included.

**An occurrence as a signal.** An occurrence covers a pair with its two accounts
and direction, both rows inside the transfer window of its date, and exactly its
amount; for an estimated one, any amount its amount option accepts. If the
schedule lists bank texts, one row must have one of them.
Unlike a transfer rule it needs no confirmation, because it cannot reach history:
it covers one link, while it is open or for the very row matched to it, and that
link matches it. It is a signal for pairs in the household window only, never for
a join.

**A row the join refuses.** On an entered scheduled transfer, a one-sided bank row
in that side's direction that the join does not take is judged like a planned
occurrence's candidate, and only ever proposed (decision 396). A payment that
changed by cents is a `price_changed` card.

- A row of exactly the side's amount is a candidate only when no other receipt can
  come, because the other account sends no rows. With two sending accounts the
  other row will come, and a proposal would block the join.
- Under `recommend`, where nothing joins on its own, that only receipt is proposed
  even when the join would have taken it.
- An entered transfer competes for every one-sided row it could take. A row that
  meets one transfer's criteria is no question because another would only be
  suggested it, and a row near two transfers is one `ambiguous` card.

**Two receipts, one card.** Under `recommend`, two bank rows that are the two
sides of one entered transfer are offered as one pair, without a card for either
alone. Accepting it matches the occurrence once, at the bank's amount. When the
pair could be either of two occurrences', the earlier takes it (decision 404).

Posting a transfer by hand leaves the bank row behind a side pending: it still
follows the feed to its posted row, whose date gives the cleared mark. An
automatic match waits for the next pass if the bank row, or the occurrence's date
or amount, changed after the pair was scored.

### 5.14 Accounts that send no rows

An account sends its own rows when it has a feed and is not a loan or a property.
A loan's or property's feed reports a balance, and a lender may split one payment
into two rows or send none, so nothing on such an account waits for its bank row
(decision 406).

When a scheduled transfer has one sending account, the bank row there is the only
receipt there will be. It is not held: the match makes it the transfer. Its
category side moves to the other account at the bank's amount, and the entry is
voided under it, whether the match was accepted, explicit, automatic or carried to
a posted row. Undo turns the row back, with the category it had, whoever chose it.

A one-sided row on a loan or a property with a feed is never matched to a
scheduled transfer. A lender's row of exactly the amount still joins the
transfer's side; its other rows stay the lender's, and the balance follows the
figure it reports (§8). To record interest, the payment is a split (§3.3).

**A rule's `[account]` answer** links the row at once when the other account's row,
or a waiting side for this row, is already there and the pair passes 5.11 or 5.12;
under `recommend` it waits for approval. It never writes a side on a synced
account, but waits for that account's own row (decision 244). It is also refused
when the row or its counterpart has another fit, when the target holds a manual
row that fits, or when the counterpart was rejected or unlinked. Converted anyway,
the row would put a second copy of the money on that account.

What follows a refusal depends on the target, not on the reason:

- **A synced account in the row's currency:** the row stays as it is. Neither payee
  memory nor the model is asked.
- **Any other target:** the answer counts as none, and the next categorization step
  is asked (§11.2).

### 5.15 Transfer candidates and cards

**The candidate list** is every pair the stages of 5.11 and 5.12 find that has not
linked, with its open card. It is a pure read, limited if asked to one account,
one row, or pairs whose newer row is at most `lookback_days` old. It pairs only
the amounts its answer can have, which gives exactly the whole ledger's pairs of
them. A cache was rejected: nothing versions the ledger, and a write changes the
answer (decision 377). Saving a new row answers with its nearest three candidates,
and a person can ask for one row's nearest five partners at any distance.

**A card** (`transfer_pair`, §6) is filed only by the engine, after each linking
pass and again after categorization. A pair gets one when:

- its newer row is at most 60 days old. A card already open does not expire;
- neither row is pending at the bank, since the bank will send it again. A manual
  row, or a pending transfer still waiting for its bank row, is not such a row and
  does not wait;
- the two rows have a transfer signal, or at most one of them was filed under a
  category by a rule, a person, an agent or a schedule's line (decision 401).
  Payee memory and the AI do not count, since they file nearly every row. A
  household whose rules file both sides of a payment that has no signal gets no
  card.

A card is withdrawn at the next filing when its pair no longer qualifies. Its
event, `transfer.candidate`, is emitted once per pair of bank lines.

**A register row shows only its stored card**, never a pairing of its own
(decision 417). A snoozed card, or one whose other row is void or replaced, is not
shown; of two cards the closer in date is. A one-sided bank row without a card
lets the person search for its transfer across its whole history.

**Rejection and unlinking are remembered** by bank line, so a correction, a
pending that posts or an unlink never makes the pair new, even while a posted row
and the pending it replaces are both live. The memory binds every automatic path:
links, joins (also to a transfer converted from the other row), a machine's
`[account]` answer, the candidate list and the cards. Both rows stay free to pair
with others. Any candidate can be rejected, with a card or without; only an
explicit link brings the pair back.

### 5.16 Transfer rules

An active `transfer_link` rule declares that two accounts exchange transfers
(decision 46). It replaces **only the signal test** of 5.11, and gives its pair
its own window. Exact opposite amounts, posted rows, the only fit both ways, and
rejection and unlink memory still apply.

| Option | Effect |
|---|---|
| `window_days` | 0 to 14, default the household's. A narrower one narrows what the rule vouches for; a wider one adds stage 2. The cap covers a slow transfer over a holiday and is at most half the shortest month, so a monthly transfer's row can reach only one occurrence of the other (decision 66). |
| Payee scope | at least one row's payee is in the named payee's alias group, read when the rule is, so a rename keeps the rule in scope |
| Payee prefix | at least one row's own payee starts with the text, ending on a word boundary (decision 236); never together with a scope |
| `amount_exact` | the pair has exactly this amount |
| `effective_from` | the outgoing row, or the joining row, is dated on or after it |

Rules of this type have no order: a pair is covered if any active rule covers it,
with the widest window among them.

**The count must be confirmed.** A rule reaches all live history, and a link moves
no balance, so the drift check (§7.3) can never notice a bad one. Activating a
rule therefore requires confirming the number of links it would make now. The
preview, the count and the pass share one selection, and the confirmed links are
made at once whatever `auto_match` says. Editing an active rule asks only for the
links the edit adds, and saves directly when it adds none.

**Split lines.** A rule on a split's own account and an account line's account
also covers that line and a bank row there, by the split's date and either payee,
inside both the rule's window and the line's own (§3.3). It matches only as the
only fit both ways and under the split step's other conditions, and counts in the
rule's number.

A rule's links are read back from their audit records; nothing else stores them.
Unlinking undoes one link and leaves the rule.

### 5.17 A link offers its rule

Purser keeps no hidden memory of the transfers a person confirms. Every action
that links two existing rows, or a bank row to a split's account line, can create
the rule in the same step (decision 241).

- **The draft** names the two accounts and a payee: the outgoing bank row's, else
  the incoming one's; the bank row's beside a manual one; the split's for a split
  line. It uses the payee's stable prefix when the name carries a changing
  reference (§6), else its alias group, or the whole pair when there is no payee.
  It starts at the earlier row's date and takes the pair's gap as its window when
  that is wider than the household's, up to 14 days. A link with unequal sides, on
  one account, or of several split lines at once has no draft.
- **It is preselected** when the draft has a payee, no rule covers it, no active
  transfer schedule is on the pair, and it would link another pair now or that
  payee was linked on this pair within the detection lookback (§6).
- **The rule is created active**, unless a rule that is not archived already
  covers the payee on that pair; the answer then names that rule.
- **Earlier pairs are a separate choice.** A rule that also links them has no
  start date. The person confirms their count, and a wrong count refuses the whole
  request, the link included. Later pairs are left to the ordinary pass.
- An agent that links without asking for a rule is told whether the movement
  repeats and what the rule would say.

### 5.18 Rules over history

A `categorize` or `rename` rule reaches existing rows only through an explicit
apply to history. It covers every live row, however many there are, because a
retroactive rule that silently stopped would be wrong. Its dry run and its commit
select alike, before anything is written. The one way they can differ is an
`[account]` answer whose counterpart an earlier row of the same run took; that row
is skipped, like any answer 5.14 refuses.

The preview of a rule's conditions covers all history when they include text and
the search text cache is ready (§9). Otherwise it is a sample of the newest 5,000
live rows and says so.

### 5.19 Concurrency

Matching, syncs and people act on the same rows at the same time. The guarantees
are:

- A bank line matches one entry, and an entry has one live match, whichever row of
  the line each request names.
- Every decision reads its state after taking its locks. The second of two
  decisions on one match is refused as already decided, never overwritten.
- A void or restore of a bank line and a match on it exclude each other.
- **Automatic writers never wait.** A row someone else holds is left for the next
  pass, so one busy pair never stops a pass. The one exception is the feed voiding
  a pending row, which must happen.
- A rare deadlock leaves nothing half-written: a person's request answers 409 and
  can be tried again, and a job runs again.

Locks are taken in one order: accounts (level 0), the entry (1), the bank line
(2), match rows (3), the balance watermark (4). A path may skip a level but never
waits for an earlier one while holding a later one. The head of
`purser/matching.py` holds the full protocol.

### 5.20 Register views and clearing marks

**Views** are filters over the ledger, not stored statuses:

| `status` | Lists |
|---|---|
| `hand_entered` | manual transactions, on any date |
| `unmatched` (**Not cleared**) | through today: manual transactions (a pending one only on an account with a feed), transfer sides, those of pending manual transfers included, and split lines waiting for their bank row, and every counted side with no bank row behind it. Bank pendings are included when the account's online balance leaves them out. |
| `upcoming` | entries still `expected`, other than the manual transactions in **Not cleared**: planned occurrences, uncleared import rows and manual transactions dated ahead. Also pending and posted rows dated after today. An entered occurrence is pending, so it is not here. |

The stored statuses keep their meaning: `expected` lists every open entry not yet
entered or recorded as pending. The register's default is pending, posted and
`unmatched`. With a real account named, only that account's side counts. A row in
**Not cleared** says whether it waits as a manual transaction, a transfer side or
a split line; the waiting split lines are the ones the sync holds back (§3.3,
decision 306).

**The clearing mark** belongs to each account's side of a row, because each bank
confirms only its own (decision 246):

| Mark | Meaning |
|---|---|
| Cleared, with a date | a posted feed row is behind the side, or a stored mark (5.21) |
| Pending | the bank has the row as pending |
| Not cleared | nothing from the bank is behind the side |
| None | an account that is not synced, file history, rows before the feed began, opening and starting balances, adjustments, voids, future rows |

The evidence follows corrections, links and unlinks. Posting a row by hand is not
bank evidence. A file row gets a mark only if its bank later confirms it.

**Reading what is not cleared** (decision 434). The balance summary and **Not
cleared** classify only the account's sides in `clearing_open`: those whose
clearing is not settled. A side is settled when the bank cleared it, when a person
marked it and no row but its own earlier revisions has its public ID, or when it
never gets a mark for a reason of the row's own (file history, a securities trade,
an opening balance or adjustment, a void or corrected row). So a read costs what the open sides cost and does not grow with the
account's history.

- **A side comes back by trigger**, in the transaction of the write that can change
  what its clearing is read from, whoever writes: `clearing_reopen*` on
  `transactions`, `postings`, `events`, `matches`, `cleared_marks`, `audit_log` and
  `accounts` (migration 0149 lists the columns and event types). A write to one row
  reopens the sides of every row its bank line lives on in. A new input to
  `clearing.classify` that can take a "cleared" away needs its write added there.
- **A side leaves only through `clearing_open.settle`**, after a sync's passes, after
  a file import and nightly. It drops a side only at the `version` it read, so one
  that a write reopened meanwhile stays, and it skips a side a writer holds. A side
  left in by mistake costs time and never changes an answer. Until `settle` has read
  new sides (after an upgrade or a large import), a read costs more and answers the
  same.
- **The nightly recheck** reads every live side that is not in the table, puts back
  the unsettled ones and logs them. It holds nothing while it reads, writes one side
  per transaction and gives up in a tenth of a second when a writer is in the way,
  so it never ends a person's write; it logs the sides it gave up on, which the next
  night tries again.
- **What the triggers do not see** hides a row until that recheck: an update of
  `cleared_marks` or of `transactions.stable_id`, `TRUNCATE cleared_marks`, and
  writes under `session_replication_role = replica`. The app does none of these. One
  race does the same: a mark is being taken away, not yet committed, while its row is
  corrected and `settle` reads the replacement.

**What a row shows.** An occurrence, and the bank row matched to one, name their
schedule and its cadence, say whether the row paid it or is expected from it, and
say when the person edited the occurrence. A row's second line is the person's
memo, never the bank's text (§4). A suggestion is always "Recommended" split,
match or transfer, with a preview of what accepting it does: the row as it will be
recorded, any difference already placed (§6). A row with a proposed match is never
also recommended a split.

**Paging** (decision 449). `offset` pages any list. `next_cursor`, given back as
`after`, reads the rows that follow a page: an opaque text holding the last row's
place in the register's order (`balances.RegisterPosition`: date, `created_at`,
id). The rows above are never read, so a page deep in a long history costs what the
first does, and a row added above the cursor neither repeats nor hides one. With
`after`, `offset` counts from the cursor and `total` is null (the first page has it).
A cursor is a place in the default order: under any other `sort` or `direction`,
`next_cursor` is null and `after` is a 422, and pages go by `offset`.

**Sorting** (decision 451). The default is the register's order, newest first. `sort`
(`date`, `amount`, `category`, `cleared`, `payee`) and `direction` (`desc` or `asc`)
order the same rows by the value a client shows in that column. `balance` stays the
balance after the row in date order.

- **Ties and gaps.** Ties are newest first in either direction and end at the row
  id, so pages neither repeat nor skip a row. A row with no value in the column
  comes last in either direction.
- **`amount`** is the signed figure an app lists: an account's side, or with no
  account named a transfer as money out, the rule the selection totals use. It
  compares bare numbers and never converts or separates currencies.
- **`category`** and **`payee`** go by name, case and accents aside; categories of
  one name go by path. A category is one a person can see, so these have none: a
  split; any transfer, a loan payment with its interest line included; and a row on
  a system account (a value change, money put in, a starting balance, trade cash, a
  merge's record), which an app labels itself. A row with no payee has no value
  though an app shows its bank text or "Transfer to X" there.
- **`cleared`** has three groups: not cleared, pending at the bank, every other row.
  Telling a cleared row from one with no mark would mean classifying the history.
- **What it costs.** The database reads one key for every selected row and loads only
  the page's. What SQL cannot order (an encrypted payee, a folded category name, a
  clearing that is worked out) reaches it as ranks (`purser/ledger/tx_sort.py`).

In the web app, the headers Date, Payee, Category, Amount and Cleared of an
account's register and of Transactions sort. The first click gives the newest, A to
Z, the largest amount, or what is not cleared; the next one turns it around. The
address carries the API's `sort` and `direction`, as it does the filters, and the
list pages by offset. The app orders nothing itself. Under any order but date the
Balance column is empty: a balance after a row in date order would read as wrong
beside its neighbours. A selection does not change (decision 452).

**What a page costs.** A page's reads follow the rows on it, never the ledger or the
audit trail. Every lookup by row id names the columns its index leads with
(`audit_log` needs `entity_type`), the open manual transactions join the default
view without a count per row, and the parts of a page that walk the same correction
chains share each step for the one request (`lineage.steps_read_once`; the route
only reads, so no step can go stale). Only the count and the offset grow with the
history.

**What a selection adds up to.** `POST /transactions/selection/totals` (`read`
scope, audited as a read) answers the count, the total per currency and the number
of rows with no amount to add, so a client computes no figure (§2.6). The
selection is a list of ids, or every row the list's own filters select less the
excluded ids; the totals and the list take their filters from one declaration, so
they cannot disagree. A row counts once, by the amount the list shows for the
same account (§3.3): a split by its whole amount, a transfer by the account's
side or, with no account named, as money out, which is how every app lists it
(the API's row carries the amount moved, §3.3). A void row is counted among those
with no amount and never added, though a voided pending still shows its amount
(decisions 432 and 437).

In the web app, **Select** on an account's register and on Transactions adds a
checkbox to each row, one in the header for the page shown, and Select All for every
row of the view on all its pages, sent as the view's filters less the rows taken
out. One line above the table, kept in view while the page scrolls, says how many
are selected and the total of each currency, both from one answer of the route. It is asked again once
ticking pauses and after any change in the ledger. Paging and sorting keep the selection;
changing the view or a filter clears it, since other rows are listed. Selecting only
adds up: it offers no action on the rows (decision 436).

### 5.21 A person's cleared mark

A person, an agent or a reconcile (§3.7) can mark a **posted** side cleared when
the bank will never send its row (decision 392). Cleared has one meaning
everywhere: in the bank's balance. A marked side leaves Not cleared, the balance
summary's difference, and the inputs to the drift check and the starting balance
(§7.3).

- Bank evidence comes first, then the mark.
- Refused, with the way out: a pending row, a manual transaction and a waiting
  transfer side, which clear when their bank row arrives; and a waiting split
  line, which also clears when the person keeps it (§3.3). A side with no mark at
  all has nothing to mark.
- The mark follows the transaction's public ID through corrections and is read
  only on a posted row. It can always be taken away. Only a change is audited.
- One mark clears one row. Deleting an account can leave several rows with one
  public ID on another account; the mark clears the newest that is not a reversal,
  the row that ID opens, and the others stay not cleared.

### 5.22 Late bills and unmatched entries

An open entry is **late** from the day after its date. A manual transaction dated
on or before the day it was entered is late only after the grace of
`entry_match_days` + 2 days: a bank row at the edge of the window still matches,
and it reaches the feed after its own date. The day it was entered survives an
undone match, so an undo never restarts the wait.

Needs attention (§10) lists a late row as one of two things, because they need
different answers (decision 232):

| Listed as | Rows | What is missing |
|---|---|---|
| **Late bill** | a planned occurrence, an uncleared import row, a manual transaction planned ahead | the payment |
| **Unmatched entry** | a manual transaction entered after the fact; a pending manual transfer that no bank row backs (decision 447); an occurrence entered on its date that is older than the grace and still waits for a bank row on an account with a feed (decision 398) | the bank's row |

Neither lists a row that a proposal holds, or one with a reminder for a later day.
An entered occurrence that no bank row can come for is never listed: the entry is
the record. The unmatched report covers both directions, with ages: entries with
no bank row, and bank rows with no entry. Its `late` flag and the `bill.late`
event cover both kinds above, but give an entered occurrence no grace.

A pending manual transfer is not a manual transaction, so it has no grace: one
that no bank row backs is late from the day after its date. It already counts on
both accounts, so what is missing is its bank row, not a payment. It is counted on
the account the money leaves, and also appears in **Not cleared** for each side
that waits.

### 5.23 Late bill actions

A person acts on a late row where it is listed. Each action locks the entry and
reads its state again. If something else has decided it, the action changes
nothing and answers 409 (a plain message over MCP) with what became of the entry:
matched, posted, skipped, cancelled, removed or changed. The rule lives in
`purser/expected.py`; the routes are under `/expected`.

| Action | Available | What it does |
|---|---|---|
| **Find payment** (`link`) | an account with a feed | lists the posted bank rows an explicit match would accept and matches the chosen one, at any distance in amount or date |
| **Mark paid** (`settle`) | no account of the entry has a feed, it is not an entered occurrence, and no proposal holds it if it is a planned one (§4.3) | posts the entry itself, with the actual amount and date if they differ. The direction cannot change and the date cannot be in the future. |
| **Change expected date** | a planned occurrence or late bill | moves this occurrence only. It keeps its slot and is pinned, so the schedule neither moves it back nor fills the slot again; the forecast and the matcher use the new date. |
| **Skip** or cancel | the same | voids it. The series goes on, a one-time schedule is finished, a one-off entry is void. |
| **Remind me tomorrow** | the same | hides it from Needs attention until the next ledger day and changes nothing else |

- Find payment searches the automatic window first, then 30, 90 and 365 days, and
  shows at most 25 rows: exact amounts first, then by score. It lists rows the
  person rejected earlier and rows that fail the bank payee rule, because neither
  binds a person's choice. The ranking proposes nothing.
- **Mark paid in the register** is offered on every `expected` entry, and on a
  pending one on a single account that waits for its bank row, except an occurrence
  entered as a split. On an account with a feed, or for a transfer whose other
  account has one, it opens a list of bank rows to match. Otherwise it posts the
  entry as it stands.
- **Post** (`POST /transactions/{id}/post`) changes no amount and checks no date. The
  register offers it on a pending row a person or an agent entered that is not
  waiting for its bank row, a pending manual transfer included.
- **Post is refused** where the bank's row would count the money a second time
  (decision 441). An `expected` entry is refused as Mark paid refuses it, with the
  same message: one of its accounts has a feed, or a proposal holds the planned
  occurrence. A pending entry is refused while it waits for its bank row: a manual
  transaction or an entered occurrence whose own account has a feed, or an entered
  scheduled transfer with a waiting side on an account that sends its own rows. The
  person finds and matches that row instead.
- For an entered transfer, Find payment lists the bank transfers between its two
  accounts and the one-sided rows of 5.13.
- An unmatched entry offers one of these actions: Find payment, or Mark paid for a
  manual transaction or a pending manual transfer when none of its accounts has a
  feed. An entered occurrence is
  listed only while a bank row can still come, so it always offers Find payment. An
  unmatched entry is otherwise corrected or voided like any transaction, and an
  entered occurrence can no longer be skipped or moved (§4).

## 6. Schedules & forecasting

This section covers how Purser describes money that is expected to move, how it
finds such patterns in history, the inbox that holds its suggestions, and the
forecast built from all of it. The central rules:

- **The schedule is the rule, the occurrence is the row.** A rule edit changes
  only occurrences nobody touched; a person's edit of one occurrence stands.
- **Each slot is filled once.** A slot with an occurrence of any status, skipped
  and matched ones included, never gets a second one.
- **Purser suggests and a person or an agent decides.** Detection never creates a
  schedule.
- **An estimate says it is one.** Amount and date carry their certainty
  separately, and history alone confirms neither.
- **The forecast is deterministic** and explains every move it makes.

| Term | Meaning |
|---|---|
| **Schedule** | The durable rule: an account, who it is with, a cadence, an amount, and options. |
| **Slot** | One date the rule produces (`occurrence_date`). An occurrence moved to another date keeps its slot. |
| **Occurrence** | The transaction that fills a slot: *planned* (`expected`), then *entered* (`pending`), then matched to its bank row (§5). |
| **Projected slot** | A slot with no transaction yet. The forecast works it out from the rule. |
| **Pinned** | Set by a person or an agent. The rule no longer changes the occurrence. |

Rows, matches and proposals use the terms of §5.1. `purser/schedules.py` owns
schedules, occurrences and the forecast.

### 6.1 The schedule

- **Kind.** A schedule is flat (it books to a category) or a transfer (it names
  the other real account), never both. Its accounts are open, real and of one
  currency.
- **Label.** A schedule is entered as a payee and a memo. Its name is derived: the
  memo, else the payee, else the other account's name. A flat schedule needs a
  payee or a memo; one with only a memo uses its label as its occurrences' payee.
- **Status.** `active`, `paused` or `ended`. Ended is final.
- **Source.** `manual`, `detected` or `agent`. It is provenance and changes
  nothing else. An agent may read a bill and create the schedule through MCP; the
  server never parses email.

**Cadence.** The rule is an RFC 5545 RRULE anchored on the stored `dtstart`, and
it is the one source of truth for when the schedule happens and ends.

- `FREQ` is `DAILY` or coarser. `EXDATE` and `RDATE` lines may follow the rule.
- **End date.** `ends_on` is the rule's `UNTIL`, read at day resolution and
  inclusive. Setting it replaces an `UNTIL` or `COUNT` and keeps the rest of the
  rule. An `RDATE` after the end still happens. An end before `dtstart` is
  refused.
- **Once.** `once` needs a `dtstart`, stores `FREQ=DAILY;COUNT=1`, and is refused
  with a rule or an end. Any rule with `COUNT=1` reads as once and counts zero in
  monthly totals. Its date may be in the past; the occurrence then waits as late.
- A client sends the rule only when the person changed the cadence, and keeps the
  parts it cannot show. A rule its picker cannot write exactly opens as custom.

**Amount and date.** `amount_type` and `date_type` are each `fixed` or
`estimated`. A fixed amount is required. An estimated one has a basis:

| `estimate_basis` | Amount |
|---|---|
| `last` | the latest matched amount |
| `rolling_avg_3` (default), `rolling_avg_12` | the average of the latest 3 or 12 |
| `counterparty_balance` | transfers only: the other account's reported balance, to pay a card in full. Nothing owed means no occurrence until something is owed again. |

Estimates read posted bank rows only (§5.10), one amount per match, from the
schedule account's side. With no matched history they use the schedule's own
amount. A card payment can be sized from its statement instead (6.7).

**Matching criteria.** A schedule's payee is what its transactions are called
once they are matched. How the bank's row is found is a separate matter, the
schedule's matching criteria: the bank's text (`payee_match` with
`payee_match_texts`), the amount (`amount_match`) and the date (`match_days`). They
alone decide which bank rows match an occurrence without asking (§5.5, §5.7), and they
belong to the person, in plain sight on the schedule (decision 440).

| `payee_match` | The bank's text agrees when |
|---|---|
| `automatic` (default) | it has the payee's words, as a run of whole words; on a flat schedule with only a memo, the memo's |
| `contains` | it has any of 1 to 10 texts, each as a run of whole words, or also inside a longer word when marked `anywhere` |
| `equals` | the one text is the row's whole payee or description |

A transfer with no payee has no words of its own to look for. Under `automatic` the
text must name the transfer (decision 422): the other account's name, or, on the
account the money reaches, a transfer word. A transfer already linked between the
schedule's two accounts agrees without either, and one linked to another account
never does.

The bank's text is a row's payee or its description, and either is enough; a linked
transfer has the text of each original row. Both sides are compared without case,
accents or punctuation. A text has at most 200 characters and needs a letter or a
digit; `anywhere` needs four, since a shorter one is inside almost any text.
Purser refuses a text that breaks these limits, `contains` with no text, and texts
sent with `automatic`. The list is stored encrypted.

The amount agrees when it is in the same direction as the expected one and inside
the amount option; the date, when it is at most `match_days` from the due date.
`core.criteria.check` answers the three separately.

*Trying them.* `POST /schedules/match-preview` holds an unsaved schedule against the
account's bank transactions of the last 180 days (the newest 500 at most) and says
for each which criteria agree. It lists 50: those that match first, then those whose
text agrees, then the newest. A transaction is compared with the due date nearest to
it on the repeat rule, followed back before its start so that a schedule beginning
next month can be judged on last month, and with one amount: the fixed one, or the
estimate as it is now. The answer carries that amount and the range the option
accepts, so no client works out money. A row that is already matched is read as the
bank sent it, not by the payee the match gave it. It stores nothing and is not a
matching pass: contention (§5.6) and rejected pairs play no part.

*Adding a text.* When a person or an agent matches an occurrence to a bank row, by
hand or by confirming a proposal, the answer says whether the bank's text agreed
with the schedule as it is now. When it did not, the answer names a text to offer:
the first run of the bank's words without a digit, since numbers change from one
payment to the next. That text is a starting point: it can be words every direct
debit has, so the person or agent can change it to what names the payee before
adding it. Accepting adds it to the list in one write (`add_payee_match_text`), and
the rule becomes `contains`. It keeps the payee, or the old text, as the first
text; on a transfer without a payee, the other account's name. There is no offer for a schedule with no occurrence left to match (a one-time
schedule, once matched), a full list, or a text that is all numbers.

*A tolerance.* When a person
confirms an occurrence of an active schedule that takes only the exact amount, the
answer may offer a tolerance: the smallest of 1, 2, 5, 10 or 25 percent that its
last six differences fit. It needs two confirmed matches and a household that lets
matches happen on their own, and is never "any amount" for a fixed amount.

**Entering.** `autopost_policy` is `auto_post` (default) or `wait_for_match`
(6.4).

### 6.2 Occurrences

**Materialization.** Active schedules get planned rows for the next 60 days: daily
at 07:00 UTC, and when a schedule is created, edited or resumed. The pass is
idempotent on the schedule and slot across every status. A repeating rule starts
from today and never fills past slots; a one-time rule starts from its own date. A
closed account gets none, and an estimate of zero creates no row.

What a person or an agent can do with one occurrence:

| Action | Effect |
|---|---|
| **Override** | An edit of a planned occurrence's amount, date or category pins it. A transfer moves both legs (§3.3). A payee edit is a label and does not pin. |
| **Reset** | Returns a planned occurrence to the rule and clears its pin, evidence and recorded statement. When the rule no longer produces the slot, or estimates nothing, the occurrence is voided and the slot released. An occurrence that no longer has the rule's accounts is released and its slot created again. Needs an active schedule, open accounts and write scope. |
| **Skip** | Voids a planned occurrence and keeps its slot filled, so it does not come back. |
| **Find payment** | Matches it to a posted bank row the person picks, on an account with a feed (§5.23). |
| **Mark paid** | Posts the occurrence itself, where none of its accounts has a feed (§5.23). This is not a match. |

What a change to the schedule does:

| Change | Occurrences that nobody pinned or confirmed | Pinned or confirmed |
|---|---|---|
| Cadence or amount edit | slots the rule no longer has are voided and released, the others are re-estimated, missing ones are created | kept |
| Category or other account changed | all planned ones are released and created again | kept |
| An estimate moves | follow it | keep the pinned or confirmed value |
| Pause, end | released; resuming a paused schedule creates them again | kept |
| Renamed, or another payee | relabeled | relabeled |

- **Released** means the void row gives up its slot, so a later rule can fill it.
- A rename changes only a label that still equals the old one. A label someone set
  on the occurrence stays (decision 79).
- An entered occurrence keeps what it captured (6.4).
- `next_due` is a cache of the earliest live occurrence, late ones included, else
  the next free slot. Every write to an occurrence refreshes it.

**Finished.** An active schedule with no live occurrence and no free slot after
today ends on its own, audited with the reason `finished`. A late occurrence that
is still waiting keeps it active. An ended schedule cannot be edited or resumed,
but undoing a match still brings its occurrence back.

### 6.3 Certainty

Each occurrence says whether its amount and its date are `estimated` or
`confirmed`, independently (decision 108). It is an annotation on the transaction,
not another kind of row.

- **Starting point.** What the rule declares: `amount_type`, `date_type`, and
  whether the amount is sized from a statement cycle. A schedule accepted from
  detection counts as declared like any other.
- **Evidence** confirms or doubts one dimension of one occurrence. It names a
  source (history, statement, payroll, invoice, approval, user, agent or other), a
  note and an as-of day that is not in the future. History cannot confirm. Writing
  needs write scope, and never posts anything or touches another occurrence.
- **A new value.** Evidence addressed to a planned occurrence by its transaction
  may also change the amount or date, without pinning the occurrence. Addressed by
  schedule and slot date it only annotates: a value different from the current one
  is refused, whether or not the slot has a row yet.
- **Protection.** Confirmed evidence keeps its dimension from being refreshed and
  keeps the occurrence when its slot leaves the rule. It does not pin the other
  dimension. If the value later changes, the evidence is shown beside it with the
  value it was for, and the dimension reads as estimated.
- **An override does not confirm**: the dimensions it changed read as estimated. A
  recorded statement confirms the amount only.
- **The original** amount, date, basis and observation window are kept immutable.
  They survive release, rematerialization and undo of a match, and the variance
  shown is the actual against them (positive days mean later). One captured after
  the fact is marked as such.
- Clearing evidence keeps the value. Superseded evidence stays in an encrypted
  history. Undoing a match keeps current evidence; only a reset discards it.
- A proposed match reads `pending_review`, one with a pending bank row
  `matched_pending`, and only a posted one `matched`.
- A call that withholds amounts or descriptions (§9) loses the evidence, the
  original values and the variance too.

**Evidence on a projected slot** (decision 109). A slot of an active schedule from
today to 365 days ahead takes evidence by schedule and slot date, before it has a
row. It makes no transaction and no pin. A fixed amount may be marked estimated
this way for one slot. The first write keeps a snapshot of the projection as the
original; a read never does. Materializing moves the evidence to the occurrence,
and releasing the slot moves it back.

### 6.4 Entering an occurrence

On its date a planned occurrence becomes an ordinary pending transaction, so the
balance shows a bill on the day it is due. §4.3 lists the ways to enter one.

- With `auto_post`, every due occurrence is entered: at 00:00 household time,
  after each matching pass, and when it is created or moved with a date that has
  come.
- With `wait_for_match` it stays planned until someone enters it or its bank row
  matches.
- An occurrence with a live match or proposal stays planned, even when someone
  asks to enter it (decision 304).
- When another writer holds one of its accounts, the automatic pass leaves it for
  the next one, and a request to enter it waits. The request is refused only when
  the schedule's lines were changed meanwhile and name an account that is busy.
- Entering first refreshes an estimate nobody pinned, then captures the schedule's
  matching options, lines and difference rule. Later edits of the schedule do not
  change it.

### 6.5 Split lines on a schedule

A flat schedule may carry 2 to 50 lines, written like a split's: a category or an
`[Account]`, a non-zero amount in the flat form's sign, and a memo. `lines_from`
copies the lines of a split on the same account. A fixed schedule sent lines
without an amount takes their total. An amount that differs from the lines is
allowed.

- **Planned**, the occurrence stays one row in the schedule's category. The
  forecast shows each `[Account]` line on that account, from the current lines.
- **Entered**, it is written as the split. Its account lines are split entries
  that count on their accounts at once and match those accounts' bank rows (§3.3).
- **Matched while planned**, the bank row is split into the lines by whoever
  confirmed the match, automation included.
- **Matched once entered**, the bank row takes the entered split as it is.

A bank row whose category or split a person or an agent chose keeps it (§5.9).

**When the amount differs from the lines.** `on_difference` says where the
difference goes. Account lines always keep their amounts, because each is another
account's money, and nothing is scaled in proportion.

| `on_difference` | Matched while planned | Matched once entered |
|---|---|---|
| `line` (default) | added to the chosen line (below); with no category line, a split card | the same; with no category line in the entered split, one added line to the category `line` would choose among the captured lines, else uncategorized |
| `category` | one added line to the named category; a split card when it cannot be used or there is no category line | one added line to the named category; when it cannot be used, as `line` does with no category line |
| `ask` | a split card, with the difference placed as `line` would | one added uncategorized line, which asks for review |

- **The chosen line** is the category line marked to take the difference, else the
  one the schedule names, else the largest category line in the row's direction,
  else the largest. A line that reaches zero is dropped.
- With no difference the lines are written as they are, under `ask` too.
- An occurrence entered as a flat row (below) gives its bank row that category
  whatever the amount, under `ask` and `category` too.
- A manual split follows the entered column with the rule `line`, and has no
  captured lines to fall back on.
- **When an occurrence is entered** there is no bank amount to ask about. Where
  the planned column would give a card for the difference, it goes on one added
  line to the occurrence's category.

**Lines that cannot be written.** A line's target may have been deleted, closed or
moved to another currency.

- When an occurrence is entered, the line is left out and its amount goes on an
  added uncategorized line. One remaining category line therefore still gives a
  split of two; with no line that can be written, the row is flat and
  uncategorized.
- At a match the bank row gets a split card. So does a planned occurrence with
  fewer than two lines left or more than 50, or with a line account another writer
  holds. The match stands, and a planned occurrence's bank row takes the
  schedule's category.

**The preview** of a proposed match (§5.20) uses the same placement as the match,
so the rule is written once (decision 426). It locks nothing, so a line account
that is busy when the match is confirmed can still give a card.

**Undo** follows §5.9: the lines go while the split the match wrote is still the
row's latest, and the payee is decided on its own.

- An occurrence that was entered, or a manual split, reopens with its lines, and
  the matches on them move back to it.
- One that was planned reopens flat. The matches on the split's account lines are
  undone and not remembered as rejections. One that also matched another split's
  entry is undone whole, so that entry waits again too.
- An open split card from the schedule is withdrawn. A split a person changed, or
  accepted from a card, stays.

**Loan payments.** Marking a loan account's line and its interest category line
with `from_loan_terms` makes entering work out that period's split (decision 301).

- The two amounts together are the payment toward the loan, money out. Entering
  computes the interest for the period ending on the occurrence's date from the
  loan's dated balance, terms and rates (§8.11). The rest is principal, under- and
  overpayment included.
- Daily simple interest counts from the schedule's previous due date when it has
  one; otherwise the contractual one applies.
- The total and the other lines keep their amounts. Zero lines are left out, but a
  zero interest line can still take a difference. When one category line is left,
  as when a payment is all interest, the row is flat in that category; one account
  line left is a split of one line.
- Without loan terms, or when the interest category is no longer the loan's, the
  stored amounts are used.
- A planned occurrence uses the current lines. Marked paid, it is entered first
  (§4.3), so the split is captured. A booked marked payment fills its slot in the
  payoff plan even when its principal is zero or negative.

### 6.6 Transfer schedules

An occurrence of a transfer schedule is a two-leg `expected` transfer. The
schedule account's leg is the amount (negative means money leaves it) and the
other leg is its negation, so it appears in both accounts' forecasts. A transfer
schedule takes no lines. The schedule is itself the signal that links its bank
rows (§5.13). The upcoming bills read the schedule account's leg, so a card or
loan payment is a bill and a transfer into the schedule's account is not.

### 6.7 Card payments sized from the statement

A transfer schedule that pays a credit card can give every slot its own amount
from the card's statement cycle (decision 136). It needs `statement_close_day` on
the card and both `payment_amount` and `later_estimate` on the schedule; without
them the estimate basis applies. A new estimated payment to a card with a closing
day starts as `statement_balance` with `statement_average`, an accepted suggestion
included. A fixed one stays fixed.

`statement_close_day` is a day from 1 to 31, on credit cards only. A shorter month
closes on its last day.

**The statement a slot pays** is the one that closed after the previous slot and
on or before this one. There is no grace-period constant. It counts posted rows
only. A second payment in the same cycle has no statement and is zero, except
under `current_balance`. In order:

| The slot | Figure | Basis |
|---|---|---|
| has a recorded statement or an override | that | `statement`, `override` |
| its statement has closed | what was owed at the close less every credit since, never below zero | `statement_close` |
| is the first whose close is ahead | what is owed now, less closed statements still to be paid, plus average daily spending until the close | `cycle_projection` |
| is later, `statement_average` | the average of the last `later_window` statements (1 to 24, default 6), nothing owed counting as zero | `statement_average` |
| is later, `same_cycle_last_year` | the statement a year earlier, else the average | `same_cycle_last_year` |
| is later, `fixed` | the schedule's amount | `fixed` |

| `payment_amount` | Pays |
|---|---|
| `statement_balance` (default) | the figure |
| `fixed` | the schedule's amount, never more than a closed statement |
| `minimum_due` | the minimum of a recorded statement, or its balance when it gives none. With none recorded, the schedule's amount but never more than the figure, or the figure when the schedule has no amount |
| `current_balance` | the card's balance now on the first unpaid slot, the later estimate after it |

A card with no usable history falls back to the estimate basis. An occurrence
nobody pinned or confirmed follows its slot exactly once the statement has closed.
Before that it moves only when the change is at least 1.00 and 5 percent. Changing
the closing day resizes at once.

**Recording a statement balance** needs write scope and a credit card. It
addresses the payment by ID, or by card and due date: the nearest occurrence
within 14 days, refused when two are equally near. The balance is positive, and
the statement date is neither in the future nor after the due date. It sets the
payment to what `payment_amount` makes of the statement, pins it and confirms the
amount. Reset drops it; undoing a match keeps it.

**Closing day.** Purser suggests one: the day of the latest recorded statement,
else the day whose closing balance equals most of at least three full payments. It
says when a recorded statement disagrees with the card's day. It never sets the
day.

### 6.8 Detection

Detection finds recurring payments in history and files a `schedule` suggestion
for each (6.9). `purser/core/recurrence.py` holds the rules, all in `Decimal`.

**When it runs.** Daily at 07:05 UTC, after matching (06:45) and materialization
(07:00) and before the shortfall scan (07:15); on request, with write scope; and
when a credit card or loan is created or mapped, for transfers to it and payments
whose payee names it.

**What it reads.** Live pending and posted rows of the last 400 days (the
*detection lookback*) that no schedule made. They are grouped by account and other
party:

- one-sided rows by payee, aliases resolved; transfers by the other account, on
  the paying side only;
- the rows of one day are added up, and a group with both signs is refused;
- a trade's cash is left out, and on a brokerage account so is income that a trade
  of the same day spends exactly. A trade that spends several dividends together
  is not recognized, so those can still be suggested.

**Cadence**, from the days between occurrences:

| Cadence | Gap in days | Also |
|---|---|---|
| weekly | 6 to 8 | |
| every two weeks | 12 to 17 | |
| semi-monthly | two groups of month days | each within 3 days, 10 or more apart; at least 4 occurrences; the weekday drifts |
| every four weeks | 26 to 30 | at least 4 occurrences, the last two gaps 28, and a drifting day of the month; otherwise monthly |
| monthly | 26 to 36 | |
| every two, three, six months | 55 to 66, 85 to 98, 170 to 195 | |
| yearly | 350 to 381 | two occurrences are enough |

Other cadences need three occurrences. At least 80 percent of the gaps must fit. A
gap of two or three whole periods is a miss, and one miss is allowed plus one per
twelve gaps. A pattern whose last occurrence is more than 1.5 periods old has
lapsed.

**The draft is an amount and a day the payment really had** (decision 233).

- **Amount.** A coefficient of variation (cv) up to 5 percent is fixed, at the
  latest amount. Otherwise it is estimated: `counterparty_balance` for a card,
  starting at the median, else `rolling_avg_3`, starting at the average of the
  last three. A new latest amount after at least three stable ones is drafted as
  fixed and flagged.
- **Day.** The median day, at most 28. When at least 80 percent fall on the
  month's last day or last weekday, the rule is month-end. A yearly rule keeps its
  own day, with 29 February drafted as 28. `dtstart` is the last occurrence.
- **Category.** The most common one.
- A one-sided pattern on a loan or investment account warns that it may be an
  internal allocation.

**Confidence** is 0.4 × (occurrences, up to 8) / 8 + 0.35 × the share of gaps that
fit + 0.25 × (1 − cv). At 0.4 or more it is suggested.

**Never suggested:** a pattern already accepted or rejected; one whose account and
other party already have a schedule of any status; and one with any row matched to
a schedule's occurrence, so a wrongly confirmed match hides it until the match is
undone (decision 400). Comparing with the accounts on the schedule's lines instead
was rejected: it would refuse a distinct transfer to the same account.

### 6.9 Suggestions inbox

The inbox holds everything Purser or an agent recommends and a person has not yet
decided. `purser/suggestions.py` owns it. Needs attention shows it (§10.4).

**A suggestion** has a kind, a typed draft, its evidence, a confidence when
detection or the matcher scored it, a snooze date, its decision and what the
decision made.

- **Fingerprint.** It names what the suggestion is about, and there is one row per
  fingerprint, ever. Filing it again refreshes an open row, reopens a withdrawn
  one, and leaves a decided one alone, except that an accepted match proposed
  again reopens. A concurrent second writer reads the first one's row and never
  fails.
- **Status.** `open`, `accepted`, `rejected` or `withdrawn`. A person or an agent
  decides a card through `decide`, which needs write scope. Confirming a match,
  linking a pair or merging a split entry directly accepts the card that offers
  exactly that, and rejecting a match or a pair directly rejects its card.
- **Withdrawn** is the system's own closing of a card whose subject is gone, and
  never overwrites a decision. A match or link that automation makes, or an
  `[account]` edit that picks the counterpart itself, withdraws the card, because
  nobody decided it.
- **Accept** applies the draft exactly as shown. **Edit then accept** applies
  edits checked by the same schema, on the kinds that allow it.
- **Reject** is remembered. `exact` covers the fingerprint; `counterparty`, where
  allowed, covers the account and other party (for `trade_rule`, the whole
  account).
- **Snooze** hides the card until a future date, 30 days by default. It never
  accepts anything.
- **Undo** exists for `match` and `split_backing` cards only. A split entry
  matched automatically leaves an accepted card, so it can be undone too.
- **Stale cards.** A read leaves out a detected schedule whose pattern is out of
  date, a match that is no longer proposed, and a split card held back by a
  proposed match. Deciding a `match` or `transfer_pair` card whose rows moved on,
  or accepting such a `split_backing` card, withdraws it and is refused. Accepting
  an out-of-date schedule card is refused and leaves it open for the next scan.

| Kind | Filed by | Accepting | Edit | Reject | More |
|---|---|---|---|---|---|
| `schedule` | detection, a new card or loan account, an agent | creates an active schedule | yes | both | 6.8 |
| `match` | every proposed match | confirms the match | no | `exact` | §5.8 |
| `transfer_pair` | the linking pass | links the two rows, with a rule if asked | no | `exact` | §5.15 |
| `split` | an import or the daily pass, for a row like an earlier split; a schedule that asks | splits the bank row | lines | both | below, 6.5 |
| `split_backing` | an import or the daily pass, for a bank row, or up to 50 rows of one day together, that fits a split entry | matches the rows to the entry, with a rule if asked | no | `exact` | §3.3 |
| `trade_rule` | a row marked as a securities trade | creates a draft rule | match and direction | both | below, §8.4 |
| `sign_change` | a sync in which the bank re-sent rows with the opposite sign | acknowledges it | no | `exact` | §7.1 |

**Agents** choose on each call: they propose on their own initiative, and create
or decide when the person asked. An agent's proposal has no confidence, sorts
after scored ones, may carry a note of up to 200 characters and does not expire.
It is refused when the account already has a schedule, of any status, with that
party.

**Expiry.** A complete detection scan withdraws detection's own cards whose
pattern is gone; a read hides such a card before that. A pattern that returns
reopens its card.

**Match cards.** The proposal is the truth and the card mirrors it (§5.8). The
fingerprint is the entry with the bank row. An occurrence is named by its slot, so
its card survives undo and re-proposal. A one-off entry is named by its own row,
so undoing its match files a new card. A bank row held for a transfer (§5.13) gets
its card only when its other side can no longer arrive in the transfer window,
unless the proposal is ambiguous or the other account sends no rows (decision
396).

**Split cards.** A split "like last time" is offered for a plain bank row that is
posted, dated within 30 days and left as automation wrote it.

- The model is a split of the same payee (aliases included) on the same account in
  the last 120 days, made by a person or an agent, never an import. It is the
  closest in amount, the newest on a tie, with the same sign and within 25 percent
  of the larger.
- The difference goes on the largest category line. There is no card when no
  category line can take it or fewer than two lines remain. An account line names
  its bank row when exactly one is free.
- One card per bank line. A schedule's lines replace an open one.
- A row with a proposed match shows no split card. Rejecting the proposal brings
  it back; confirming a match withdraws it, and undoing the match reopens it
  (decision 412). A card the match itself gives the row stays.

**Rule cards.** A `trade_rule` card is filed only when its rule has something to
do: it would mark another live row now, or it selects another row already marked
within the detection lookback (decision 234). The card gives the count as of the
mark, not of the reading. It is withdrawn when none of its evidence rows is still
a marked trade. A link's offer of a transfer rule uses the same test (§5.17).

**Payee stem.** Banks put a changing reference into the payee, so each payment
looks like a new one. The stem is the words before the first word that contains a
digit, when that leaves a word of at least three letters: `ALEX EXAMPLE IAT 0817`
gives `alex example iat`. A transfer rule drafted from a link uses it as a payee
prefix (decision 236). A digit or a reference early in the text gives a broad stem
(`EXAMPLE 24 HOUR` gives `example`), so the offer shows the rule and how many rows
it takes. The stem is withheld wherever the payee is (§9).

**Reading it.** The open total is the sum of the kinds, and a page holds at most
25. Evidence lists the latest 12 rows while its figures cover all of them. The
headline is composed when served. It names accounts as people know them, while the
draft keeps the paths that calls take and follows a moved account. Its amounts are
plain decimals, with an estimate marked "≈ −95.00", in spellings the privacy
scrubber removes (§9). Events are `suggestion.created`, once per fingerprint, and
`suggestion.decided`; a withdrawal is audited.

### 6.10 The forecast

`forecast_balance` starts from the account's reported balance and adds every
expected move, day by day, for 1 to 365 days. The same enumeration feeds the
budgets' scheduled amounts (§3.8), which leave out transfers and split lines. It
counts:

- live planned occurrences and other `expected` rows on the account. One dated
  before today is `overdue` and lands on day 0;
- projected slots past the materialized horizon, marked `projected`, for every
  active schedule that touches the account. The other side of a transfer sees the
  negated amount;
- the `[Account]` lines of planned occurrences and projected slots (6.5).

Entered occurrences are already in the balance. A skipped or matched slot adds
nothing.

**Left out.** An entry with an open proposal is left out when the proposed bank
row is on this account, because that row is already in the balance (decision 76).
The coverage says how many and their net. A rejection brings the entry back. An
`[Account]` line still counts on its own account.

**Basis.** Every event says where its amount comes from:

| Basis | Source |
|---|---|
| `statement`, `override` | a recorded statement; a pinned occurrence |
| `fixed` | a fixed amount, a split line, or an entry no schedule made |
| `last`, `rolling_avg_3`, `rolling_avg_12`, `counterparty_balance` | the estimate basis (6.1) |
| `statement_close`, `cycle_projection`, `statement_average`, `same_cycle_last_year` | the card's statement cycle (6.7) |

**Range.** An event whose amount is an average, the latest amount, a card's
balance, or a later-statement estimate carries a low and a high: the smallest and
largest of its newest six matched amounts and its own (decision 85). A cycle-sized
payment uses past statements instead. It needs two past amounts and a spread; a
pinned or confirmed amount has none. The other side of a transfer sees it negated
with the ends swapped. The forecast then has a low and a high series beside the
point one, and the headline names the event that could take the account under its
floor when only the low series crosses it.

**What a reader gets.** REST and the `purser://forecast` resource give every event
with its basis and evidence. The MCP answer fits a fixed size: the event that
makes the low comes first, then the largest, optionally only those of at least
`materiality`. The rest are counted in `omitted`, so the listed amounts and
`omitted` add up to the end balance. It names a basis only for `statement`,
`override`, `statement_close` and `cycle_projection`. `coverage` says what the
line is made of, and the headline says so when nothing is modeled.

**Shortfall scan.** Daily at 07:15 UTC a 30-day scan checks the point series and
emits `forecast.shortfall` for:

- a checking, savings or cash account that falls below its `min_balance`;
- a credit card whose balance falls below the negative of its `credit_limit`
  (§3.4).

There is one event per account and first breach date, keyed apart for card limits.
`min_balance` in the event carries the threshold in both cases, and
`threshold_kind` says which it is.

**During an import.** Between an import and its matching a payment could count
twice, so no forecast is read in that window. The scan waits; a reader is asked to
try again, and the Purser UI keeps the previous forecast meanwhile.

## 7. Feed layer

This section owns how bank data enters Purser: the archive every payload goes to
first, how a row is identified, and what each path may and may not do to the
ledger. §4 has the life of a row once it is in, §5 matches it to expected
entries and links transfers, §8 has holdings and prices.

There are two kinds of path, and both end in the same ledger writes:

| Kind | Sources | Where |
|---|---|---|
| **Bank feed**: a connection that syncs in the background | SimpleFIN; Plaid, built but off by default (`PURSER_PLAID_ENABLED`) | §7.1, §7.7 |
| **File import**: a file a person or an agent uploads | QIF, CSV, the Quicken for Mac data file | §7.2; its investment accounts §7.6 |

§7.3 to §7.5 are the checks and corrections a feed account gets after each sync:
the balance check, the brokerage true-up and the starting balance.

| Term | Meaning |
|---|---|
| **provider** | a bank-feed service, one module under `purser/feed/providers/` |
| **connection** | one stored credential at a provider |
| **bank login** | one sign-in at one bank; a SimpleFIN connection holds many, a Plaid connection is one |
| **delivered account** | a bank account a fetch lists, mapped to a Purser account or not |
| **account set** | the shape every provider's fetch is read as (below) |
| **feed row** | a ledger row with a `source_fetch_id` |
| **file account** | an account as an imported file names it |
| **identity** | a row's content hash, `transactions.content_hash`, unique in the ledger |

#### Rules every path shares

- **Raw first.** A payload is archived in `raw_fetches`, encrypted and
  append-only, before anything interprets it. A bank feed archives the response
  verbatim, a QIF or CSV import the verbatim file, a Quicken import the
  canonical JSON of what the reader took. The ledger's feed rows are a
  projection of the archive and can be derived from it again. The same file
  uploaded twice is archived once.
- **A file import's rows keep `source_fetch_id` NULL.** The suggested cutoffs
  and the "no category" review reason (§4.10) read a non-NULL value as "this came
  from a bank feed". The archive is tied to the import by its content hash and by
  the import's audit row (`raw_fetch_id`).
- **Identity is content.** A row's identity is a keyed hash of its account at the
  source, its date, its amount as the source sent it and its normalized
  description. SimpleFIN's row ids are not stable and are never used. Only a
  provider that promises a stable row id may state one instead (Plaid, §7.7).
- **Identical rows are real.** Two coffees at one price on one day are two rows.
  The n-th identical row of one payload or file is **occurrence n**, and `#n`
  joins its hash; occurrence 1 adds nothing. The count follows the order of the
  payload and starts again in each one, so an overlapping fetch or a later
  export lands on the hashes already stored, and the ledger holds as many as the
  fullest single payload carried (decision 68).
- **Every import is idempotent.** Running one again, whole or overlapping,
  creates nothing.
- **Sign and category come after identity.** An account's sign inversion for a
  feed, rules, payee memory and import overrides all act on the row after it is
  hashed, so changing one never re-imports history (decision 43). A file import's
  `invert` is the exception (§7.2 "Cutoffs and signs").
- **One date divides an account's history between a file and the feed.** A file
  import takes rows strictly before its `cutoff`; the feed takes rows on or after
  the account's `feed_start`. With both set to one date, every day belongs to
  exactly one of them. Purser never skips a feed row because it resembles a row
  from a file: the two sources share no identity, and one may carry the posted
  date and the other the transaction date, so a wrong guess would lose a
  transaction silently, while a duplicate can be seen and removed (decision 40).
- **Zero amounts are not transactions.** Brokerages and Quicken send zero marker
  rows; every path counts them and leaves them out.

#### The provider seam

What differs between bank-feed services sits behind one small protocol in
`purser/feed/providers/`: the credential, one sync's fetches, and how an archived
payload reads as an account set. Everything after the account set is shared and
does not know the provider: identity lookups, `feed_start`, sign inversion,
rules, payee memory, pendings, transfers, splits, holdings, the balance checks,
feed health, discovery and mapping.

- The **account set** is SimpleFIN's v2 AccountSet, a dict. A provider with
  another shape converts it with a pure function of the archived payload, so a
  replay derives the same rows. A typed account set waits for a third provider.
- `connections.provider` names the provider and each fetch repeats it in
  `raw_fetches.source`. `envelope.load` is the only way code reads an archived
  fetch: it decrypts the fetch and asks that provider for the account set.
- The provider answers each row's identity, so one provider's rows never take
  another's recipe, and its **mirror identity** (the same row with its amount
  negated), which the sign-change guard uses. A row its provider identifies by id
  has no mirror and that guard passes over it.
- Three row keys are reserved for a provider that states more: `identity` (a
  stable row id), `movement` (a share movement, stored in `share_movements`) and
  `supersedes` (the pending row a posted row replaces; no provider states it).
- The provider also says where a person repairs a login (`bridge`: at the
  service; `repair`: in Purser), whether a date-range refetch and a backfill apply
  (Plaid refuses both), and whether a connection is one bank login.
- Keys a provider adds to the account set (`x-…`) are named once, in
  `feed/envelope.py`. Shared code imports no provider's module for them and
  compares no provider name, except to label where a figure or row came from.

#### Operator repair commands

Commands run on the host, never through the API. Each is a dry run until told to
write, each is audited, and `raw_fetches` is only ever read.

| Command | What it does |
|---|---|
| `purser admin purge-feed-rows <account>` | deletes an account's feed rows so the archive can derive them again |
| `purser admin replay-archive <connection>` | imports a connection's archived fetches again, oldest first |
| `purser admin purge-retired-rows` | deletes rows no archive can rebuild: a file import, or rows typed by hand |
| `purser admin rederive-feed-basis [account]` | works out stored feed cost basis again (§7.1 "Holdings and their cost basis") |
| `purser admin move-opening-balances` | moves opening balances booked as income to `equity.opening_balances`, by reversal pairs |

The purges hard-delete, whatever a row's status, because a voided row would keep
its content hash and block the corrected import. A void survives a purge and replay
(§4.7). A memo does not (§4.9).

**Repairing a feed import** that landed wrong (an inverted sign, say) is a purge
and then a replay, once the setting is fixed (decision 45). A replayed row returns
under its original identity, so a second replay adds nothing.

- `purge-feed-rows` first undoes the transfers, splits and merges that absorbed a
  selected row, so the other account's bank row survives. It runs whole or not at
  all. `--since` limits it to rows dated on or after a day.
- It refuses a closed account and a row that holds a securities trade's cash
  (reverse the trade first).
- It refuses a row corrected since its import unless `--include-corrections`,
  which removes the whole correction chain; a person's correction must then be
  made again. A chain that posts to another real account is refused either way.
- It refuses rows **an earlier feed** delivered, since a replay imports only the
  bank account that feeds the account now. `--keep-earlier-feeds` leaves them,
  `--include-earlier-feeds` deletes them knowingly. Which bank account delivered
  a row is proved by recomputing its identity, or read from its archived
  payload, never guessed.
- `replay-archive` uses the current mapping. It writes transactions only: a
  fetch's balances and holdings describe the moment it was made. It voids no
  pending as vanished. It commits after each fetch, so it can be started again;
  at the end it reseats starting balances (§7.5) and makes again each merge the
  purge undid whose rows are all back. `--since` limits it to later fetches.

**Rows no archive rebuilds** are chosen for `purge-retired-rows` in two ways.
`--batch <created_at>` takes one import: the rows of one import share a creation
time, and the command lists the batches with the audit actions of that instant.
`--all-accounts` takes a batch on every account it touched. `--row <id>` takes a
manual transaction or an import row, named by any row of its correction chain
except a reversal, which is refused with the row to name instead. A feed row, a
schedule's instance or an entry Purser made for another feature is refused, naming
the way that applies.

The selection goes **with everything derived from it**: transfers merged from it,
rows that carry its bank lines on, the opening balances and `equity.securities`
rows the import booked, and payees and open cards nothing else names. Holdings an
investment import recorded stay. Links to the rest of the ledger need a flag:

| Found | Flag | Outcome |
|---|---|---|
| A selected row was corrected | `--include-corrections` | its whole chain goes, a conversion's other leg included; the dry run lists the choices lost |
| An outside row was merged into a removed transfer, or backs a removed split | `--unlink` | restored on its own account with its status and identity; no balance moves |
| A selected row was absorbed into a transfer made from other rows | `--unlink` | the transfer reverts to those rows when they carry its other legs exactly; else it stays, unbacked on that side, and is named with the way to remove it |
| A removed row settled a bill | `--unlink` | the bill is expected again |
| A transfer in the same period has a leg here that no row ever backed | none | reported: the better import would count that side twice |

It always refuses a row on a closed account, a trade's cash or a row a position
event names (reverse the trade), a reconciliation adjustment (void it), a
starting balance, a true-up, a change in an asset's value, any other row on an
`equity` account that no import booked, a schedule's instance, an outside row
whose bank line only a removed row carries, and a batch that only corrects
another batch's rows (it names that one).

Starting balances are reseated, so the balances from their horizon on do not
change; without one, the balance moves by the removed sum and the balance check
(§7.3) reports it until better history arrives.

**The dry run equals the apply.** The apply shuts out other ledger writers,
computes the plan again, and refuses when it differs from the preview it printed
or when the delete would touch anything the plan did not name. If it cannot shut
them out within 30 seconds it refuses rather than wait.

### 7.1 Bank feed sync (SimpleFIN)

The first half of this subsection is shared by every provider: the import
pipeline, holdings, the sync, its schedule and feed health. SimpleFIN's own
protocol, windows and limits follow, then mapping. §7.7 has what is Plaid's own.

#### The import pipeline

Every import of a fetch goes through one importer: a sync, an outage repair, a
refetch, a backfill, the import after mapping, and a replay. A delivered account
no Purser account is mapped to is counted and left in the archive. For each row
of a mapped account, in this order:

| Step | Outcome |
|---|---|
| 1. Dated before `feed_start` | skipped, so nothing later can pair it |
| 2. Amount zero | skipped |
| 3. Identity already in the ledger | skipped, unless the bank is posting a pending the ledger holds (below) |
| 4. Sign-change guard | may skip a posted row |
| 5. `feed_invert` | the amount is negated from here on |
| 6. Masked-reference guard, then re-description guard | may skip the row, or find the pending it posts; neither looks at a row whose provider states its id |
| 7. A hand-tracked trade's cash | a posted copy is linked as that trade's cash; a pending copy is not stored (§8.4) |
| 8. Rename rules, then categorize rules | set payee and category |
| 9. No categorize rule | the provider's stated trade (§7.7), else payee memory for the renamed payee, else on a loan account Balance adjustments for a row that pays the loan down (decision 403), else uncategorized |
| 10. Create the row | origin `import`; a rule that shaped it is recorded in the audit trail |

Two orderings carry weight. Rules run after hashing, so activating, editing or
deleting one never imports history again. Rename runs before payee memory, so
several bank descriptions renamed to one payee share one memory.

With an account's rows the importer records its holdings. After the whole fetch it
handles pendings the bank no longer lists (the **sweep**, below), settles waiting
split entries (§3.3 "Split entries and merges"), links transfers (§5.11) and last
moves a property or loan account to the balance its feed reports (§8.10, §8.11). A
replay skips the sweep, holdings and reported balances.

#### Pending rows and their successors

**What a sync asks for again.** A sync starts at the **resync overlap**, 7 days
before `last_fetch_at`, or earlier: 7 days before the oldest open pending on the
connection, never more than 44 days back (one page). So every open pending within
reach is checked against the bank on every sync, and a posted copy dated a little
before its pending is fetched too.

- Only checking, savings, cash and credit card accounts widen the window. A
  brokerage, loan or property account is valued by its holdings or its reported
  balance, and some brokerages list fund purchases as pending forever, which
  would make every sync a maximal one (decision 74). Their pendings are checked
  whenever the window covers them.
- A pending too old for one page widens nothing and stays as it is.

**What happens to a pending:**

| The bank | Outcome |
|---|---|
| still lists it as pending, its reference masked or not | nothing changes |
| lists the same identity as posted | the identity moves to a new posted row and the pending is superseded by it, on every import path |
| lists a posted copy with its reference masked | the same, with the posted row under its own identity |
| no longer lists it, and a posted import row on the account, from the feed or a file, has the exact amount within 7 days either way | superseded by that row, the nearest in date first |
| no longer lists it, and none fits | voided, with the event `pending.vanished`, which `whats_new` reports |

- The last two rows are the **sweep**. It runs only for a fetch made as a sync's
  final window. An older window, a repair, a backfill, a mapping import or a
  replay is a partial slice, and sweeping against one would void live pendings.
- A posted row succeeds at most one feed pending. A bill matched to that row does
  not count as a claim on it.
- A pending dated before the account's `feed_start` is never voided as vanished,
  since its absence says nothing. A posted copy still replaces it; otherwise it
  waits for a person to void or match it.
- A pending voided as vanished stays voided if the bank lists it as pending again.
  If the bank posts it in a later fetch, under the same identity or with its
  reference masked, the posted row is imported and succeeds the pending: it keeps
  the pending's id, its memo and what was chosen on it (below). The match and the
  transfer the pending was in ended when it vanished, so a bill is matched afresh
  and a transfer is not rebuilt. `whats_new` then no longer reports the pending as
  dropped, unless it was a transfer to review.
- A tip changes the amount, so the posted row is no successor: the pending is
  voided and nothing carries over.
- §5.10 says what becomes of a match on the pending. §4.7 says what happens when a
  person voided it.

**A posted row inherits what was chosen on its pending**, by either route: the
category when a person, an agent or the AI chose it, the payee when a person or
an agent chose it, and a split's lines (decision 248). It keeps the source of the
choice, so a person's category is protected as before and the AI is not asked
twice. A category from a rule or from payee memory is looked up afresh, because
it costs nothing and the rule may have changed. An uncategorized pending, a trade
or a transfer hands on no category. If a confirmed match holds the pending, only
a person's own choice and a split are inherited; the match decides the rest. An
open proposal changes nothing. A person's choice already on the posted row stands.

**A pending already in a transfer** still waits for its bank, whether a link
joined it or a person converted it, and it widens the window as an open one does.

| State | When the bank posts it |
|---|---|
| still pending | the posted copy replaces it inside the transfer |
| a person posted it by hand | the bank's posting is recorded on the row the ledger holds, once (`transfer.bank_posted`), and no second row is imported |

It takes a changed copy as its successor only when that pair is the only fit both
ways. One posted by hand takes such a copy only from the fetch that brings it, and
is never voided because the bank stopped listing it.

#### Guards against rows the bank sends again

A changed description or sign is a new identity, so a bank that rewrites a row
would import it twice. Three guards catch the exact cases. Each compares facts,
never similarity (decision 40), and none knows an institution.

**Masked references** (decision 44). Some feeds mask a reference on a later fetch
(`REF13529574` becomes `REFXXXX9574`). The incoming row matches a feed row of any
status on the account with the same date and amount whose description is equal in
every position except a mask character over a digit.

| The row it matches | Masked copy is pending | Masked copy is posted |
|---|---|---|
| an open pending | skipped; the pending stays open | imported as the pending's successor, as an unmasked copy is; the pending gives up its identity |
| a pending a person voided | skipped; it stays voided | the same, and the void is closed as posted (§4.7) |
| a pending voided as vanished | skipped; it stays voided | imported as its successor (above) |
| a pending in a transfer a link joined | skipped; it waits for the bank to post it | replaces it inside the transfer |
| a pending in a transfer, posted by hand | skipped | the bank's posting is recorded on it, and the row is skipped |
| any other row | skipped | skipped |

- **Posted copies are counted one for one.** A line the ledger holds as posted, or
  inside a transfer, answers for one posted copy per import, and that copy is
  skipped. It answers for none when the payload lists it as posted under its own
  identity, nor when it is a pending whose posted row the payload lists. So a bank
  that starts to mask a posted row never posts another hold of the same amount.
- **A copy left over is a pending's posting.** A pending in a transfer that still
  waits for the bank takes it first, as the table says; then the oldest open
  pending among its matches; then the oldest voided or vanished one.
- A pending this payload lists under its own identity, in a transfer or not, is
  another line and is passed over. An open pending that no copy answers is swept.
- A pending copy keeps every pending it matches open, since the bank does not say
  which one it is.

**Re-description** (decision 74). It checks posted rows in the fetch's **tail**:
those dated before the resync overlap, which only a widened or older window
reaches. Such a row is skipped when the account holds, from an earlier fetch, a
posted feed row of the same date and amount with a different normalized
description that this payload no longer lists. Each such original answers for one
skipped row.

- A row beside an original the bank still lists is a separate transaction and is
  imported. An original counts as listed under its own identity, with its sign
  flipped, or with its reference masked.
- A row that an open pending may take as its successor is imported too. A pending
  the payload lists, under its own identity or masked, takes no other row.
- The posted copy of a voided or vanished pending is checked whatever its date: the
  charge may have posted under other words already, and then the copy is skipped.
- A sync passes its own overlap start to all its pages. An outage repair and a
  refetch check every posted row. Any other import uses 7 days before the fetch
  was made, which skips at least what that fetch's sync skipped.
- Accepted: a line the ledger holds only inside a merged transfer has no
  neighbour to compare, so its re-described copy is imported. And when a
  re-described copy arrives with a real new row under the old text, same day and
  amount, the new row is taken for the original: the ledger still has as many
  rows as the bank.

**Sign change** (decision 165). A bank can change how it signs an account's
amounts and send old rows again. A posted incoming row is a re-sent line when an
earlier fetch's row holds its mirror identity (same account, date, description
and occurrence, opposite raw amount) and this payload does not list that row
under its own identity.

| The original now | The incoming copy |
|---|---|
| posted, corrected or not | skipped |
| an open pending | imported; skipping it would let the sweep void the only copy |
| merged into a transfer or a split | as the row it leads to now: posted is skipped, pending imported, void is no evidence |
| void with no successor, or superseded by a one-sided row | no evidence; imported as any row |
| posted, and voided by a person | skipped, naming the void |
| pending, and voided by a person | imported |

- Pending incoming rows are not checked: a pending refund could mirror a posted
  charge. A purchase and a refund of one amount on one day are not caught while
  the bank still lists the purchase, nor are two opposite rows new in one payload.
- The guard reads only the ledger and the payload, never the window, so every
  import path answers the same and a purge and replay rebuild the same ledger.
- The person is told once per original: a `sign_change` card per account, which
  new originals join while it is open, and the event `feed.sign_changed`. A replay
  tells nobody.

A sync's result and audit row count what each guard skipped. The audit row also
lists every re-description and sign change with the original it stands for.

#### Feed settings on an account

Set by an admin on the account. Null clears `feed_start` and
`drift_basis_override`. A mapping may set `feed_start` too.

| Setting | Effect |
|---|---|
| `feed_start` | feed rows dated before it are not imported. It never removes rows already in the ledger. Null is no boundary |
| `feed_invert` | the feed's amounts are negated after hashing, for a bank that reports money received as negative. It covers every fetch; it cannot express a convention that changed partway (§13) |
| `feed_cost_basis` | how an ambiguous `cost_basis` is read (below) |
| `drift_basis_override` | pins the basis the balance check reports on, `posted_only` or `pending_inclusive`; null is learned. Refused (422) on a type the check does not cover (§7.3) |

#### Holdings and their cost basis

A brokerage account takes its share counts from one source (§8.1). With
`holdings_source` `manual`, a feed's holdings are counted as skipped and stay in
the archive, while its cash rows import as usual. An older fetch imported again
adds nothing on a date the hand-tracked set covers. The first fetch taken after
the account goes back to the feed ends the manual period: hand-tracked rows from
its date on are removed, a tombstone ends each position the feed does not report,
and its own set is stored. A symbol has at most one row per account and date.

**Feed cost basis.** A stored holding's `cost_basis` is its **total**. SimpleFIN
means a total too, but some institutions send a per-share figure, so it is read in
this order (decision 339):

| The feed sends | Stored total |
|---|---|
| no `cost_basis` | shares × `purchase_price`; null without both, or when the setting is `ignore` |
| within rounding of shares × `purchase_price` (shares × 0.005, plus 0.005) | as sent |
| equal to `purchase_price` | per share: × shares; null without shares |
| anything else | by `feed_cost_basis`: `total` (the default) as sent, `per_share` × shares, `ignore` null |

A `purchase_price` of zero is no price. A product is rounded to four places, half
away from zero. No figure is judged implausible: the setting is the person's. It
applies from the next fetch; `rederive-feed-basis` applies it to stored rows,
changing `cost_basis` only, and leaves out closed accounts and rows whose archived
fetch no longer matches them.

#### One sync, however it starts

The scheduled job, Sync now for one connection or all, and MCP `trigger_sync` use
one routine (decision 237). Connections sync one after another and commit one by
one, so a failure keeps its own error and `sync.failed` event and never stops the
rest. Only an inert copy (§2.1) stops at the first connection, since it calls no
one. A sync answers when its imports are done.

After its import, each sync runs the balance check (§7.3), feed health, an owed
outage repair, the starting balances (§7.5) and the true-up (§7.4), in that order,
and writes one `connection.sync` audit row. Then, without holding the answer:

1. the matching pass, so a row a bill or a manual transaction settles has its
   category before the classifier is asked;
2. the categorization pass (§11.2);
3. the transfer cards again, now that rules have filed the new rows;
4. the net-worth days the import changed.

A failing step stops neither the sync nor the next step. A single sync that is
refused runs none of them: rows an earlier page stored settle at the next sync.
The first sync after a Plaid link or repair also leaves them to the next sync.

- **Sync now** is write scope. `POST /connections/sync` answers one entry per live
  connection with its result or its error in the provider's words; `trigger_sync`
  also takes an account and syncs the connection that feeds it. An account cannot
  be synced alone (§13).
- An answer says, per account, how many rows this sync brought and when the bank
  last reported. A connection says when its next request is available once the
  day's are used, and whether it is one bank login, so an app can say what a sync
  covers without naming a provider.
- An account names its feed's provider (`feed_provider`, null without a feed).
  This is no external identifier, so every token sees it.
- Two syncs of one connection at once each store a bank row once: the import locks
  the accounts it writes, so the second finds the first one's rows. No other lock
  is taken, and that one must stay.

#### Schedule and missed runs

`sync_schedule` is an admin setting:

| Preset | Runs at |
|---|---|
| daily (the default, 06:30) | a chosen time in the household `timezone` |
| every 12 hours | 06:30 and 18:30 UTC |
| every 6 hours | 00:30, 06:30, 12:30 and 18:30 UTC |
| hourly | :30, exactly the daily request limit |

- Each run is delayed by a random 0 to 10 minutes, as SimpleFIN Bridge asks. The
  interval presets still land before the 06:45 UTC matching job.
- The daily sync and `transactions.book_due` (household midnight) follow the
  household `timezone`; every other job time is UTC (decision 105). A change
  applies at once when one process serves and schedules, at the worker's restart
  otherwise, and the API says which.
- The job is `feed.sync_daily` whatever the preset.

A scheduled run that never happened is run once when Purser finds out (decision
124):

| Cause | How it is known | What runs |
|---|---|---|
| the host slept past the job's hour of grace | the scheduler reports each dropped run | half a minute later, each dropped job once, in the usual order; jobs that repeat within the hour are left alone |
| Purser was not running | a minute after start: has every live connection seen a fetch or a recorded failure since the last slot before the start? | if one has not, the sync and the matching job, once |

A failing bank is therefore not retried at every restart. After a restart only the
sync is caught up, because nothing stored says whether the other jobs ran.

#### Feed health

Each completed sync records what is wrong now in its audit row and emits an event
when that changes. A failed sync writes no such row and a backfill does not count.
A failure of this check never fails a sync.

| Problem | Found when | Event |
|---|---|---|
| a bank login needs the person | the fetch carries a `con.*` issue | `feed.auth_required`, when new |
| an account fails | an `act.*` issue on a mapped account, 2 syncs in a row | `feed.account_failed`, once |
| an account is stale | a mapped open account's `balance-date` is more than `feed_stale_days` (default 4) old | `feed.stale`, once per frozen date |
| any of these ends | | `feed.recovered` |

`whats_new` repeats the open problems until they clear, up to five of each. A
service that refuses Purser's own access (HTTP 401, 402 or 403) is shown as a login
that needs the person until the next completed sync.

A connection's status is `warning` when its fetch carries a `con.*` or `act.*`
issue or `gen.auth`, `error` when a sync failed, `disabled` once removed, and
`active` otherwise.

**The feed inventory** (`GET /connections/inventory`, MCP `feed_status`; read
scope) lists what the latest sync delivered, by bank login: each account's Purser
path or none, how old its balance is, its issue, and what a person does about a
login (`simplefin_bridge`, `repair` or `link_again`). It carries no balances. A
token that may not see external identifiers (§9.6) gets no SimpleFIN ids, and
masked account digits are removed from bank names; Plaid's mask is never put in a
name. `feed_status` answers only the accounts that need attention.

Discovery, connection health, the inventory and the import after mapping all read
the **latest completed sync's** fetch, never simply the newest archived one, which
a repair, a refetch or a backfill may have narrowed to a few accounts.

#### SimpleFIN protocol and limits

A person pastes a one-time setup token. Purser exchanges it for an access URL,
stores that encrypted, and fetches `/accounts` over plain HTTP; there is no SDK.

| Limit | Value |
|---|---|
| Requests | 24 per connection in any 24 hours, counted from `raw_fetches`; past it a sync is refused |
| Days per request (a **page**) | 45, the span the Bridge recommends |
| Reach | 90 days back |
| First sync | 88 days, in two pages; 90 would take a third, and 88 still holds three months of a bill, which detection needs |
| Catch-up after a long gap | at most 8 older pages before the final window; the days before them are logged, not fetched |
| Final window | open-ended, at most 44 whole days back |
| Refetch, outage repair | at most 90 days, in pages; the day's budget must hold all of them |
| Backfill | 1 to 12 pages a call (default 8), leaving 2 requests of the day for syncs |
| Overlap between pages | 1 day |

Windows and row dates are UTC days, the Bridge's frame, not the household's
(decision 105). A row is dated by its posted time, or while pending by its
transaction time. A refetch's dates are the person's ledger days.

- **Protocol version.** Purser asks for version 2 and reads version 1 too, since
  the archive holds it and a server may answer it. All code reads both through
  `purser.feed.envelope`. An issue has a code by prefix: `gen`, `con` (a login) or
  `act` (an account); an unknown one reads as `gen`, and so does version 1's plain
  text, which flags the connection. `gen.api`, where the Bridge puts its usage
  warnings, flags nothing.
- **Ambiguous ids.** Version 2 promises an account id unique only within one bank
  login. When two accounts of one payload share an id, both are skipped and
  flagged, never merged onto one ledger account.
- **Login ids match leniently.** An issue may name its login without the prefix
  the login list carries, so an id with no exact match is the one login whose id
  ends with `-<id>`.
- **Available balance** is shown in discovery when it differs from the balance and
  the account is checking, savings, cash, a credit card or unmapped. Brokerages
  and loans often send a meaningless `0.00`. The ledger does not use it, nor an
  account's opening date or a merchant category code, which some feeds carry
  outside the protocol.

#### Refetch, outage repair and backfill

All three archive first, import idempotently, sweep no pendings, and leave
`last_fetch_at` and the connection's status alone. The first two leave the
backfill cursor alone too.

- **Outage repair.** A bank that stops updating still answers every fetch, so the
  next window never reaches back to the outage. When an account's `balance-date`
  moves forward from one that is before this sync's window, the sync fetches that
  account again from a day before the old date to a day into its window. Days
  beyond the Bridge's reach are reported as `unreachable_before`: they need a file
  import. A repair that meets a spent budget or a transport error stays owed and
  the next sync runs it.
- **Refetch** (`POST /connections/{id}/refetch`, MCP `refetch_feed`; write scope)
  does the same on demand for a range and some or all mapped accounts.
- **Backfill** (`POST /connections/{id}/backfill`; write scope) pages backward
  from where the first sync began, so it needs one sync first. Its cursor is
  stored, because the archive keeps payloads and not the ranges asked for. Four
  empty pages in a row, 180 days of silence, mark the history exhausted
  (`backfill_complete`). A provider error keeps the partial result and the cursor.
- A backfill may be limited to some accounts. The filter is advisory: a server may
  answer every account, and `feed_start` still guards each. A filtered run stops
  after four empty pages but never marks the connection exhausted; its cursor still
  moves, since it records what was asked.
- A backfill warns when its range holds rows from a file import (`qif_overlap`) and
  skips nothing for it. So backfill to the end of history before importing a file
  of older dates.

#### Mapping delivered accounts

A delivered account enters Purser when it is mapped to a Purser account, new or
existing. A feed account maps to one Purser account at a time: mapping it again
unmaps the earlier one. A closed account, a category and a removed connection are
refused. Mapping imports what the latest completed sync fetched for the account,
all its pages, then sets a starting balance if asked (§7.5) and, for a card or a
loan, suggests a payment schedule.

**Purser proposes, the person decides** (decision 126). SimpleFIN states no
account type, and after creation a type changes only among checking, savings and
cash (decision 415). Mapping cannot be undone through the API either: removing an
account is the `delete-account` command (§3.4). So the safeguards come before the
write. For each delivered account that is neither mapped nor ignored, `proposals`
derives a name, a type with its basis, a path and whether to set a starting
balance. A person's form and an agent's plan start from the same proposal.

| Basis, in order | Proposed type | Confident |
|---|---|---|
| the provider states a type | that type | yes |
| the bank's name for it, product before brand | checking, savings, loan, brokerage or card | yes, except a cash, card or loan name with holdings: the reported balance may include investments |
| it lists holdings | brokerage | yes |
| a debt with credit left | credit card | yes |
| a debt with no transactions | loan | no |
| any other debt | credit card | no |
| nothing | checking | no |

- A brokerage proposal also carries an `investment_kind` read from the name
  (§8.1).
- The same account seen through a second login at the same bank is proposed as
  `ignore`, naming its twin: same bank, name, currency and balance. A version 1
  payload has no login identity, so it names none. An ambiguous id is `blocked`.
- An agent names a delivered account by `ref`, a keyed hash, and never sees the
  bank's id, its digits or its balance.
- `POST /connections/map-accounts` and MCP `map_feed_accounts` (write scope)
  answer the plan when sent no lines. With lines they check the whole batch, name
  every problem at once, and apply all or nothing; `dry_run` stops before the
  first write. The tool tells the agent to get the person's yes on the plan first.
- A line onto an account in another currency is refused.
- A line onto an account that already takes a feed is refused, naming that feed,
  unless it says `replace_feed` and the caller is an admin. The audit row keeps the
  mapping it replaced.
- Adding a connection, its setup token, discovery with balances, the single-account
  map, ignoring, removing, the schedule and the feed settings are admin.

**Mapping onto an account that has rows proposes a feed start.** A new connection
may name the same bank account differently, and then its history would import
again. The proposal is the day after the account's newest posted row, of any
origin, unless its own `feed_start` is later (decision 207). A pending row is no
boundary: its posted copy must still come in. A batch line takes the proposal
unless it gives a date; the single-account map does only what it is asked. The
date is set before the import.

**Ignoring** a delivered account changes only what is reported: it no longer
counts as waiting to be mapped. Its rows stay in the archive, and mapping it later
clears the mark and imports as usual. A mapped account cannot be ignored.

**Closing an account unmaps it** (§3.4 "Close and reopen"), and its feed account
shows as unmapped again. To resume, reopen it and map it.

**Removing a connection** (admin, with `confirm`) unmaps its accounts, which keep
every row and starting balance, ends their feed holdings, clears the credential
and keeps the connection as `disabled`, since the archive points at it. It never
syncs again. Nothing reaches SimpleFIN Bridge, which has no call to revoke access.
A Plaid connection is removed on its own route (§7.7). There is no MCP tool for
this: an agent reports, the person removes.

### 7.2 File import (QIF, CSV, Quicken for Mac)

A person downloads a file, previews what importing it would do, adjusts the
request, and commits. This subsection has the rules for QIF, CSV and the bank and
cash side of a Quicken for Mac data file. The investment side of that file is
§7.6.

| Format | Preview, commit | What it is |
|---|---|---|
| QIF | `/import/qif/preview`, `/import/qif` | one or many accounts, with split lines and transfer links |
| CSV | `/import/csv/preview`, `/import/csv` | a bank or card export, or Quicken's register export |
| Quicken for Mac | `/import/quicken/preview`, `/import/quicken`; `purser import-quicken` on the host | the application's own database |

#### One planner, three formats

- **Each format is only a reader.** It turns the file into one parsed form, and
  one planner decides everything after that. A rule below holds for every format
  unless it says otherwise.
- **The three share identities.** A row hashes the same from Quicken's CSV export,
  from QIF and from the data file, so importing one history in two forms creates
  nothing twice. The exceptions: a row with neither payee nor memo, which QIF and
  CSV describe differently; a CSV read without its account or memo column; and a
  split, which a CSV export may write as one row per line ("Overlap with what the
  ledger holds").
- **The preview is the commit without the writes.** For the same request and the
  same ledger, every count and total the preview gives is what the commit does.
  The preview reads the ledger and changes nothing.
- **An import never rewrites a row.** It applies to rows it creates. A row an
  earlier import holds is counted and left as it is, with two exceptions, both
  below: an uncleared row that has cleared, and a one-leg row whose other side
  arrives. A **one-leg row** is one side of a transfer booked alone, as an ordinary
  row against a category, because the other side is left out or comes from a feed.
- **The commit checks every target before any work**: accounts, categories and
  overrides, then the archive, then new accounts, then rows. One audit row
  (`qif.import`, `csv.import`, `quicken.import`) describes the whole import.
- **A difference is reported, never posted.** No import books an adjustment to make
  a balance agree.

Every row of the file lands in exactly one bucket, so the buckets of an account
add up to the rows in the file:

| Bucket | Rows |
|---|---|
| imported | ordinary rows and splits the run creates |
| transfers, one-leg transfers | a transfer's leg here, booked with both sides or with this side only |
| opening balances | booked against `equity.opening_balances` |
| promoted | an earlier uncleared row, now cleared |
| completed transfers | an earlier one-leg row, now joined by its other side |
| duplicate | already in the ledger |
| cutoff | on or after the account's cutoff |
| unmapped | the request leaves the account out |
| zero amount, reminder, investment | never bank rows |
| old uncleared | left out by the request's rule |

Other counts are parts of these: how many land uncleared, how many transfer lines
were carved from splits, how many splits left a remainder, how many transfers
could not be completed. `new_transactions` counts what the request adds to the
ledger, a transfer once for both its sides.

#### Mapping accounts and categories

`account_map` gives each account the file names one of:

| Value | Meaning |
|---|---|
| an account's id or path | import into it |
| `{"create": {…}}` | create it at the commit; a name, type and path may be given |
| null | leave it out; a transfer into it becomes a one-leg row |

- An account with rows that the map does not name is refused. A Quicken import
  names up to ten of them at once, QIF and CSV the first. An investment account may
  be omitted and is then left out.
- `create` at a path that is taken is refused, unless an earlier import of the
  same format created that account for the same file account and it still has the
  type asked for. So one request can run twice.
- `create` for a name the file does not use is refused. A name that appears only
  in transfers may be mapped, created or left out.
- A single-account bank file names no account; its rows are under `__default__`.
- An account left out may carry `left_out_category`, the category for the one-leg
  rows of transfers into it, instead of the uncategorized placeholder (Quicken
  only).

`category_map` sends a file category to a category that exists or one the commit
creates under `income` or `expenses`, never to an account or an equity path. Null
is "No category": the uncategorized placeholder of the line's sign, without payee
memory. A category the map does not name is used, or created, at its own path under
one root: by the type the file gives it, else by the sign of its total. A refund
therefore lands beside its purchases.

**The suggested request.** Every preview returns the request it ran with the gaps
filled in, ready to edit and send:

| Gap | Filled with |
|---|---|
| an account with rows | the real account at the suggested path, else the only one of the same name, else `create` |
| a QIF or CSV account named only in transfers | the same match, else null |
| a Quicken account of a type Purser does not know | the same match, else null. Creating it needs an explicit type, so nothing is imported as a cash register by default |
| an investment account | null; §7.6 says when a Quicken file's are mapped |
| a second account whose suggested path is already taken | null |
| a category without a path of its own | the one category of the same name under the same root |
| `cutoff` | the suggestion under "Cutoffs and signs", for an account a feed covers |
| `invert` | QIF and CSV only: on when the signs look reversed |
| old uncleared rows | posted when more than 90 days old |
| `close_closed` | on, for a Quicken file |

For QIF and CSV, an account mapped to a closed Purser account gets neither `cutoff`
nor `invert`: the match was judged on the plan without them.

The commit's own defaults stay plain: no cutoff, no inversion, no uncleared rule.
The server never applies a value the request does not carry. The suggested request
leaves out the overrides, because they name payees and a preview never echoes one.

**A closed account on either side** is matched with care:

| File account | Purser account | Suggested |
|---|---|---|
| closed | open | matched by name: create another; matched by path: leave out; with a note to review |
| either | closed, and the plan writes nothing to it | mapped, so a second run creates no empty twin |
| either | closed, and the plan would write to it | neither mapped nor created; the person decides. Null when a QIF or CSV names it only in transfers |

A plan that writes to a closed account is refused in the preview and in the commit.

**What only the person can decide** stays open in the suggestion and is marked in
the preview: an account the file does not name, a name no path can be made from, a
closed match with rows to write, and a category name that cannot be a path. The
commit refuses a request that leaves one open, naming it (decision 204).

#### Cutoffs and signs

- **`cutoff`**, per account: a row imports only when its date is strictly before
  it. The preview suggests one for an account that has a feed; with no feed row
  there is none.

  | Format | Suggested cutoff |
  |---|---|
  | QIF, CSV | the first feed row's date less 3 days: these files carry transaction dates, and a feed's posted dates run 1 to 3 business days later |
  | Quicken for Mac | no margin, since its downloaded rows carry the bank's date; the first row Purser holds from any source but a file, when that is earlier |

- For a Quicken account with a feed, the preview also compares the file's balance
  with the ledger's on the day before the first feed row, and says for each
  candidate cutoff which rows neither side would book and which both would.
- **`invert`**, per account, negates every amount, for a bank that exports a card's
  spending as positive. The preview sums the rows that are not transfers and marks
  the signs suspect when a card or loan account looks like income: a positive net,
  or more positive rows than negative.
- **`invert` acts before hashing**, unlike a feed's sign setting. Importing one
  file again with it flipped therefore matches nothing and duplicates every row.
  The preview's duplicate count, zero where it should be the whole file, shows it.

#### Row identity

- An ordinary row's identity is its file account's name, date, amount and
  normalized payee and memo, in the one namespace `qif:` for all three formats. The
  Purser account is not part of it. Identical rows are numbered in file order;
  ordinary rows and opening balances share one count.
- An imported row's bank text (§4.9) is that same payee and memo, joined as
  "payee / memo". Purser does not split the memo out into its own Memo: the joined
  text is what the identity is made from (§13). An ordinary row with neither reads
  "QIF import", or "CSV import" for the other two formats.
- A transfer has one identity, the same from either register: the two file
  accounts, the date and the absolute amount. A same-day round trip between two
  accounts is therefore two occurrences of one identity, and booked as two.
  Repeats are numbered by both sides' dates, so each side joins its own other half.
- Each side of a transfer also keeps its own row's identity. That is what its
  one-leg form is booked under, and how a later run recognises it. Two equal moves
  on one day into two left-out accounts are two rows.
- Amounts hash in one spelling, so `500`, `500.0` and `500.00` are one amount.
  Digits past the cent are kept, never rounded. Transfers an earlier version stored
  under another spelling book again on re-import. This is deliberate; add no
  compatibility lookup.
- A split is identified by its whole amount, so a file that carries only the total
  and one that carries the lines give the same row.
- Cleared status, categories and overrides are no part of identity.

#### Transfers

A row that names another account of the file is one side of a transfer. Both sides
are read, and the transfer is booked once. Each side answers to its own account's
cutoff with its own date:

| The two sides | Outcome |
|---|---|
| both before their cutoffs, nothing held | one two-leg transfer |
| both before, and the ledger holds the transfer, or a one-leg row for each side | skipped |
| both before, and the ledger holds a one-leg row for one side only | completed when it can be ("A later import completes a transfer"), else skipped |
| both on or after | skipped; the feeds own them |
| one before, one after | a one-leg row on the older side; the feed brings the other. Nothing when the ledger already holds the transfer |
| the other account is left out | a one-leg row on this side |

**Two sides dated apart.** Each bank dates its own side, so the two registers
often differ by a few days. A transfer is booked and identified on the
**earlier** date, a choice that does not depend on sign. How sides find each
other:

1. A Quicken for Mac file links the two rows, each with its own date.
2. Two sides the file names to each other on the same day with the same amount
   pair in file order.
3. A line an override sent to an account pairs up to the entry's `within_days`.
4. Two linked sides still alone pair up to 5 days apart.

Nearest date first, then file order; each side pairs once. The 5 days are the
transfer window's default and do not follow a changed setting, because reading a
file must give one answer whatever the settings (decision 195).

**Pairing after the commit.** The transfer pass (§5.11) runs over the new rows. For
a one-leg row whose other account the request maps, the file's link is all the
evidence it needs: it pairs with the opposite posted row there, by exact amount
and currency within the household's window, unless a person rejected that pair or a
match holds the row (decision 182). The result lists what paired and lost a
category to the transfer, and what stayed alone with the nearest candidate. Those
candidates are ledger rows, so a token without read scope gets only the counts.

**A later import completes a transfer.** When an earlier run booked one side alone
and this one brings the other, the planner books the transfer as a fresh import
would and absorbs the one-leg row into it, so unlinking restores it (decision
172). The stored row must be posted, one-sided, unmatched and on the open account
the request maps. Otherwise nothing is booked for the missing side, and the
preview counts it.

#### Split rows

A split row is taken apart (decision 87):

- each **transfer line** becomes a transfer leg, under the rules above. Without
  this a split's transfer would move the money twice, once here and once from the
  other register;
- the **category lines** form the rest: two or more are a split transaction
  (§3.3), one is an ordinary row;
- a blank line, and whatever the lines leave unexplained, goes to the
  uncategorized placeholder, never to payee memory. The row's own total always
  stands.

A split that nets to zero around transfer lines moves money and is booked. A row
whose lines are all transfers has no category part, and its first line stands for
it in the counts. When the ledger already holds the whole row from an earlier
import, its transfer lines are not booked again: the money is inside that row. The
other side then lands as a one-leg row, if the ledger lacks it.

#### Investment activity

Rows of a QIF investment section and every row of a Quicken investment account are
investment activity and are never read as bank rows. An investment account is
**left out unless the request maps it**. A holdings-tracked account is valued by
its holdings (§8.1), so importing years of contributions without the purchases
would count that money twice (decision 84). Bank rows into a left-out account
land as one-leg rows. §7.6 imports the activity itself, from the data file only.

#### Reminders, cleared marks and old uncleared rows

- **A reminder is not history.** Quicken's scheduled rows are dropped before
  anything else reads them. They make no schedule: detection (§6.8) works from real
  rows.
- **Cleared marks count per account.** If any row of an account is marked cleared,
  its unmarked rows are uncleared. An account with no marks at all says nothing
  about clearing, and every row counts as cleared: banks never mark rows, and
  Quicken leaves a cash account unmarked. An unknown mark in a CSV is refused.
- **An uncleared row lands `expected`** (decision 60). The bank has not seen it, so
  it stays out of the balance the bank is compared with, shows in the forecast,
  and is replaced by the bank's row when that arrives (§5.4). It never lands
  `pending`, because the next sync would void it as vanished.
- A transfer is expected only when no side is marked cleared. An opening balance
  always posts.
- **A later file that marks the row cleared posts it** in place. Only a mark is
  evidence, so an account without marks promotes nothing. Never promoted: a
  schedule's instance, a feed row, and any row touching a closed account or one
  with a feed, where the bank's own row will settle it.

**Old uncleared rows.** A file nobody reconciled would land years of finished rows
in the forecast and keep its accounts from closing. `uncleared_older_than` decides
the uncleared rows dated before a threshold: a number of days, a date, or
`cutoff`, the account's own. On an account without a cutoff, `cutoff` means every
uncleared row.

| Action | Outcome |
|---|---|
| `post` | posted, as the register's own balance counts them; an expected row an earlier import left is posted too |
| `leave_out` | not imported; counted and reported |
| `expected` | no rule |

An account's own `uncleared` option replaces the request's rule. A transfer is
decided as one, on its booked date: posted when any side's rule posts it, left out
only when every side's rule leaves it out. For an account closed in the file, a
suggested request posts everything up to its close.

#### Opening balances

A register's opening balance books against `equity.opening_balances`, the same
system account a starting balance uses (§7.5), never a category: it is neither
income nor spending (decision 173). It obeys the cutoff like any row.

QIF writes one as a transfer from an account to itself; a Quicken for Mac file
names it. Each form also carries the other's identity, so the two are one row in
either order. A CSV cannot mark one: an opening row in a CSV imports as an
ordinary row, and a file without one leaves the balance off by that much.

#### Category overrides

`category_overrides` is an ordered list that decides categories by payee for this
import. **The first entry that matches a line wins** (decision 166).

- **Conditions**: the payee (`equals`, `prefix` or `contains`), and optionally the
  file account, direction, signed amount or range, date range and the line's file
  category. Matching is the rules engine's (§3.1, the `rules` table): whole words
  on normalized text.
- **Reach**: a category line, which is a whole ordinary row or one line of a split.
  Transfers and opening balances are never asked about. A line without a file
  category is decided only by an entry that lists null among its file categories.
- **Target**: a category, `balance_only` (below), or `[File account]`, which turns
  the line into a transfer to that account as if the file had linked it. The
  account must be one the request knows: in the file, mapped, created or left out.
  Any other is a 422. If that account's register holds the other side as an
  ordinary row, that row must be sent back too, or the money is booked on both
  sides.
- **`within_days`** belongs to an `[File account]` target only and says how far
  apart the two sides may be dated: 5 days unless given. When entries sent both
  sides, the smaller value counts.
- **Identity is untouched.** Overrides act after hashing, so the same file with
  other entries matches the same rows and rewrites none. Payee memory in the same
  run follows what the entries decided.
- **The report names entries by position**, never by payee: the lines each decided
  and their total, those already imported or outside a cutoff, those its amount or
  dates left out, and for an account target how many paired. An entry that
  matched nothing says why. `category_summary` shows, per file category, what
  stayed and what moved.
- **The audit trail keeps each entry** that decided a row, and marks each row as
  decided by the person's import. A rule applied to history therefore does not
  replace it as it would an automatic category.
- An entry that contradicts itself, has an unknown field, or whose text normalizes
  to nothing is refused.
- Entries cannot be saved as rules: they match the file's payees and account names,
  and a rule matches the bank's wording on a Purser account.
- Running a file again with a narrower `within_days` books the later side of a pair
  the first run made a second time.

#### Balance-only lines

Registers carry lines that only set or correct a balance: a loan's first balance
and payoff, a reconcile plug, a vehicle's change in value. The source files them
under a category (Quicken's "Adjustment"), and booked there a mortgage's first
balance would read as a year's spending.

- `balance_only_categories` names those categories. Their lines go to
  `expenses.reconciliation_adjustments` (§3.2 "Balance adjustments"), which is
  neither spending nor income. An override can send a single line there. A name
  that is also in `category_map` is refused: a line goes one way.
- Only the category changes: each line stays a row on its date, and every balance
  is the file's.
- The report totals them by account, year and category, lists the largest, and
  lists pairs of opposite amounts on two accounts within 7 days: often a transfer
  the source never linked, better fixed there or with an `[Account]` override.
- Rows an earlier import booked elsewhere stay. To move them, retire that import
  ("Operator repair commands") and import again, or recategorize them.

#### Limits

Every limit is a 422 in words with nothing written, on the preview and the commit.

| Limit | Value |
|---|---|
| Rows in an import, each split line counting as one | 500,000 (`PURSER_IMPORT_MAX_ROWS`, 0 is none) |
| Accounts a file names, and entries in the account options | 2,000 |
| Categories a file names, and entries in the category map | 20,000 |
| Overrides | 2,000 |
| Line-by-entry checks the overrides may cost | 10,000,000 (`PURSER_IMPORT_MAX_OVERRIDE_CHECKS`, 0 is none) |
| `within_days`, on an account target only | 0 to 14, default 5 |
| Rows in the balance-only report | 20,000 |
| Quicken upload | 1 GiB (`PURSER_QUICKEN_MAX_FILE_BYTES`); other uploads have the request limit (§9.7 "Request size") |

No work grows with the product of two sizes the file chooses. **Import code never
keys a dict or set by a number from a file**: Python's hash of a number is
predictable, so chosen amounts could collide and make the lookup quadratic.
`core/numkey.py` gives the text key to use instead. Two bounded exceptions are the
Quicken investment reader's row ids and the transfer matcher's ledger amounts.

#### CSV layouts

| Layout | Columns | Notes |
|---|---|---|
| card activity export | `Date, Description, Amount` | one unnamed account; charges are positive, so `invert` is suggested on a card |
| Quicken register export | `Date, Payee, Amount`, optionally `Category, Memo, Account, Clr, Scheduled` | an account column splits the file; `[Account]` in the category is a transfer |
| any other | the caller's `column_map` | without one, a 422 `csv_layout_unrecognized` lists the columns, so a page can offer the mapping |

The layout is found from the header row. ISO dates are read as such and slashed
dates by the chosen month or day order. Amounts are `Decimal`; currency signs,
thousands commas and accountant's parentheses are understood, and anything else is
refused with its line.

#### Quicken for Mac data file

Quicken for Mac has no QIF export, and its CSV export drops split lines, transfer
links, account types and closed accounts. So Purser reads the application's own
database, the file `data` inside the `.quicken` bundle. It checks for the tables
and columns it uses, not for a version.

| In the file | Read as |
|---|---|
| a row's date | the register's entered date, a UTC calendar day; the bank's posting date only when that is missing |
| an amount | its shortest decimal text, to the cent; never float arithmetic |
| a deleted row or line | skipped and counted |
| a transfer | followed only when the two lines name each other, sit in two accounts and are opposite; anything else is an ordinary row in its own register, as Quicken's balances count it |
| an opening balance | by Quicken's own marks, never by its category, which reconcile adjustments share |
| an account's type | suggested from Quicken's type; none for an unknown one |
| an investment account | by its type, or because it holds investment transactions |
| two accounts of one name | the later one gets a number, and rows from an earlier text import do not match it |

Findings a person should know about are warnings, and the import goes ahead:
unreadable or deleted rows, dates off Quicken's noon convention, lines that do not
add up, unknown types, shared names, links that lead nowhere.

- **Quicken may be open.** Purser opens the file read-only, creates nothing beside
  it and honours another program's locks. A file with a rollback journal beside
  it is refused. With a write-ahead log beside it, a private copy of both is read,
  with a warning. An upload is the main file alone, so if it uses a write-ahead
  log the preview warns that recent changes may be missing.
- **The archive is what the reader took**, not the database, which also holds bank
  logins and account numbers Purser never reads.
- **Both routes need read and write scope.** An upload spends the server's disk,
  and the answer describes the ledger. Nothing is read before authentication. The
  upload is held in a private directory and deleted before the response; leftovers
  go at the next start.
- **Not imported:** check numbers, the bank's original payee text, attachments,
  tags and budgets.

#### The Quicken file is untrusted data

Anyone with an upload token chooses the file's contents, schema included, so
nothing in it runs:

- The connection is read-only and defensive: no extensions, no attached database,
  no functions, no views, no triggers.
- Before any table is read, the catalog is checked. It is read from its own table,
  never through an index the file carries, and any row not written exactly as
  SQLite writes it refuses the file: SQLite reads a catalog loosely, so a lenient
  check could miss a view that SQLite then loads. A view anywhere, or a table the
  reader needs that is virtual, defined twice or has a computed column, refuses the
  file. The reader may then read only the tables and columns it names; everything
  else is denied by default.
- Work is bounded. Past a bound the file is refused, except that a number or date
  out of range makes its value unreadable.

| Bound | Value |
|---|---|
| Time | a minute, plus a second per MiB |
| SQLite's memory; one value; one statement | 256 MiB; 16 MiB; 1 MB |
| A name (payee, account, security, category path) | 1,024 characters |
| Categories; nesting | 20,000; 32 deep |
| A number | 100 characters; zero, or from 10^-20 to below 10^13 |
| A date | 1900 to 2100 |

A file refused for any reason is a 422 that says what to do, or one line from the
command, with nothing written; names from the file are shown with control
characters escaped. The read runs in the server's own process: the person who
uploads the file is its owner, and these guards treat it as data.

#### Checking an import against the file

**Overlap with what the ledger holds.** Identity cannot recognise one history in
two shapes, such as a split that a CSV export wrote as one row per line. So for a
Quicken file the preview and the commit list each month where the account already
holds rows and would end up different from the file. The entry offers a cutoff that
imports only what is older. It warns and does not refuse, and it never matches the
rows itself: equal amounts on a day would sometimes drop a real row (decision 172).

**The reconciliation report**, also for a Quicken file, compares each account's
running balance in the file with the ledger:

| Date compared | Why |
|---|---|
| each 31 December | the latest years, 20,000 dates across the report |
| the last row imported | the end of the file's history |
| the day before the cutoff | the last day with the file's rows and nothing of the feed's |
| the day before the feed | the file against the bank itself, for an account with a starting balance (§7.5) |

Each difference is split into what explains it: rows waiting uncleared, transfers
booked on their other side's date, old uncleared rows left out, the starting
balance. What remains is `unexplained`, and the account's status is `matches`,
`explained` or `differs`. Rows not booked are counted by reason with their totals.

**`close_closed`** closes, after the rows are in, each account the file shows as
closed, on the file's closing date or its last transaction's if later. It closes
only an account with a zero balance and no expected row that no other file account
shares; any other stays open and is listed with the reason. Investment accounts
the request maps are closed by the investment import (§7.6), after both halves
have written.

### 7.3 Balance check after a sync

Every successful sync ends by comparing the balance the feed reported for each
account with the ledger (`purser/feed/drift.py`). It catches missed rows,
duplicates, gaps between fetches and sign errors at the next sync instead of at
the next reconciliation. It is the external counterpart of the nightly job's
comparison of stored balances with postings (§3.5).

**It warns and never gates.** The check writes nothing to the ledger, adjusts
nothing, and never fails a sync, even through a bug of its own. A person acts on
a difference, by reconciling the account to its statement (§3.7). It runs at the
end of a sync only, never for a backfill page or a re-import after mapping.

| Term | Meaning |
|---|---|
| **basis** | what a bank's balance counts: `posted_only`, or `pending_inclusive` |
| **delta** | the reported balance less the ledger's figure on the account's basis |
| **drift** | any delta that is not exactly zero |
| **pin** | a basis an admin set for the account |
| **observation** | what one sync recorded about one account's comparison |
| **episode** | a run of consecutive syncs with the same nonzero delta |

#### Which accounts are checked

- An open, mapped checking, savings, cash or credit-card account
  (`drift.ELIGIBLE_TYPES`): the accounts whose balance is their postings. The
  same set decides which open pendings widen a sync's window (§7.1) and which
  accounts reconcile to a statement (§3.7).
- A brokerage account an admin opted in with `feed_balance_is_cash`, allowed
  only while its holdings are entered in Purser: its feed balance is its cash (a
  cash sweep). It is opt-in because many brokers report the whole account value
  (decision 103). It joins this check, not the other two uses of the set.

Not checked: loans and property, whose reported balance already moves them
(§8.10, §8.11); any other brokerage (§7.4); an account with no readable
`balance`, or whose bank id two logins of the fetch share. Card signs need no
flip: SimpleFIN reports a card as negative when owed, as the ledger does.

#### What is compared

The ledger's figure is the live sum of the account's postings dated through the
ledger day, on the account's basis. It is not the stored running balance, which
is stale inside the sync's own transaction. Two things the bank has not shown
are left out:

| Left out | On which basis |
|---|---|
| Not cleared movements within the feed's coverage: a manual or entered scheduled transaction, a split entry or a transfer's side with no bank row and no cleared mark (§5.20) | both |
| Movements the bank still shows as pending | `posted_only` |

File-imported history and Purser's own bookkeeping rows stay in. The account is
clean only when the reported balance equals the figure on **its** basis; a match
on the other basis does not make it clean. The feed's `available-balance` is
never used: on a card it is the remaining credit, a different quantity.

#### The basis: learned or pinned

Whether a balance counts pendings is a property of the bank, so the basis
belongs to the account and not to one sync (decision 64).

- **Learned.** Over the account's last 20 observations (`BASIS_WINDOW_SYNCS`,
  this sync included), each basis's delta is followed from sync to sync, and the
  basis whose delta **changed on fewer steps** wins. The bank's true basis moves
  only when the gap itself does; the other one also moves with every pending.
  Changes are counted, not distinct values: a hold that comes and goes has two
  values but changes on every step, and a changing delta is what opens episodes.
- **Equal counts** (a first sync, a quiet account) keep the basis the previous
  observation recorded. With none recorded, the smaller absolute delta decides,
  and a tie is `pending_inclusive`, the balance definition used everywhere else.
- **Pinned.** `accounts.drift_basis_override` holds an admin's choice for a
  checked account whose history is short or misleading. The learned choice keeps
  running and is recorded beside the pin, so clearing the pin resumes where the
  history would be and inherits nothing from the pin (decision 83).

A wrong basis can report drift on an account whose other basis matches, until
its history or a pin corrects it. A change of basis changes the delta and so
opens one new episode.

#### When a warning is sent

A `balance.drift` event for a nonzero delta needs one of:

1. the account has no ledger activity at all, so nothing can be in flight;
2. the feed's `balance-date` is **strictly** newer than the account's newest
   posting through the ledger day. The same day does not confirm, because dates
   cannot order the events of one day. This keeps a newly mapped account quiet
   while its delta shrinks from sync to sync. Both sides are UTC dates here, the
   frame of imported rows; everywhere else a balance's day is the ledger day of
   its instant;
3. the previous sync observed the identical delta (two syncs in a row).

A missing or unreadable `balance-date` disables rule 2 only.

**One event per episode.** An event is held back only while the previous
observation has the same delta and was already sent. A changed delta sends a new
event. A drift that resolves and later returns at the same delta is a new
episode and warns again; a check that the event's `dedup_key` exists would
silence that second warning for good. The state of an open episode is carried
forward over a sync whose payload omits the account.

**The memory is the audit log.** Each observation, clean ones included, is
stored under `balance_drift` on the `connection.sync` audit row. The next sync
reads the newest row for the rules above and the newest 19 for the basis. A
backfill is audited under another action and never enters it; pruned audit rows
only shorten the history. A memory in the events table could not hold back its
own first event, and deriving again from the previous archived fetch is unsound
once a pending has posted.

The event carries both full ledger sums, not cleared movements included, so its
delta can differ from the reported balance less either of them.

Accepted: a charge the bank's balance shows before its transaction list does can
send one event, which resolves by itself; a vanished pending can send one beside
`pending.vanished`; and two manual syncs in quick succession can confirm early,
which moves the episode's one event forward and never adds one.

#### Where drift is shown

- The `balance.drift` event, and `whats_new` (at most three, with a truncated
  flag), each naming the basis and whether it is pinned.
- `GET /connections/{id}/discovered` and Settings, Connections: computed live
  from the latest sync's fetch and **not gated**, because it is how a person
  sees an account converge while setting it up; the events stay quiet until a
  difference is stable. Null ledger and drift figures mean the check does not
  apply; a ledger figure with a null drift means clean. An admin sees the basis,
  pinned or learned, and can pin it here.

#### The bank's balance on an account

An account read (`GET /accounts/{id}`, its `/balance` route, MCP
`account_balance`) carries `bank_snapshot`, the bank's latest report for that
one account (`purser/feed/snapshot.py`). Ordinary `read` scope covers it: there
is no separate permission for balances and none per account. Finding and
configuring connections stays admin.

- It reads the archived fetch of the latest sync. The read fetches, imports,
  reconciles and observes nothing. It is the latest report also when the ledger
  read around it is for a past date.
- It is an allowlist of financial facts: no provider identifier, bank account
  number or secret.
- Unknown is null, never zero: a missing or unreadable amount, one that does not
  fit the ledger's four decimal places exactly, a comparison that cannot be
  made. Why there is no figure (not connected, disabled, closed, never fetched,
  missing, ambiguous) is an explicit state.
- `balance` and `available_balance` stay separate, also when equal.
- The currency is the one the bank sent, never guessed. A balance sent with none
  is compared in the account's own (decision 395); another one is a mismatch.
- An instant's `balance_date` is its ledger day. A source that gives only a date
  gets no invented time, and an unreadable time is unknown. An ISO instant keeps
  its offset; an epoch is shown in UTC. Freshness is judged on this date with
  `feed_stale_days`; `fetched_at` is separate.

#### The comparison a person sees

An account page compares Purser's balance through the ledger day with the
bank's. The figures mean:

| Figure | Meaning |
|---|---|
| `purser_balance` | pending and posted movements through the ledger day |
| `difference` | the Purser balance less the bank's balance |
| `not_cleared_count` | the size of the account's Not cleared view |
| `not_cleared_total` | that view's movements that count in the balance, bank pendings included when the basis is `posted_only` |
| `unexplained_difference` | the difference less `not_cleared_total` |

The Purser balance breaks down into cleared, pending at the bank and not
cleared; history and bookkeeping with no mark count as cleared. A checked
account with no usable bank balance still returns this breakdown
(`register_balance`). Only setting or resetting a starting balance reads all
recorded dates instead (§7.5).

The comparison reaches further than the check: `drift.COMPARED_TYPES` adds loans
and every brokerage (decision 394). Only property accounts have none, also when
a feed is mapped to one. The check, its events, the pin and statement
reconciliation keep the smaller set.

- **A loan** compares its whole register with the lender's balance, on the basis
  its history selects. Every fetch moves the register to the lender's figure,
  and no split entry or transfer side on it waits for a bank row (§8.11). An
  open manual transaction or due bill can still match one, so the fetch leaves
  it out of that move. After a sync the difference is therefore those open
  entries and the entries dated since. A loan has no clearing marks:
  `not_cleared_count` counts its open manual transactions, `not_cleared_total`
  stays 0, and their amounts stay in `unexplained_difference`.
- **A brokerage with `feed_balance_is_cash`** compares as cash.
- **Any other brokerage** sets its cash plus its holdings against the broker's
  whole balance. The holdings are Purser's on the ledger day, with cash in
  transit (§8.4), valued at the market values of the **same fetch**; where the
  share counts differ, at that fetch's price per share. A holding the fetch does
  not price (not listed, or listed with no value or a zero one) keeps Purser's
  own value (decision 409). So a price that moved after the fetch makes no
  difference: a difference is cash or positions. This balance can differ from
  the account's balance elsewhere, which uses Purser's prices, and the page
  labels it so.

A brokerage is not compared when the fetch prices no holding while the account
holds shares (`no_holdings`), or when a held position has no value at all
(`unpriced_holdings`). It then returns no `register_balance` either, because its
balance is not known without its holdings.

### 7.4 Brokerage balance true-up

A brokerage account whose holdings come from the feed is reported as its
postings (its cash) plus its holdings' market value (§8.12). The broker reports
the whole balance in the same fetch, so the account's cash is the reported
balance less the holdings. When the feed sends a deposit without its buy row, a
buy without its deposit, or no row for a sale's proceeds, the postings are off
by that amount, and so is every balance and net worth. The true-up
(`purser/feed/trueup.py`) posts the difference.

It runs at the end of every successful sync, after all of that sync's imports
and after the starting balances are reseated (§7.5). Like the balance check it
never fails a sync. A backfill, refetch, re-import after mapping or archive
replay never runs it.

#### What it posts

All figures come from one fetch:

- **R** is the reported balance and **B** its date, the ledger day of
  `balance-date`.
- **H** is the holdings' value, read from the holdings set stored for the
  fetch's ledger day and valued as every reader values it (§8.3).
- **P** is the account's postings dated on or before B, pending included, less
  what still waits for its bank row: open manual and entered scheduled
  transactions, and waiting split entries (§3.3). An entered scheduled
  transfer's side counts from its bank row, or not at all while it has none.

When |R − H − P| is 0.01 or more, Purser posts **one** transaction for
R − H − P: posted, `origin = system`, dated B, against the system account
`equity.securities`, because that cash moved into or out of the holdings and is
neither spending nor income. Purser's cash and holdings then equal the broker's
balance, apart from entries still waiting. A gap under a cent is rounding in a
fund's price, not missing cash.

Each adjustment names its fetch in `brokerage_true_ups` (at most one per account
and fetch), is audited as `account.balance_true_up` with the figures it used,
and emits `account.balance_adjusted`.

**Waiting split entries.** A split's line on the account counts in its postings
from the split's date, while the broker shows the money only when its own row
arrives. The true-up holds back exactly the entries that wait, dated on or
before B, so a feed that is days late never causes an adjustment and then its
opposite (decision 185). Anything else in the difference is adjusted as usual.
An entry a person kept ("the feed won't send this row") no longer waits, and the
next sync corrects it; an entry dated before the account's coverage never waits.
The amount held and the number of entries are recorded with the outcome
(`held_for_split_entries`, `split_entries`, and the same values under the older
names `held_for_split_cards`, `split_cards`).

#### When it posts nothing

It acts on a mapped, open brokerage account with `holdings_source = 'feed'`,
`balance_true_up` on and the currency of `equity.securities`. Each account's
outcome is recorded under `balance_true_up` on the `connection.sync` audit row:

| Reason | Case |
|---|---|
| `in_step` | the difference is under a cent |
| `split_entries_waiting` | nothing is left once waiting split entries are held back |
| `closed`, `manual_holdings`, `off`, `currency` | the account is not one it acts on |
| `already_adjusted` | this fetch already adjusted the account |
| `no_balance`, `no_balance_date` | the feed did not send one |
| `balance_date_mismatch` | B is after the fetch's ledger day |
| `stale_balance` | B is more than `feed_stale_days` before it |
| `no_holdings` | the feed lists none: the balance is then a cash figure, which the balance check's opt-in is for (§7.3) |
| `partial_holdings` | the payload lists a symbol twice, and it is stored once |
| `holdings_mismatch` | the stored set is not what this fetch reports |
| `unpriced_holdings` | a holding with shares has no value |
| `unvested_holdings` | a holding has fewer vested units than it holds, and the balance may count the others |
| `cash_mismatch` | the provider's own cash figure disagrees |

**The stored set is trusted by its content, not by the fetch that stored it**
(decision 130). The first set of a day stays, and a later fetch adds only the
symbols it lacks. A later fetch that day adjusts while the set holds only feed
rows, the same symbols, and the same quantities and values at the columns'
scales. A price that moved during the day waits for the next day's first fetch.

**A provider that states the cash.** Plaid lists the account's currency position
beside its holdings (§7.7). The true-up then posts only when R − H agrees with
that cash within a cent; agreement is the evidence that a gap is cash and not a
difference in reporting. Otherwise it posts nothing, the provider's figures
stand, and the account's feed status shows the difference. SimpleFIN states no
cash.

#### A possible wrong sign

A row imported with the wrong sign leaves the postings twice its amount away
from the broker. When twice the amount of one row this fetch imported on the
account, or twice the sum of its rows that share a normalized description,
equals the adjustment exactly with the opposite sign, the audit row and the
event carry `suspect_sign` with those rows, and `whats_new` lists the adjustment
under `suspect_true_ups`. It is a hint and the adjustment posts either way
(decision 165). A missing buy row gives the amount once, which is the true-up's
ordinary job. Repeated adjustments in one direction are no signal either: a
broker that never sends buy rows produces them.

#### The row, and the switch

- The adjustment is bookkeeping, not a trade or the copy of a trade's cash
  (§8.4). Its system leg keeps the matcher, the transfer pool, rules, schedule
  detection and the classifier away from it. The register labels it a balance
  adjustment, and it never needs review.
- A person who knows what the gap was may recategorize it. There is no separate
  undo: the next fetch's true-up corrects a wrong figure, and takes back what a
  late buy row explains.
- `balance_true_up` turns it on or off per account (write scope: it decides what
  Purser books in the person's ledger and is not feed configuration). It is on
  by default for feed holdings. Turning it off keeps past adjustments. Switching
  the holdings to entered in Purser clears it, and back to the feed turns it on.

When an account's investment history first arrives, its adjustments are taken
back and a starting balance stands in their place (§7.5).

### 7.5 Starting balance from the bank

A feed delivers about three months of rows and no balance from before them, so a
newly mapped account's postings are far from what its bank reports. The
**starting balance** is one system entry that stands for everything before the
first row Purser holds (`purser/starting_balance.py`).

- **It is idempotent.** An account has at most one, and asking again returns it.
  A reset replaces it in place.
- **Balances stay put.** Older history that arrives, or is removed, never
  changes a balance on or after the **horizon**, the earliest row the account
  held when the starting balance was set.
- **It is equity, not income.** A category would put a whole balance into
  income.
- **It is not a reconciliation** (§3.7). It records none, and setting, resetting
  or removing it is never refused because the account was reconciled (decision
  215).

#### Who can have one, and how it is asked for

An open, mapped checking, savings, cash or credit-card account whose latest sync
reported a balance in its currency that is not stale. Anything else is refused
with a code that names why. A loan or an asset takes its value from the feed and
needs none; a brokerage gets one only when its investment history arrives.

It is asked for, never implied: with `starting_balance: true` when mapping
(`POST /connections/{id}/map`), where it is set after the re-import and silently
skipped if it does not apply, or on an existing account by `POST
/accounts/{id}/starting-balance` or MCP `set_starting_balance` (write scope,
with `dry_run`). The API's default when mapping is off. The form's is on for a
new account and off for an existing one, whose ledger may be deliberate.

#### What the entry is

`amount = reported − before(basis) − older`

- `reported` is the bank's balance in the feed's sign, which is the ledger's.
- `before(basis)` is the account's ledger sum over **all** recorded dates at the
  moment it was set, on a basis (§7.3). All dates, so that rows a bank dates
  ahead of the ledger day count and there is no day to wait for. What still
  waits for its bank row is left out: open manual and entered scheduled
  transactions and waiting split entries. An entered scheduled transfer's side
  counts from its bank row, or not at all while it has none.
- `older` is the sum of the account's live rows dated before the horizon, zero
  when it is set.

The entry is a posted transaction, `origin = system`, against
`equity.opening_balances`, dated the day before the account's earliest row. So
from the first row on, balances are what the bank would have shown, with no jump
on the day of setup. `account_starting_balances` keeps the facts it was derived
from. When the ledger already agrees, the amount is 0 and nothing is posted.

A file import's opening balances book to the same system account with
`origin = import`. They are history: the starting balance gives way to them like
any older row.

#### It gives way to older history

A row dated before the horizon is part of what the entry stood for, whether it
comes from a file import, a backfill, an archive replay, a transfer's other side
or a backdated entry. The entry is then **reseated**: `older` is computed again
and the entry replaced through a correction pair, dated the day before the new
earliest row. It moves by exactly minus the sum of the new rows, and history
that reaches the account's opening leaves it at zero. Removing older history
(the guarded purge) moves it back by the same rule.

- A row dated on or after the horizon is not older history. The entry stays and
  the balance check reports the difference, as for any account.
- A reconciliation on or after the horizon keeps its balance. An adjustment
  dated before it is itself an older row, so the next reseat cancels it.
- A split entry dated before the horizon never waits for a bank row, and the
  register shows it as covered by the starting balance.

#### It follows the bank's basis

A pin (§7.3) decides at once. A new account has no history, and the smaller of
two deltas that both lack the older history says nothing, so the entry is first
derived `pending_inclusive`. Afterwards only evidence counts: one basis's delta
changed on fewer sync steps than the other's, with no tie-break. When that shows
the other basis, and the two sums differed when the entry was set, a reseat
derives the entry on it.

**Exception:** this never happens while the account has a reconciliation that
stands. The person's reconciliation already took in the pending difference, and
the switch would post it a second time. Example: the bank says 1,000.00, posted
only, with rows of −40.00 posted and −15.00 pending. The entry is 1,055.00
pending-inclusive, and a reconciliation at 1,000.00 posts −15.00. Switching the
entry to 1,040.00 would leave the account at 985.00. Voiding the
reconciliation's adjustment lets the switch run again.

#### When it is reseated

- **After** every sync (before the true-up reads the postings), backfill,
  refetch, archive replay, file import and mapping. Each account is on its own:
  a failure never fails the import, and an account another writer holds is
  skipped, because an automatic writer never waits. The next pass takes it.
- **At once**, by the write itself, for a void or restore, a split write or its
  undo, a merge or unmerge, and the guarded purge.

An import's audit row lists the entries it changed under `starting_balances`.

#### Voids, restores and merges

A bank line the stored sums counted was in the bank's figure when the starting
balance was set. So voiding a line moves the account's balance **only by what
the starting balance did not count**:

- A duplicate the sums counted leaves them when it is voided. The entry grows by
  the same amount, and the account still agrees with its bank.
- A line that arrived later moved the balance when it came, and its void moves
  it back.
- A restore puts back what the void took out; when the starting balance was set
  while the line was voided, the sums take the restored row's amount.
- A merge takes out what the sums held for the entry's line and an unmerge puts
  it back, so neither moves a balance from the horizon on.

One function decides what the sums hold for a line, `counted_for_line`. A line
counts when it first reached Purser at or before the moment the starting balance
was set: a feed row by the time of the fetch that delivered it, any other row by
when it was written. The amount is the one the line had then; a later correction
by a person does not change it.

**It fails closed.** Where the amount counted cannot be known, the void or merge
is refused. That is so when the line's rows were imported again since (a purge
and a replay), or when it was then a pending whose amount was edited in place
since. The remedy is one call, a **reset** (`reset: true` on the same route,
`set_starting_balance(reset=true)`): it sets the starting balance again from the
bank's latest balance and the ledger as it is now. Then the void goes through.

Known limits:

- After a purge and a replay, every void of a line that existed when the
  starting balance was set is refused until a reset. The replay also drops the
  record of a voided pending that the bank later posted; balances and events are
  unchanged.
- A voided pending never moves the starting balance. On a `pending_inclusive`
  basis, a duplicate pending counted at the first sync and then voided leaves
  the account off by its amount until the bank posts it, and the balance check
  shows it.

#### When investment history first arrives

A feed-holdings brokerage account is mapped for its holdings and has true-ups
but no rows. When its first cash rows arrive from Plaid (§7.7), its past must
start somewhere, without moving today's balance. The import then **lands** the
history (decision 194).

**When.** The account's holdings come from the feed, it has no starting balance
and no row of any import, and this import brings it at least one cash row. It
happens once.

**The figure** is taken before any row lands:

| The account | Figure | Day B |
|---|---|---|
| keeps in step with the broker, and the fetch gives a cash figure the true-up would trust (§7.4) | the broker's cash | its balance day |
| otherwise (switch off, figures that disagree, unvested units, a stale balance) | Purser's own cash, pending included | the fetch's ledger day |

**What happens**, after the import's own passes, so that a row absorbed into a
person's transfer is not counted twice:

1. Every standing true-up is reversed to zero
   (`account.balance_true_up_reverse`). One a person recategorized is theirs and
   stays. One that another writer holds also stays and counts as a row.
2. A starting balance is set so that the account's balance on B is the figure.
   Its horizon is the account's earliest row of any kind, never after B.

With the broker's figure, the account ends on the broker's cash on B even when
that moved since the last sync. With Purser's own cash, no balance from B on
changes. An account that was reconciled while its holdings were entered in
Purser lands the same way, so its reconciled day may move.

**Afterwards** it is a starting balance like any other: older rows take its
place, and voids and merges follow the rules above. Two things differ:

- It cannot be reset (`account_type`). Where a void or merge cannot tell what it
  counted, the remedy is to **remove** it: the account then reads from its rows,
  and where the true-up runs, the next sync puts today back on the broker's
  figure.
- A row dated inside the window that arrives late, or a void of a row it did not
  count, moves past days. The next true-up corrects today, and the past days
  stay moved.

A split entry a person dated inside the landed history waits for its bank row,
as on a bank account.

#### Editing and removing it

- The register labels the entry a starting balance, and it never needs review.
- An edit, a recategorize, a split, a match and a transfer merge are refused.
  The refusal names the two ways to change the account's balance: reconcile to a
  statement, or remove the starting balance. A file's opening balance is refused
  an edit with its own message.
- `DELETE /accounts/{id}/starting-balance` and `set_starting_balance(remove)`
  reverse it to zero, and nothing keeps it afterwards. On a closed account,
  removing and resetting are refused.
- Every write is audited as `account.starting_balance` with its `reason` (`set`,
  `reset`, `older_history`, `basis`, `removed`, `history_arrived`) and emits
  `account.starting_balance_set`; a reset or a removal that leaves the entry as
  it was is audited only.

### 7.6 Investment accounts from a Quicken for Mac file

The Quicken for Mac data file (§7.2) also holds the investment accounts. Their
history is read by `purser/core/quicken_mac_investments.py` and recorded by
`purser/quicken_investments.py`: share counts and closes as holdings entered in
Purser (§8.2, §8.3), cash as ordinary posted rows. No trade is recorded as a
trade, and no lot or realized gain; cost basis comes from the broker's own list.

"The register import" below is §7.2's import of the bank, card and loan accounts
of the same file; the two are the halves of one import.

#### Whose history: one source per date

| The Purser account | What the file gives |
|---|---|
| holdings entered in Purser | the whole history, or the days before a `cutoff` when the request sets one |
| holdings from the feed | only the days strictly before its `cutoff`, which must be set at the feed's first snapshot date or earlier; refused otherwise |
| set to feed holdings, mapped to a feed, no snapshot yet | refused |
| set to feed holdings, never fed | switched to holdings entered in Purser by the commit |
| created by the request | created as a brokerage account with holdings entered in Purser; another type is refused |

On a feed account the events stay as read-only history, and the days before the
feed's first snapshot are projected from them as a manual period (§8.1, §8.2). A
close stored later for one of those days projects them again. The last two rows
choose an account's holdings source, so they need the admin scope; without it
the whole request is refused with 403, naming the accounts. The command `purser
import-quicken` is an operator's and has no such refusal.

Several file accounts may map to one Purser account: their counts are summed per
symbol, the earlier cutoff is the account's, the report compares their sum, and
it closes when all of them are closed. A security's **symbol** is the request's
`security_map` entry for it, else the file's ticker when Purser can store it. A
held security with neither is refused at the commit.

#### Reading the file

- The file goes through the register reader's hardened opener, with its bounds
  and this reader's own list of the tables and columns it may read (§7.2).
- Numbers are never used as floats. Counts are kept to ten decimal places, a
  count after a split to six. A row whose time is not 12:00 UTC is read as its
  UTC day and counted in a warning.
- Only share-moving actions change a count; an income row's shares are
  information. An action the reader does not know moves shares only when the
  file's own lot table says so.
- **The reader checks itself.** A position's derived count must equal the sum of
  the file's own lots, within one unit of the tenth decimal place. One that does
  not is reported (`unverified`) and left out, never recorded.
- Splits Quicken downloaded with the quotes are not applied, because Quicken's
  own accounting does not apply them. One that falls while an account held the
  security, with no split row within a week, is listed for the person to decide.

#### Share counts

A position is recorded in one pass (`purser/holdings/history.py`) as the count
at the end of every day it changed. Days after today are left out, and a count
below zero is recorded as zero and reported.

- A day's count is a `set_quantity` event.
- Shares added or removed with no cash are their own event before the day's
  count (a `buy` with `funded_from = 'none'`, or a `transfer_out`), so
  performance counts them as money added or taken out (§8.6).
- A split is a `split` event when it has whole-number terms, the symbol comes
  from one security in one file account, the position held shares the day before
  and no other split stands that day. Any other split is folded into that day's
  count and reported.
- Two securities given one symbol are one position: their counts are summed and
  their splits folded.

**It is idempotent.** Only what the position does not already show is written,
so the same file writes nothing the second time, and a count a person recorded
for a later day stands. A changed file corrects an earlier import only on the
days it still lists:

- Shares added or removed with no cash that the file no longer gives for that
  day are reversed.
- A count that differs is followed by a new count. The stored one is reversed
  only when such a shares event is written on its day, so that the event comes
  first.
- A recorded split, and every event on a day the file no longer lists, stays.

A position is left out and reported as a conflict when its symbol has only
closed positions, when a later event would make its count negative, or when the
account is closed.

#### Closes

The file's closes are manual closes: they win over a provider's close of the
same date, and a provider completes the other dates (§8.3).

- Recorded are the closes dated while a mapped account holds the symbol, and the
  one in effect on the first such day. `price_dates: month_end` keeps each
  month's last close, those in effect on a change day, and the newest.
- A stored manual close that differs is **kept** unless the request sets
  `replace_closes`: an audit row counts what it replaced and not the old values.
- `skip_providers` marks symbols priced by hand before the first fetch, so a
  listed security with the same ticker never prices the holding.
- Where securities sharing a symbol disagree, the longer history wins, and the
  disagreement is reported.

#### Cash: which half writes what

| Line of an investment account | Booked as |
|---|---|
| cash side of buys, sells and reinvestments | one row a day, netted, against `equity.securities`; nothing when it nets to zero |
| dividend, interest, reinvested income | income; a reinvestment is income of its cost, and the opposite in the day's securities row |
| any other row | the file's category; none is the uncategorized placeholder |
| opening balance | against `equity.opening_balances` |
| transfer between two mapped investment accounts, both sides inside their histories | one transfer, written from the sending side on its day; nothing when both map to one Purser account |
| transfer with an investment account whose side is not imported | one uncategorized row on the side that is |
| **transfer with a register account** | **never here**: the register import writes both legs |

Each half writes only its own lines, so the two add up to the file's cash
exactly, in either order, and neither doubles the other. Run alone, this half
leaves the account short by its register transfers and reports by how much.

- **Categories.** The request's `category_map` decides first. Quicken's own
  dividend and interest categories default to `income.dividends` and
  `income.interest`; any other gets one path for all its lines, rooted as the
  register import roots it.
- **Balance-only categories** send a row to the balance-adjustments category, as
  in the register import: a cash plug is neither income nor an expense.
- **Overrides** (`category_overrides`, §7.2) decide income and other cash rows,
  amount and date conditions included. An `[Account]` target marks the row as
  the other side of a transfer Quicken did not link. When the register half
  books a matching leg on this account (same amount, dated within the smaller of
  the two entries' `within_days`, nearest first, each used once), the row is
  that transfer, on the register leg's date, and is not booked here. Otherwise
  it keeps the file's category and is reported unpaired (decision 178).

**Identity.** A row's identity is a content hash in this half's own namespace,
per file account (`quicken-investments:`, apart from the register import's
`qif:`), so a second run writes nothing. A day's securities row is identified by
its day alone: when the file's trades for a booked day change, the day is
reported and left as booked.

#### The handover to a feed

From an account's `cash_cutoff` on (default: its `cutoff`), cash rows are the
feed's. For an account that already has a feed row, the preview suggests the
first row Purser holds on it from any source but a file import, and compares the
candidate dates.

On an account whose feed keeps its balance true (§7.4), the feed's days were
made right against the rows Purser already held, so the file's cash carried past
the cutoff would count twice. The commit therefore books **one row on the
cutoff** against `equity.securities` ("Cash before the feed"): minus the sum of
the file-import rows dated before the cutoff, of both halves and of earlier
runs, less any handover already booked there. Rows Purser held from another
source stay as they are. Before the cutoff the cash is the file's beside them;
from it on, exactly what it was. A later run books only the difference.

#### One request for both halves

`POST /import/quicken[/preview]` and `purser import-quicken` take an
`investments` block for the investment accounts their `account_map` names. Both
halves then commit in one transaction, the register half first, so no transfer
waits for a later run. The preview counts what the register half adds, so the
handover and the closing it shows are the commit's (decision 175). The routes of
this half alone, `POST /import/quicken/investments[/preview]`, serve a later run
without the registers.

- All of these routes need **read and write** scope: write because an upload
  spends the server's disk, read because the answer says what Purser holds.
  `PURSER_QUICKEN_MAX_FILE_BYTES` limits the upload.
- The commit refuses the whole request before it writes anything: an unknown
  name, a held security with no symbol, a feed account without a valid cutoff.
  It plans again under its locks, so what it writes is what it checked.
- **Archive first.** What the reader took from the file is stored in
  `raw_fetches` (source `quicken`) before the first write; the same file again
  archives nothing.
- It is audited as `quicken.investments_import`, and each position it changed as
  `position.import`.

**Closing accounts.** With `close_closed`, an account the file marks closed is
closed after both halves have written: on the file's closing date, or its last
row's or share change's when later, never after today. Nothing is posted to
force it shut. It stays open, with the reason reported, when it has a cutoff
(`cutoff`), cash that is not zero (`balance`), rows still expected, which
closing would void (`uncleared_rows`), or an active schedule, a pending row or
another refusal of closing (`refused`).

#### What the preview and the result report

These are said and never changed; the person decides.

- **Share counts on either side of the cutoff**, per symbol on an account Purser
  already has: `no_later_count` when the file still holds shares the day before
  and Purser has nothing of the symbol from the cutoff on, and `count_differs`
  when the two counts are not exactly equal. The person maps the security
  (`security_map`) or records a count of 0 on the cutoff, which ends the note.
  On a feed account the hint offers only the feed's own tickers, with a share
  count, that no file symbol takes.
- **A later count** entered in Purser that differs from the file's last one.
  Neither note is given when a buy, sell or split comes first, because it
  continues from the file's count.
- **Cash that carries on**: the file's last cash stays in every later balance of
  an account that has rows of its own and no handover.
- **Feed holdings revalued**, in any account, because the file brings a close
  for a symbol the feed lists at zero (§8.3).
- **The reconciliation**, at every year end and today: per account the file's
  securities, cash and total beside Purser's, and the file's net worth beside
  Purser's, also without the file accounts the request leaves out. Cash that
  overrides booked with no row of the file's own behind it is given apart, so
  the rest of a cash difference is truly unexplained. From a handover's cutoff
  on, the cash booked by overrides is zero, because the handover took it out.

### 7.7 Bank feed sync (Plaid)

Plaid is an optional second bank feed that a person sets up with **their own**
Plaid keys; SimpleFIN is the default. It reads **investment accounts only**:
holdings, balances and investment transactions. Bank and card accounts at a
linked institution are counted and reported as not read (#688 tracks the rest).

**Status.** Plaid is in every release and switched off unless
`PURSER_PLAID_ENABLED` is set. Off:

- every `/plaid` route answers 404 before authentication (that a version leaves
  Plaid out is no secret);
- `GET /config` says `plaid_enabled: false`, and the web app shows Plaid as
  "Coming soon" with nothing to start or repair.

Nothing else reads the switch: a link made while it was on keeps syncing and
still reaches Needs attention.

One bank login at Plaid is an **Item**, and one Item is one Purser connection
(`plaid_items`). A Plaid Trial plan allows a few Items, and a used one is never
given back.

#### Keys and who may act

- `PUT /plaid/keys` stores the client id, the secret and the environment
  (`sandbox` or `production`). The two keys are encrypted, write-only and
  audited only as set or unset. They are standalone settings with no `PURSER_*`
  default, refused by the general config routes, and re-encrypted by `purser
  admin rotate-key`. A key that is not printable ASCII is refused, since a
  request header could not carry it. A refusal never repeats the request body.
  The test makes one free call.
- Every call goes to the stored environment's host and a fixed path. Redirects
  and proxies from the environment are ignored, and no request parameter chooses
  the host. The environment cannot change, nor the keys be removed, while a link
  exists (409).

| Action | Who |
|---|---|
| read the status; set, test or remove the keys | admin scope: an administrator's sign-in or an admin API token |
| start, read, continue or remove a link; repair one | an administrator's **own sign-in**, in a browser or on a native device approved for role access; an API token of any scope gets 403 |
| see how links stand (`feed_status`, `needs_attention`) | an agent, which tells the person; it never links, repairs or removes |

A link needs the person because it can spend an Item for good and its address
works for whoever holds it (decision 206). No bank credential passes through
Purser.

#### Linking, repair and removal

Linking uses Plaid's Hosted Link and polling, so it needs no public address, no
redirect address and no webhook.

1. **Confirm first.** The administrator sees the links Purser holds, each with
   Repair, and confirms before a session exists, because a session can create an
   Item before it finishes. One new link waits at a time (409 for a second).
2. **Start.** The session asks for investments, and for consent to transactions
   and liabilities with 730 days of history, so that reading them later never
   costs another Item. It offers institutions in the US and Canada, and the user
   id Plaid gets is an opaque HMAC, never a name or an email. Its address lives
   30 minutes, and any administrator can continue it.
3. **Poll.** The page polls while open, and the scheduler's `plaid.link_poll`
   every minute. One session is never exchanged twice.
4. **Exchange**, inside the public token's 30 minutes, unless the link is a
   **duplicate**: the same institution, and an account both links list with the
   same name, last digits, type and subtype. When nothing is known on one side
   it is not a duplicate. A transport error, rate limit or 5xx waits for the
   next poll; a definite refusal ends the session.
5. **Store, then sync.** The link is committed before anything else and the
   first sync runs in its own transaction, so a failed sync leaves a stored
   link. If storing fails, Purser never exchanges again: it logs the Item id and
   the institution (never a token) and tells the person to remove that Item in
   the Plaid Dashboard.

A session that ends without an exchange is recorded with its institution and
outcome, because an Item may exist. `GET /plaid` counts, as an estimate, the
Items created in this environment (removed ones included) and the sessions that
ended after the person reached the bank. It never says how many are left; only
the Plaid Dashboard knows.

- **Repair** is Plaid's update mode with the Item's own token. Nothing is
  exchanged, and the Item, its token and its account ids stay. It is audited
  (`connection.repair`) and a sync runs.
- **Remove** needs `confirm`. It asks Plaid to remove the Item, then clears the
  token, unmaps its accounts (their history stays, §3.4) and disables the
  connection. An Item Plaid no longer has is removed in Purser too; any other
  refusal leaves everything as it was. On a paid plan this is the only way to
  stop the Item's subscriptions. A SimpleFIN connection has its own route
  (§7.1).
- **Tokens are not rotated.** After a suspected leak, remove the link and link
  again (decision 192).

#### One sync

1. Read the Item once (Plaid limits that call per Item), then its holdings,
   unless the Item already reports an error the holdings call cannot pass, then,
   when the holdings came, every page of its investment transactions.
2. Archive all of it as **one** `raw_fetches` row before anything reads it. Each
   body is stored as sent, except that an exact echo of the access token, client
   id or secret is replaced; a shortened or re-encoded echo would pass. Request
   parameters are stored without secrets.
3. Import it, with no window. Then run the steps every sync shares: the balance
   check, feed health, the starting balances, the true-up and the audit row.

Holdings are read on every sync: every fetch then lists every account, and Plaid
bills them as a subscription, not per call.

| What goes wrong | Result |
|---|---|
| the Item or holdings call is refused for a reason that is not about the Item, the institution or data not ready (keys missing or rejected, any other Plaid API error), or gets no answer | the sync fails (`sync.failed`), status `error`, nothing archived |
| a rate limit on either call | `sync.failed` marked deferred, status unchanged, nothing archived; the next sync tries again |
| an error about the Item or the institution, or data not ready | archived and shown as the login's issue |
| the holdings do not come | no account is listed, so nothing is imported or trued up, and the login shows why; the accounts return with the next sync whose holdings come |
| the transactions call fails | only that history waits; holdings, balances and the true-up go on |
| an answer Purser cannot read or store | the sync fails and keeps nothing of it (decision 192) |

A link has the same daily limit as a SimpleFIN connection: 24 syncs in 24 hours,
refused (422) without a call. Refetch and backfill are refused.

#### The account set

A pure function turns the archived answers into the account set every feed gives
(§7, "The provider seam"), with every number a `Decimal` from the wire.

- **Balance date**: the balance's own time, else the last time Plaid updated the
  Item's investments, else the fetch's time.
- **Symbol**: the ticker, else the security's name, else `UNKNOWN #<tag>`. A
  symbol that two holdings of one account share gets the tag too. The tag is a
  short HMAC of Plaid's security id, so the id is never shown. Its key survives
  an encryption-key rotation, so stored symbols do not change.
- **Cash** is only a currency position in the account's own currency. A
  money-market fund, a cryptocurrency or anything else Plaid flags as equivalent
  to cash stays a holding, and so does anything ambiguous. The cash total goes
  to the true-up as the provider's own figure (§7.4).
- **Unvested units**: a holding is stored at its vested figures, the account is
  not trued up, and `feed_status` says so, because it reads below the broker's
  balance.
- **The account type** is stated (`brokerage`), so a mapping proposal is sure.
- **The mask** (the last characters of the account number) is kept apart from
  the name. Only the admin discovery returns it, to an administrator's own
  sign-in in the browser or on a device approved for that role (§9.4), so a
  person can tell two accounts of one name apart in the web app and in a native
  one. An API token of any scope gets `null` there. (decision 438) Every other
  reader, audit row, event and log line gets the name alone. Purser stores it
  for the duplicate check.

Plaid's errors become the issues every feed uses (§7.1), always in Purser's own
words, because Plaid's text can echo request fields:

| Issue | Case | What the person does |
|---|---|---|
| `con.auth` | the sign-in no longer works | Repair |
| `con.auth.bank` | locked, or the bank wants something first | act at the bank, then Repair |
| `con.auth.consent` | the bank's consent ends within 14 days | Repair |
| `con.accounts` | no accounts, or no investment accounts, were shared | Repair and share them |
| `con.removed` | Plaid no longer has the Item | link again, which uses another Item |
| `gen.not_ready` | Plaid is still gathering the data | nothing |
| `gen.unavailable` | any other error about the Item or the institution | nothing |

`_ISSUES` in `purser/feed/providers/plaid.py` maps Plaid's error codes to the
`con.*` issues. Every code listed there also stops the holdings call when the
Item reports it.

A `gen.*` issue never marks the connection as needing the person. It still shows
on a Plaid login, because the link is one login and its data did not come.

#### Investment transactions

A Plaid investment transaction becomes a cash row, a share movement, or both.
Cash rows go through the shared importer. Movements go to the append-only
`share_movements` (§3.1): they are facts that change no balance, and nothing
rebuilds past holdings from them. Performance reads the transfers in and out,
leaving out one that a cancellation names.

**The window is the whole 24 months on every sync** (at most 40 pages of 500).
Plaid's ids make a repeated row free. Plaid announces late history only by
webhook, which a home install cannot receive, so Purser never calls a history
complete.

**Whole or nothing.** An answer is imported only when every page came, Plaid
stated one total throughout and that many distinct rows arrived (`listed`).
Otherwise (`not_ready`, `partial`, `failed`) none of it is, because nobody can
know which rows are missing and a starting balance must stand for exactly the
rows that came. The next sync asks again.

**Identity** is Plaid's own transaction id under the keyed hash, so repeated
pulls and replays add nothing; a row without an id is skipped. The guards that
compare content (masked references, re-described rows, changed signs; §7.1) pass
over such rows.

| Plaid type | Cash row | Movement |
|---|---|---|
| `buy`, `sell` | marked a securities trade | `buy` or `sell`, signed by the type; none without a quantity |
| `cancel` | marked a securities trade, as stated | `cancel`, with the quantity stated (0 when none) and the id it cancels |
| `cash`, `fee` | uncategorized by its sign; rules and transfers apply | none, whatever quantity it carries |
| `transfer` | when it carries cash | `transfer_in` or `transfer_out` by the row's sign; subtype `split` is a `split` |
| missing or unknown | uncategorized | `adjustment`, when it carries shares |

- The cash amount is Plaid's `amount` exactly as stated, negated once into the
  ledger's sign. `fees` are never added or taken away; the movement keeps them.
- Shares with no security are an `adjustment`. Numbers are rounded, half to
  even, only where they are stored.
- A cash row is dated by Plaid's `date`; a movement by its
  `transaction_datetime` when there is one. Both dates are kept.
- Cash in another currency than the account's is not booked; its shares still
  move. An account in another currency than the ledger's takes holdings and
  movements and no cash rows.
- Nothing is flagged for review or matched: a trade whose cash sign disagrees
  with its type is booked as stated, and a reader finds the movement a
  cancellation names by its id (decision 193).
- Every row left out is counted by reason in the sync's `investment_history`.

**The trade mark** books a row to `equity.securities` at import, on an account
whose holdings come from the feed. Plaid states a structured type, so nothing is
read from wording. A person's categorize rule comes first, payee memory does
not, and a person changes the mark like any category.

**Which accounts take what.** A feed-holdings account records movements and cash
rows as soon as a whole answer arrives, and its first rows land as §7.5 "When
investment history first arrives" says. An account whose holdings are entered in
Purser records no movements, since its trades are position events, and refuses
the trade mark. It takes cash rows only from its `feed_start`, which Purser sets
to the ledger day when the feed first reaches it, so nothing a person entered
counts twice. The person can move it earlier, and the next sync brings those
rows; a later date removes nothing. It keeps that date after a switch to feed
holdings, until the person clears it. (Accounts mapped before Purser set this
date carry the day of that upgrade, with no audit row.) A bank copy of a
recorded trade's cash is handled as §8.4 says.

#### Plaid behaviour not verified in Production

- Row ids are stable over repeated pulls, refreshes and a repair: seen in the
  Sandbox only.
- Whether a public token is refused at a second exchange. The Sandbox accepts it
  and returns the same Item. Purser relies on neither.
- When an Item is created. The Sandbox creates it during the bank sign-in,
  before the exchange.
- A cancellation. The Sandbox never produced one.
- That a trade's `amount` leaves out its fee, as in the Sandbox.
- What a plan bills. The Plaid Dashboard is the authority.

#### Secrets

The client id and secret, every access token, and a waiting session's link token
and hosted address are encrypted (§9, "Encryption and secrets"). The last two
are cleared when the session ends, and the address goes only to an
administrator's own sign-in. A public token is never stored. None of them
appears in a log line, any other response, an audit value, an event, the archive
or an error's text, which carries only the endpoint, status, Plaid's error type
and code, and its request id. A test scans all of those places over a link's
whole life, refusals and an echoing error included.

#### Database errors in logs

This covers every database error Purser logs, not only a sync's
(`purser.logging.database_error_text`). PostgreSQL can quote a refused row, so a
log line names the error by its class, SQLSTATE, constraint, table, column and
statement, with bound values hidden.

- DETAIL, HINT and CONTEXT are always left out.
- The primary message is kept only for SQLSTATE classes whose message names
  objects and never values: 08, 23, 28, 3D, 40, 42, 53, 54, 55, 57 and 58. It is
  left out for a data exception (class 22, which quotes the value), and for any
  class not listed, a trigger's own `RAISE` among them.
- For a connection the driver could not make, its first line is kept (host,
  port, user and database, never the password).

#### The "Bank connections" attention type

This Problems-level type of Needs attention (`bank_connections`, §10.4) serves
SimpleFIN and Plaid alike. It has one item for:

- every bank login whose connection's latest sync recorded a `con.*` issue;
- a SimpleFIN connection whose Bridge refused Purser's own access (401, 402 or
  403) since its latest completed sync, with the code `con.access`. It clears at
  the next completed sync (decision 203). Any other failed sync is no item.

An item names the institution, the provider, the code and what the person does
(`action`: `simplefin_bridge`, `repair` or `link_again`). It offers an agent no
action, because no tool repairs a link or signs in at a bank. Its id is an
opaque reference (`bl_` and an HMAC), so an agent never sees a connection's or a
provider's identifier.

## 8. Investments, property, loans, net worth

This section owns what is held and owed beyond cash: share counts, their values,
tax lots, performance, the asset mix, hand-valued assets, loans, and net worth
over all of them. §3.1 has the tables, §7 the feeds that fill them, §10 the
agent tools and page kinds over them.

The rules everything below follows:

- A brokerage account's cash is its postings. Its securities are a holdings set
  beside them, and the two are added only when a balance is reported.
- A share count comes from one source per account and per date: the feed's
  snapshots or the positions entered in Purser. Lots never set the count of a
  feed account.
- Property and loans have no second model: their balance is their register.
- Purser never decides that a bank row is a trade, never infers a sale from a
  smaller count, and never estimates tax owed (§13).
- What is not known is null with a reason, never 0 and never a partial sum shown
  as a whole.
- The server computes every figure once, in `Decimal`; an app or an agent adds
  nothing up (§2 "Chart reads").

| Term | Meaning |
|---|---|
| **feed account** | a brokerage account with `holdings_source = 'feed'` (the default) |
| **hand-tracked account** | one with `holdings_source = 'manual'` |
| **position** | one symbol on one account, with its append-only **events** |
| **effective event** | one that counts: neither reversed nor itself a reversal |
| **holdings set** | an account's `holdings_snapshots` rows of one `as_of` |
| **set in effect** | on a day, the newest set at or before it |
| **the count** | the shares a holding has on a day, from the account's source |
| **manual period** | a run of days whose sets are hand-tracked |
| **own days** | the days on which the position's events are the count |
| **tombstone** | a manual row with zero shares that ends a holding |
| **lot**, **disposition** | shares acquired together; shares taken from a lot |
| **capture** | a broker's lot or award list, read by an agent or from a file |
| **in transit** | a trade's cash, from the trade date until the cash's own date |

"Hand-tracked" is a word for the code and this document only. What a person or
an agent reads says holdings come from the provider ("From SimpleFIN", "From
Plaid") or are "entered in Purser", and calls a close someone typed a "manual
price", because "tracked by hand" was confused with a symbol priced by hand
(decision 140). `scripts/retired-terms.txt` checks the docs, the skills and the
tool catalog.

### 8.1 Accounts, count sources and switching

#### Account kinds and groups

Every brokerage account, and no other, has an `investment_kind`, an
`investment_group` and a `tax_treatment`. The kind fills the other two unless
the same request sets them; either may then be set alone.

| Kind | Group | Tax type |
|---|---|---|
| `brokerage` (default), `stock_plan` | brokerage | taxable |
| `traditional_ira`, `401k` | retirement | tax_deferred |
| `roth_ira`, `roth_401k` | retirement | tax_free |
| `hsa`, `529` | other | tax_free |
| `other` | other | taxable |

- The group is a heading. The tax type is an attribute: it decides which
  accounts the Tax tab covers. Nothing that values holdings, balances or net
  worth reads any of the three.
- They are set at write scope, like an account's name. The mapping proposal for
  a new feed account reads the kind from the same words of the bank's name that
  propose its type (`ira`, `roth`, `401k`, `401(k)`, `403b`; otherwise
  brokerage), and the request may send another. Purser never asks: the Tax tab
  names the accounts it covers, which is where a wrong kind shows.
- When the open investment accounts span more than one group, the sidebar, the
  Accounts page and the Overview list them under Brokerage, Retirement and
  Other, in that order, each with its subtotal. With one group there are no
  sub-headings.

#### The two count sources

| | Feed account | Hand-tracked account |
|---|---|---|
| The count | the feed's snapshot, rows of one ticker summed | the position's events, projected into holdings sets (§8.2) |
| Feed's holdings rows | imported | left in the archived fetch and counted as skipped (§7.1) |
| Cash rows | imported as usual | imported as usual |
| Buys, sales, counts, transfers out | refused: the feed is the count | recorded as position events |
| Stock splits | recorded, for the lots only; no cash in lieu | recorded, for the count and the lots |
| Trade cash | the bank's rows, marked as trades (§8.4) | the trade's own row (§8.4) |
| A position exists | once a lot capture lists the symbol (§8.5) | from the first event |
| Lots | captures and linked vests | captures, buys and vests |
| Sales of lots | the broker's closed lots only | `sell` events only |
| Lots against the count | compared on a capture's day; the difference is shown | enforced on every day after every write |
| Cost basis | the lots' when they match the count, else the feed's | the lots', else a running average |
| Equity awards | yes | yes |

A new brokerage account is a feed account unless created hand-tracked, which
takes write scope only: with no feed mapped yet it changes nothing an importer
writes. Switching an existing account changes what the importer writes, so it
takes admin scope, like the other feed settings. An account has one source at a
time because readers take every row of the newest `as_of`: a date holding rows
of both would drop symbols (decision 88). A switch in either direction touches
no holdings row, position, event or lot. `list_holdings` reports the source of
the newest set, not the account's setting.

**Feed to hand-tracked.** The projection starts the day after the account's last
feed snapshot, so feed history is never rewritten. A position that carries lots
from the feed period starts with no count of its own: its lot writes are refused
until the person records the count there (`record_position`).

**Hand-tracked to feed.** It needs a feed mapping (422 without one). The
hand-tracked set stays in effect, so the switch day keeps its value, until the
manual period ends:

| Event | What happens to the open period |
|---|---|
| The first fetch taken after the switch | It ends, once. Manual rows dated on or after the fetch's day go, each hand-tracked position the fetch does not report gets a tombstone that day, the fetch's set imports, and net worth is re-marked from that date. A feed that sends cash and no holdings so leaves the account holding nothing. |
| A later fetch that day reports a tombstoned symbol | Its row replaces the tombstone. |
| The account loses its mapping (unmapped, closed, connection removed, or its bank account mapped elsewhere) | It ends that day, every position tombstoned. |
| The account is mapped onto another bank account | It stays open until that feed's first fetch. |
| No fetch arrives within `price_stale_days` | It stays open and keeps counting. The price job emits `holding.period_open` once per account and switch, and `whats_new` lists at most three such accounts: check the connection or the mapping. Time alone never ends a period. |

There is at most one row per (account, date, symbol). Tombstones are manual rows
and never move the floor "the account's last feed snapshot", so switching to
manual again re-derives the hand-tracked history with no hole. After the switch
back to the feed, the positions take only stock splits and lot writes.

**Own days** are the account's manual periods. The current period counts only
while the account is hand-tracked or its hand-tracked set is still in effect. On
a hand-tracked account that the feed never snapshotted, every day is an own day.
On any other day a position holds what the account's set in effect holds of its
symbol.

### 8.2 Positions, events and the projection

#### Events

A position's count is the history of its events, in the order of date, then when
each was recorded, with a split first in its day.

| Kind | Effect | Cash |
|---|---|---|
| `set_quantity` | the absolute count, with an optional total cost basis | none |
| `buy` | adds shares | taken off the account when funded from it (§8.4) |
| `sell` | removes shares | net proceeds, unless they go elsewhere (§8.4) |
| `vest` | adds an award's net shares (§8.5) | none |
| `transfer_out` | removes shares; never presented as a sale | none |
| `split` | multiplies the count by a ratio | none, but see cash in lieu |

- *Every write checks the whole timeline after it.* A backdated sell can push a
  later date below zero, so a refusal (422) names the first such date. An event
  dated after today is refused, because the projection runs only to today.
- *Average cost.* Where no lot sets the basis (§8.5), a buy adds `quantity ×
  price + fees`, or makes the basis unknown when it has no price. A sell removes
  `basis × sold / held` rounded to four places, so removed and remaining basis
  sum to the basis before. A `set_quantity` with a cost basis sets it; without
  one, a recount of the same count keeps the running basis, a changed count
  makes it unknown, and a count of zero has a basis of zero.
- *Corrections.* An event is never edited: a reversal row makes both inert. The
  right event then names the reversed one in `replaces` and takes its place in
  the day's order; without that it goes after the day's other events, and an
  opening count corrected after a buy of the same day would drop the buy. The
  replaced event must be reversed, on the same position and date, and is
  replaced once.
- *One position per symbol at a time.* An account has at most one open position
  per symbol, and the days two positions of one symbol occupy never meet, or a
  date would count the shares twice (409). A position occupies the days it holds
  shares plus the day it sold out, read from its effective events; the check
  runs after every event, recorded or reversed, and looks both ways. A position
  that never held shares occupies nothing.
- *Closing and reopening.* A position closes only while it holds nothing. It
  reopens so that a wrong final sale can be reversed, recorded again and the
  position closed again; reopening is refused (409) while another position in
  the symbol is open or a later one exists.
- Writes take write scope on every surface; a position has no pending state.

#### Stock splits

A `split` carries a ratio of whole numbers, `numerator:denominator` (2:1
forward, 1:10 reverse), each 1 to 1,000,000 and never 1:1 (decision 127).

- It takes effect at the start of its date, the first day the shares trade
  split, so every other event that day is in post-split shares. It is refused in
  the future, on a position that held nothing the day before, and as a second
  standing split of one day. On a feed day the shares held the day before are
  the feed's.
- The new count is the exact product rounded half to even to **six** places,
  though shares, prices and other quantities keep **ten**: a stored history must
  replay as it was recorded. The same six places apply to a lot's shares, its
  basis per share and a split-adjusted close. A coin does not split.
- The basis total is unchanged. Each lot keeps its remaining basis, acquisition
  date and term. The lots split together: exact new counts are floored to
  millionths and the millionths still missing go to the largest remainders, so a
  fully allocated position stays fully allocated.
- A lot's stored shares and basis per share stay as acquired. Every figure read
  from it (remaining, available for a backdated disposal, a disposal's basis,
  the highest-cost order, a capture's comparison) is in the shares of its day.
- Closes are stored unadjusted, as published. A close dated before a split that
  has taken effect by the day valued is divided by the ratio, so value is
  continuous across the split. A feed account's own rows and award units are not
  adjusted.
- *Cash in lieu* (cents, above 0) is the broker's payment for the fractional
  share: the post-split count less its whole number leaves in a `sell` recorded
  right after the split, priced so that its net proceeds are exactly that cash.
  §8.4's cash rules and §8.5's allocation apply to it. It is refused when the
  split leaves a whole number, and on a feed account.
- Reversing a split reverses its cash-in-lieu sale first; that sale is never
  reversed alone. A split recorded with such a sale while the account was
  hand-tracked cannot be reversed once the account is on the feed.

#### Batches of position events

A batch records up to 500 events of one position on a hand-tracked account, all
or nothing (decision 368). Each item is what a single call takes, or a vest of
an award. Over MCP the position is opened when none is open.

- Items apply in date order, and those of one day in the order given (a buy
  before the sale it funds). Each item runs its own checks: its cash, the
  double-count probe, its lot or allocation.
- The rules over the whole history (never below zero, the lots, the buy links,
  no overlapping positions) run once after the last item, and the projection
  runs once from the earliest date. So a purchase and the sale that emptied it
  can go in behind a lot capture together.
- A refusal writes nothing and names its item. For a whole-history rule that is
  the first item dated on the day it breaks, else null.
- The dry run is the default and returns a `plan_hash` over the request, the
  position's state, the account's `lot_method` and what each item would do. A
  commit with another hash is 409 `preview_stale`, with the new hash.
- A commit archives the request raw-first and records a `holdings_captures` row
  of kind `events`; lot freshness never reads it.
- The exact request again is answered with the first commit's result and writes
  nothing, also after the position closed or its events were reversed. A new
  `note` makes it a new request. Another position's commit is never its answer.

#### The projection

A hand-tracked account's holdings rows are a pure function of its events, the
closes, the last feed snapshot and today (`purser/holdings/projection.py`). They
are regenerable: only the rows that differ are rewritten.

- *Bounds.* From the first effective event, or the day after the last feed
  snapshot when later, to today or the close date.
- *Days.* A set is written on every event date, every date a trade's cash
  arrives, and every price date of a symbol held that day. Each set has a row
  for **every** position held that day.
- *Ends.* The day a position sells out gets a tombstone, or the previous set
  would stay newest and bring the shares back. So does a day whose trades took
  the count above zero and back to none, so that performance sees what such a
  trade paid. The first set also lists known positions at zero, so it replaces
  whatever came before.
- *No price.* A held position with no close has a null value: it adds nothing
  and reads report `no_price`, never 0.
- *Window.* A write projects only from its own date on, and the result must
  equal the full computation's rows from that date.
- *Transaction.* It runs in the writer's own transaction and lowers the
  net-worth watermark to the first changed date (§3.5), so nothing is
  rematerialized by hand. Locks go symbol, then account, then watermark, in
  every writer that starts holding a symbol or stores a close; another order
  deadlocks.

A feed account's manual periods behind the feed are projected too (decision
340): a close recorded, imported, fetched or dropped for one of those days
revalues them. The feed's own days are never touched, a feed account never gains
rows before its feed history unless manual rows are already there, and a
hand-tracked set that no fetch has ended yet stays as it is. Only the period
that is open today writes a set after today (a sale's cash landing later). A
Quicken investment import (§7.6) is what first writes the days before a feed's
first snapshot, which then are a manual period.

### 8.3 Valuation and prices

#### Which close values a holding

`security_prices` stores manual closes (`record_price`, one per symbol and date)
and provider closes. A third kind is computed on read and never stored: the
**feed-implied** close, market value over quantity of a feed snapshot. When
several accounts hold the symbol that day, the snapshot with the most shares
gives it.

1. The newest date wins. The source (manual, then a provider, then feed-implied)
   only breaks a tie within one date, so an old manual close never pins a symbol
   (decision 89).
2. One exception: a feed-implied close wins over a manual or provider close only
   when that close is more than 7 days older. It is dated by the day of the
   fetch, not by the session the bank priced, so by date alone it would outrank
   the real close of the latest session (decision 94).
3. A feed-implied close equal to the one before it keeps the day the value first
   appeared, so a value the bank has stopped updating ages and turns stale.

Dating by the trading session instead would need an exchange calendar and each
bank's own timing. Closes, feed-implied ones included, keep ten places. Every
close is range-checked again where it enters valuation, and a market value that
does not fit an amount is no value for that row, never a failure of the account.

Every writer of a close re-projects every account holding the symbol, whatever
its count source, from the earliest changed date.

#### Feed funds valued at 0

A plan's feed can report a held fund at market value 0, because no market-data
provider prices a plan-only fund. A feed row with `quantity > 0` and a value of
0 or null is worth `quantity × close`, the **stored** close in effect on the
row's own date (decision 92).

- It is applied on read, by every reader of a feed row's value: balances, net
  worth and its materialization, attribution, the balance series, the holdings
  reads and `readmodel.v1_holdings_latest`. The stored row is never rewritten
  and a non-zero feed value is never overridden.
- The rule exists twice, in Python (`core.feed_value`, through
  `holdings/overlay.py`) and in SQL (`overlay.FEED_VALUE_SQL` and the view).
  Both change together; parity tests pin them.
- The symbol is matched as `record_price` stores one (stripped, upper case). A
  feed symbol that can never be a ticker, such as a description, is
  `unpriceable`: reads say so and never advise recording a price.
- With no stored close the row is unpriced: null, never a silent 0. The price
  job emits `holding.unpriced` once each time a holding turns unpriced, and
  `whats_new` lists it. A close that gives a value too large for an amount shows
  with no value (`value_out_of_range`).
- The remedy is the fund's unit price, recorded with `record_price`. Weekly is
  enough, since the newest close carries forward. A close recorded or fetched
  marks net worth dirty from the first zero-valued row it can change.

#### Providers

| Setting | Values | Default |
|---|---|---|
| `price_provider` | `none`, `tiingo`, `eodhd` | `none` |
| `price_fallback_provider` | the same, not the same one | `none` |
| `price_crypto_provider` | `none`, `coinbase` (no key) | `none` |
| `price_stale_days` | days before a close is stale | 7 |
| `price_benchmarks` | up to five symbols; the first is the default line | `SPY` |
| `price_class_benchmarks` | one ETF per asset class | VTI, VXUS, BND, BIL, VNQ for US stocks, international stocks, bonds, cash, real estate; none for the rest |

- A provider sees ticker symbols only. Nothing calls one from an ordinary
  request path: the daily job and an admin's `POST /prices/fetch` do.
- A key is Purser's own write-only secret, never an env value, a log line or a
  response. It belongs to the provider it was entered for, not to the slot, and
  is sent to no other, so swapping providers never hands one the other's key.
- *Fallback.* A window either provider has answered for good is done. A window
  the provider fails, for any reason, is asked of the fallback, and the
  provider's failure is then not recorded as an answer. The provider's not-found
  is then not reported; any other failure is, even when the fallback answered.
- *Per symbol* (`security_settings`): its type (below), its ticker at each
  provider (`aliases`; changing one asks that provider's dates again), and
  `skip_providers`, for a holding priced by hand. Deleting a symbol's provider
  closes, for a ticker that matched the wrong security, keeps its manual closes
  and re-projects its holders; unless `skip_providers` is set, the next run
  fetches them again.
- *EODHD.* A bare symbol is asked as `.US`, a one-letter suffix is a share class
  (`BRK.B` becomes `BRK-B.US`), and a longer suffix is the exchange. Its 402
  means the day's limit is spent (20 calls on the free plan) and the window is
  asked again on the next run. The free plan serves one year: a longer window is
  asked as its last year first, so a refusal of the older part never costs a
  recent close, and a 403 on a window that ended more than a year ago counts as
  answered when no fallback is asked after it.
- Settings repeats the chosen provider's condition of use and links to it;
  Purser promises nothing about a licence (decision 240).

#### Crypto

A symbol's type (`security_settings.kind`: `security` by default, or `crypto`)
routes its prices. A coin is asked only of the crypto provider and a security
only of the other two, whatever is configured, because `BTC` and `ETH` are also
ETF tickers (decision 239). The type is set in the symbol's settings, or when a
position is created.

- Coinbase is asked for the USD pair: the alias, else the symbol when it reads
  as a pair (`BTC-USD`), else `SYMBOL-USD`. Another quote currency is refused.
- A candle's close is the close of that UTC day. The open UTC day is never
  asked. Windows are paged oldest first, at most 300 candles a request.
- With crypto prices off, or for a coin Coinbase does not list, a coin is priced
  by hand and shows as unpriced or stale like any other symbol.
- Changing a type deletes, in the same write, the closes the old type's
  providers stored (never a manual one) and re-projects the holders, so a coin
  is never valued from an ETF's close. A symbol retyped while the job runs
  stores nothing in that run.

#### The daily job and what it asks

`prices.fetch_daily` runs at 06:40 UTC, after the sync and before net worth is
materialized. It asks, in this order, so that a provider's limit never costs a
current holding its close:

| Order | Symbols | Dates asked |
|---|---|---|
| 1 | held today in a hand-tracked position, or zero-valued in a feed set of today | the held span, or the close in effect on each zero-valued row's date |
| 2 | the same two kinds, history only (a closed position, a closed account) | the same |
| 3 | every other ticker a feed snapshot holds | from a week before its first row to today while an open account's newest feed set holds it, else to its last row |
| 3 | the benchmarks, and the ETFs of the classes a stored target weights | from a week before the earliest day an investment account has a value or a live lot was acquired, to today; none without a securities provider |

- A held span starts a week before the first day held, since the close in effect
  on a weekend or holiday is dated before it, and ends today, on the account's
  close date, or the day before the sell-out. Two positions' spans stay apart.
- *An answered range is asked once.* `price_answered` keeps, per symbol and
  provider, the exact date ranges answered for good, never the span between the
  oldest and newest close, so a gap beside an island of old closes is still
  asked. An answer is final for dates at least three days old and up to the
  newest close returned; an empty answer or a not-found for such dates counts,
  and a too-recent "nothing" is asked again.
- *One failure stays alone.* Windows go newest first, each asked and stored on
  its own; each symbol's answers commit in one short transaction, and no
  transaction is open during a provider call. A failed window is asked again on
  the next run. An unusable close drops only its own row.
- Failures are reported with a reason once per symbol per day
  (`price.fetch_failed`), in the run's result and in `GET /prices/status`. A
  ticker known only from feed holdings that the provider does not list is quiet
  (`not_covered`), never a failure (decision 137).
- The job then re-projects every account with positions, which also picks up
  feed-implied closes and heals a missed trigger, and emits `price.stale` once
  per symbol per stale close.

**What can turn stale.** Only a symbol whose value today comes from a close: one
held in an open hand-tracked position, or a zero-valued fund in an open feed
account's newest set (judged on stored closes only). A position sold down to
zero but not yet closed is history.

#### Total-return data and benchmarks

Beside its unadjusted close, a Tiingo or EODHD row stores `total_return_factor`:
the provider's split- and dividend-adjusted close over the adjusted close of the
previous row **of the same answer**. Providers recompute their adjusted series
backwards after each dividend or split, so a stored adjusted close would go
stale; a ratio within one answer does not (decision 345).

- An answer's first row has no factor, and a manual close never has one. A
  window next to an answered range therefore overlaps it by 7 days, so the row
  at the seam gets its factor. In the overlap only factors are written, the
  newer answer's winning, and an answer's first row never clears one.
- The index chains factors between stored dates, each step from the first source
  (the provider, then the fallback) with a row on both dates. A step no source
  can take starts a new segment, and a figure whose two days lie in different
  segments is null, never a flat or price-only step.
- A coin pays nothing, so its index is the ratio of its closes, with no overlap.
- A ticker on EODHD's `INDX` exchange is `price_only`: an index without
  dividends, and reads say so.

**Your target mix** (`mix:target`, decision 374) is a benchmark for a scope that
has a target mix (§8.8): one ETF per class the target weights, at that weight,
rebalanced on every price date. It starts on the latest day within 10 days of
the opening on which every leg has a level, and applies today's target to the
whole period. It compares a scope only, never a holding or a lot.

### 8.4 Trades and their cash

Rows on `equity.securities` (§3.2), the other side of securities cash, have
these writers: a hand-tracked trade, the mark below (by a person, an agent or a
rule), the balance true-up (§7.4), a feed that states its trades (§7.7) and a
Quicken investment import (§7.6).

#### Rows marked as securities trades

On a feed account a buy or sell row is cash the feed's holdings already count,
so it is neither spending nor income. Brokers word such rows differently, so
Purser never decides which they are (decision 119).

- *The mark* (`securities_trade: true`, in place of a `category`) is the
  ordinary category edit of §4 with the category leg re-pointed to
  `equity.securities`, which is refused as a category everywhere. It is refused
  (422) on an account that is not a feed account (on a hand-tracked account the
  trade is a position event and the row is linked as its cash), on a transfer, a
  split or an expected row, and on a row a recorded trade holds.
- *Changing it back* takes a `category`. Editing the amount, date or label keeps
  the mark. A row a recorded trade holds, standing or reversed, is read-only;
  every other row on `equity.securities` is editable.
- A marked row stays out of the matcher, the transfer pool, schedule detection
  and rule candidates, and cannot become a transfer until it is changed back.
- *Rules.* A categorize rule may target a securities trade when its accounts are
  named and all are feed accounts, checked on create and on every edit of the
  target or the scope. It runs at import, in the nightly pass and in
  apply-history, dry run first. Rows of an account since switched to
  hand-tracked are skipped.
- *The rule a mark proposes.* Every mark files or refreshes one `trade_rule`
  suggestion, a draft categorize rule: the row's account, the first two words of
  its payee (else its description) as a prefix, and the row's direction. The
  fingerprint uses the text's blind index, never plaintext, and the headline
  names the account and direction only. Accepting creates a **draft** rule with
  its projected match count; activating it is a separate act.
- Nothing is proposed for a row with no text, when a securities-trade rule on
  the account (draft, active or disabled) already matches the row, after that
  draft was rejected, after a `counterparty` rejection (any trade rule for the
  account), or when the rule would have nothing to do (§6).

#### The cash of a recorded trade

| Trade | Cash | No cash when |
|---|---|---|
| `sell` | `quantity × price − fees` onto the account | `proceeds_to` is `none` (shares withheld for tax) |
| `buy` | `quantity × price + fees` off the account, only with `funded_from='cash'` | otherwise (a payroll plan purchase is funded from outside) |

The amount is rounded once, half up, to the cent, as a broker settles. The
shares are checked first, so an oversell is refused as such whatever the cash
would have met, and a dry run fails exactly like the call.

- *The posting* is one ordinary posted transaction, origin `system`, dated the
  trade date or a later `settle_on`, against `equity.securities`. The trade
  leaves net worth unchanged: the shares' value leaves as the cash arrives.
- Trades move cash in USD only. In an account of another currency a trade is
  recorded with `none`.
- *The double-count probe.* Before posting, Purser looks for the bank's own
  copy: a live two-leg row of that amount on the account with a category on the
  other side, dated from the trade to **five days after settlement**
  (`settle_on`, else the next business day). A copy refuses the write (409
  `cash_already_recorded`, naming the row). Then `transaction_id` links that
  row, or `force_cash=true`, audited with the row it posted over, says it is a
  different payment. A pending copy is linked once it posts. A row marked as a
  securities trade while the account was on the feed is a copy too, when no
  recorded trade holds it. Never a copy: a transfer, a split, a corrected
  original, a voided row, a recorded trade's cash, a balance true-up or a
  reconciliation adjustment.
- *The link* re-books the bank row to `equity.securities` by the ordinary
  correction pair. The row must be exactly this trade's cash: a posted head on
  the account in the account's currency, one real leg and one category leg, the
  trade's sign and net to the cent, dated from the trade to five days after its
  next business day (`settle_on` never widens this), and settling no bill.
  Anything else is a 422, never a re-booked sale.

#### The bank's copy that arrives later

A copy the feed delivers after Purser posted the cash is caught on every import
path (decision 104). A new row of exactly the amount of a standing trade's
Purser-posted cash is imported and linked as that trade's cash, and Purser's row
is voided in its favour (`superseded_by`). The row must be dated from the trade
to five days after the **later** of `settle_on` and the next business day. The
oldest such trade takes the row, and a trade takes at most one.

- Every reader of a trade's cash follows `superseded_by` to the live row.
- A pending copy is not stored (`skipped_trade_cash_pending`), because a link
  takes only a posted row. The later posted row takes over.
- A row outside the window, of another amount, or beside a trade already linked
  is an ordinary row. The drift check (§7.3) shows a double count left that way.
- A re-import changes nothing: the copy keeps its content hash.

#### Cash in transit

The shares leave the holdings on the trade date while the cash keeps its own
date: Purser's row on `settle_on`, a linked row on the bank's. From the trade
date to the day before the cash's date, the projection counts the cash (a sale's
proceeds, or a funded buy's cost as a minus) in the position's row, in
`holdings_snapshots.in_transit`. A held row has it added to its market value. A
position that holds nothing has a **carrier row**: zero shares, worth only the
cash.

- A held row with no value stays without one and counts as its cash in transit
  alone (decision 375). Only effective events count, so a reversed trade carries
  nothing.
- The cash is cash, not the security: it is left out of an unrealized gain and
  sits in the cash class of the asset mix.
- It counts once. A balance on the live postings basis, which already holds the
  future-dated row, leaves it out of the holdings addend (§8.12).
- Two alternatives were rejected. Moving the shares to the cash date fails
  because a count taken between the two dates already shows the sale. Moving the
  cash to the trade date puts the register out of step with the bank.

#### The cash and the shares move together

- A trade's cash row cannot be edited or recategorized. It, the bank row it
  linked and the correction chain between them (**trade cash lineage**) stay out
  of the matcher's candidates, the transfer pool and schedule detection. A row
  freed by its trade's reversal is ordinary again.
- Every explicit path refuses a row of the lineage (422): a transfer merge, a
  conversion to a transfer, a match or Mark paid, since sale cash never settles
  a bill, and `purge-feed-rows`, which names the trade to reverse first and then
  purges the row's whole chain. A bill matched to a pending copy is released
  rather than moved onto a row a trade claims.
- A link, a match, a merge and a conversion of one bank row exclude each other,
  so none passes a check on a state another is changing. Explicit paths wait;
  automatic ones skip a busy row until their next pass.
- *The undo.* Reversing the trade undoes its cash through the reversal pair,
  since a posted row is corrected and never offset. Purser's own row is replaced
  by one with both legs at zero, because a bare reversal would leave the
  heads-only running balances wrong. A linked row goes back to the category it
  had. A cash row that is no longer a posted chain head is refused.

### 8.5 Lots, captures and awards

A lot sub-ledger sits beside the share count and never replaces it (decision
107). Purser models, checks and serves lots and awards; reading them off a
broker's pages is the agent's job. Lots attach to a position under either count
source (decision 327); §8.1's table says what differs.

#### Lots

| A lot comes from | Counts from | Basis |
|---|---|---|
| a `buy` on a hand-tracked position that already tracks lots (or one that asks to start), unless its shares are kept out as `unallocated` | the buy's date | the cost with fees |
| a `vest` that does not link a lot | the vest date | the fair market value |
| a capture (an **adopted** lot) | the **end** of the capture's `as_of` day | the broker's |

- `acquired_on` sets the term; `effective_on` is the ledger day the lot counts
  from. An adopted lot can be drawn on only from the next day, because the
  broker's figure already left out that day's disposals.
- Several purchases and vests of one day are several lots (decision 191).
- A lot is live while its opening event is effective and it is not voided. Its
  remaining shares are its shares less its live dispositions.
- The shares no lot covers are **not in a lot** (`unallocated`): derived, never
  stored. A buy that opens a position's first lot starts lot tracking: earlier
  shares sit outside every lot, the basis becomes unknown, and later sales must
  name lots. The write says so, and MCP `record_buy` needs
  `start_lot_tracking=true` for it.

These rules are checked on the whole timeline after every write to a position
with lots, so no entry point bypasses them. A refusal is a 422 whose
`detail.code` names the rule.

| Rule | Code |
|---|---|
| On own days, the counted lots hold at most what the position holds | `coverage` |
| No lot goes below zero | `overdrawn` |
| A disposition draws on a live lot | `dead_lot` |
| It draws only from the day the lot can be drawn on | `before_lot` |
| Once any lot can be drawn on, every `sell` and `transfer_out` is allocated in full | `unallocated_disposal`, `allocation_required`, `insufficient_lots` |

`coverage` is checked only on own days (§8.1), always including each manual
period's first day. So a feed whose count fell, because a sale's closed lots are
not captured yet, never refuses a later write (decision 365).

#### Disposals

A disposition belongs to an event, or to the capture that reported a broker's
closed lot (below). An event names what it draws on:

- `lots`: each a lot id, the broker's reference, or `unallocated` for shares
  outside every lot; or
- a method: `fifo` (acquisition date, then ordinal), `lifo`, or `hifo` (basis
  per share, highest first; refused while a candidate has no basis). A method
  never reaches shares outside every lot.
- A `sell` that names neither uses the account's `lot_method` (`fifo` by
  default), but only when the counted lots cover the position's whole count that
  day (decision 370). Any other `sell`, and every `transfer_out`, is refused.
- A disposal on a day no lot can be drawn on yet, or of a position that tracks
  no lots, names nothing and takes the running average cost.

`lot_method` never records a sale on a feed account; there only the sell
estimate reads it. Average cost over lots is not offered, because it would
rebase the lots left behind. A backdated disposal draws only on shares no later
disposal consumed.

Each disposition of an event records:

- *its basis*, pro rata to the lot's total at four places; the disposition that
  empties a lot takes the remainder, so the parts always sum to the lot's basis;
- *its proceeds*, the sale's cash spread pro rata by largest remainder, so the
  parts sum to it exactly and none has the other sign;
- *its gain*, when both are known, and *its term*: `long` only **after** the
  one-year anniversary (February 28 for a February 29 acquisition).

#### Cost basis

A lot's basis is a per-share figure and a total, or unknown (both null). A given
total is authoritative and kept as given. Two figures are the same basis when
they agree within a cent plus a millionth a share.

What a holding's line shows, with `cost_source` naming it:

| Holding | Cost | `cost_source` |
|---|---|---|
| hand-tracked, no lot counted yet | the running average (§8.2) | `average` |
| hand-tracked, lots counted | the counted lots' remaining basis; null when any share is in a lot without a basis or in no lot | `lots` |
| feed, its lots hold exactly the feed's count and every basis is known | the lots' remaining basis | `lots` |
| feed, otherwise | the feed's own total (§7.1 "Feed cost basis") | `feed` |
| unknown | null, never read as all gain | null |

The rule is applied on read, by the same helper for every surface (decision
365). Stored feed rows are never rewritten, and `readmodel.v1_holdings_latest`
keeps the feed's stored basis. A total over several lines counts only the lines
whose gain is known (decision 121).

On a feed account the lots read also gives `over_count`, the lots' shares beyond
the feed's count, beside the shares not in a lot. A basis and a split by term
are unknown while either is not zero.

#### Captures

A capture is a broker's lot list as of a day: `complete` (each listed symbol's
whole list) or `partial` (only these rows). It takes at most 10,000 rows, open
and closed together, and 200 symbols, and works on any open brokerage account.
The first capture of a symbol on a feed account opens its position; the importer
never does, and a symbol that is no ticker is refused.

- *Preview, then commit.* The dry run is the default: a plan of changes and
  conflicts per symbol, and a `plan_hash` over the request, the plan and every
  fact it read. A commit recomputes the plan under the account lock and refuses
  another hash (409 `preview_stale`) and any conflict (409 `capture_conflicts`),
  unless `skip_conflicts` leaves out, whole, each symbol that has one. It
  archives the request raw-first, then applies.
- *Retries.* The exact request again is a no-op answered with the first capture.
  The same content at a later time records a capture for freshness (`repeat_of`)
  and changes nothing else.
- *The count.* On a hand-tracked account a complete capture recounts the
  position **up** to the broker's total with a `set_quantity` on `as_of`; a
  partial one never changes the count. On a feed account no capture recounts:
  new lots are checked against the feed's count on `as_of` only.
- A captured row with no shares that Purser never saw is skipped.

*Matching a row to a lot*, in order:

1. The broker's reference.
2. Else acquisition date, plan and ordinal. Rows with no reference that share a
   date and plan need distinct ordinals (422). A row with a reference that meets
   exactly one lot without one gives it the reference. A row that names a lot by
   reference gives its plan to a lot that has none.
3. Else *halfway to a buy* (decision 167): the one lot that an event opened,
   with no reference and no plan, acquired on the row's date and with the row's
   shares left on `as_of`. It takes the row's reference and plan.

*Conflicts.* A difference is never resolved by inference:

| Code | The broker's list says |
|---|---|
| `quantity_decrease` | fewer shares left in a lot: record the sale or transfer out that names it, or on a feed account capture its closed lot |
| `quantity_increase` | more shares left in a lot |
| `missing_from_capture` | a complete list leaves out a lot |
| `unexplained_decrease` | on an own day, a complete total below Purser's count with every lot accounted for |
| `basis_differs` | another basis than the known one; `basis_policy='replace'` takes the broker's while nothing drew on the lot, else `basis_locked` |
| `insufficient_unallocated` | the new lots exceed the shares not in a lot: for a partial list on own days, on any day from `as_of`; for any list on a feed account, against the feed's count on `as_of` |
| `coverage`, or another code of the table under "Lots" | with the list applied, a rule of the lots breaks on an own day; for a partial list on a hand-tracked account this reads `insufficient_unallocated` |
| `possible_duplicate` | a partial list's new lot could be one an event opened on that date; not on a complete list |
| `ambiguous_identity`, `identity_collision`, `identity_mismatch` | the row fits several lots, its key belongs to another lot, or its reference names a lot with another date or plan |
| `lot_after_capture` | the matching lot counts only after `as_of` |
| `stale_capture` | the capture is older (by `as_of`, then `captured_at`) than the newest applied for that symbol: compared, never applied |

Freshness of a capture (`captured_at`, `as_of`) is reported apart from the
freshness of the price.

#### A buy or vest that links a captured lot

A purchase the broker's list already shows must not count twice. The buy
**links** the adopted lot instead of opening one (decision 167). The lot must be
live, adopted, linked by no standing buy and no vest, acquired on the buy's date
(or an earlier `acquired_on` given), and hold the bought shares or fewer. The
cash moves as for any buy, once.

- *Basis.* A known lot basis must agree with the price paid (409
  `basis_differs`). An unknown one is filled from it, unless a disposal drew on
  the lot (422 `basis_locked`).
- *The shares count once, from the buy's date.* A recount dated from the buy to
  the lot's first day must absorb the linked shares, or the count would differ
  with and without the buy. This is checked after every write, so the reversal
  of that recount is refused too: 409 `link_not_absorbed`, with the first day
  that would differ. The remedy is `record_position` with the broker's count for
  a day in that range, recorded after the buy, or an unlinked buy.
- *The lot counts as the purchase.* While linked, it counts from the buy's date,
  derived on read and never stored, with what the capture counted plus what
  disposals up to the capture day drew on it, never more than was bought. Its
  basis is the buy's cost when every bought share is counted, else the capture's
  total scaled to the count. So the order in which the buy and the capture are
  recorded changes nothing, and a change to such a lot re-projects from the
  buy's date.
- *One order still matters.* A disposal between the two dates that was recorded
  before the link drew on no lot and is not re-allocated by itself. Where it
  named no lots, the link is refused (422 `unallocated_disposal`); where it was
  explicitly unallocated, the link is recorded and names it
  (`unallocated_before_capture`). Reversing that disposal and recording it again
  makes the two orders agree.
- A linked buy dated on the lot's own capture day goes first in that day, after
  a split.
- *Reversing it* undoes the cash and the shares, releases the lot, and returns a
  basis the buy filled to unknown (refused while a disposal draws on the lot).

A purchase the capture lists that is recorded **unlinked** opens a second lot,
and its shares count again wherever no count absorbs them. Reversing it undoes
that.

#### Closed lots

A capture may also carry the broker's **closed** lots: the only way a sale is
recorded on a feed account (decision 328). They are planned first, oldest sale
first, and the open rows are compared with the lots as those sales left them.
Each row is stored as a disposition the capture owns; it writes no event, count
or cash.

A row is matched to a live lot that could be drawn on that day, by reference,
else by acquisition day, plan and ordinal. Then the first case that applies:

| Case | Outcome |
|---|---|
| Several lots fit | `ambiguous_identity`: give the ordinal or the reference |
| A live disposition has the same acquisition day, sale day, shares and `occurrence` | already recorded: nothing. One that a capture recorded with other proceeds, cost, term or adjustment is `closed_differs`; an event's is never compared. |
| One lot fits | draws the lot's basis pro rata. `closed_exceeds_lot` when the lot had fewer shares that day; `basis_differs` when the broker's cost is another. When the lot has no basis, the disposition takes the broker's cost and the lot stays without one. |
| No lot fits (sold before the first capture) | a closed lot of its own, with its own acquisition day and the broker's cost |

Identical rows of one capture need distinct occurrences (422). A row with no
proceeds is shares that left with no sale.

- *Where they are taken*: on a feed account only, for a sale on the feed's days
  or in a manual period whose events were all imported (a Quicken history).
  Elsewhere they are refused (422), because there a sale is a `sell` event and
  would be recorded twice.
- The broker's term, when given, is the disposition's term and decides which
  total it counts in; otherwise the term runs from the acquisition day (the
  lot's, when it draws on one).
- The broker's wash-sale adjustment is stored and shown, never applied to a gain
  Purser reports. The CSV's columns alone include it (§8.7).
- A capture of closed lots only is neither stale nor counted as a fresh lot
  list.
- Voiding a closed lot (`void_closed_lot`) makes it count for nothing and keeps
  it as history; a new capture (a new `captured_at`) of the row records it
  afresh.

#### Lot files

`POST /accounts/{id}/lot-imports` runs a broker's CSV as the capture an agent
would send, with the same plan, conflicts, hash and bounds (decision 367). Rows
with a sale date are closed lots. The text is at most 5,000,000 characters.

- *Columns* are found by generic header names, never by a broker's layout. Of
  two columns for one field the more specific name wins ("Adjusted Cost Basis"
  over "Cost Basis"). A `column_map` overrides the fields it names. Columns not
  found are a 422 `columns_not_found` that lists what was detected, so a client
  can ask for the rest. Market value and gain columns are ignored.
- *Dates* are ISO, `DD-Mon-YYYY`, or slashed in an order read from the file; a
  file that does not settle the order is a 422 `date_order_unknown`.
- A cell that cannot be read is a 422 `unreadable_file` naming row and column.
  Nothing is guessed.
- *Completeness*, when not given, is `complete` for a file with open lots and
  `partial` for closed lots only. Rows without a reference are numbered in the
  file's order.
- *Idempotent by the file.* The key is the account, the text, the mapping, the
  completeness and the basis policy; the as-of day is left out, so the same file
  on any day is a retry: it answers `retry` with the first capture and records
  nothing, also after a lot it recorded was voided. The remedy then is a new
  capture of the list (a new `captured_at`), below. A commit that skipped a symbol
  for its conflicts does not store that key, so importing the file again can apply
  it.
- The file itself is archived raw-first. The last column mapping is kept in the
  browser, never on the server.

#### Correcting lots

| To correct | Do | Refused while |
|---|---|---|
| a lot an event opened | reverse the event; the lot is voided with it, and its key is free for the corrected event | a disposal draws on it |
| an adopted lot | `void_lot`, then a new capture (a new `captured_at`: the exact request again is a no-op) | a live disposal draws on it, a vest is linked to it, or a standing buy links it (`lot_linked_to_buy`) |
| a basis | in place (`correct_lot_basis`) | a live disposition drew on the lot |
| a name | in place | the lot is voided |

Dispositions and captures are never edited, and every correction is audited.

*Names* (decision 337). A lot's plan label and an award's name are the person's
to set, at most 200 characters. A lot's label is separate from the identity a
capture matches it by, so a renamed lot still matches the broker's next list,
and no capture replaces a name a person gave. Reads say where a name came from
(`plan_source`: `capture` or `person`). A vest's lot with no label shows its
award's name. The audit records that a name was set, never its text.

#### Awards and vests

An award is a grant of units with dated vests (`scheduled`, `vested`,
`forfeited`). Units are not owned until they vest, so nothing that values
holdings, balances or net worth reads them. Reads value them at the latest close
for information only.

One calculation (`core.awards.entitlement`) serves the planner, every write and
every summary:

| Figure | Is |
|---|---|
| vested | the broker's reported vested count, which includes every vest recorded on or before its date, plus the vests recorded after it; without a report, the recorded vests |
| cancelled | the larger of the broker's cancelled count and the units marked forfeited, since both describe units that will never vest |
| remaining (unvested) | granted − cancelled − vested; unknown when there is no report and the records do not account for every unit |
| scheduled | units on dated vests to come |
| unscheduled | remaining − scheduled, never inferred from a complete schedule |

Every path that changes an award is refused when vested, scheduled and cancelled
units together would exceed the grant.

- *Award captures* follow the lot captures' preview, commit and retry rules, but
  are ordered per **account**, not per symbol: one older than the account's
  newest applied award capture is compared, never applied. One may add grants
  and vests, re-estimate a scheduled quantity, and raise the granted or
  cancelled units, never lower them (decision 199). Fewer granted or cancelled
  units, a listed vest Purser has as vested or forfeited, a schedule above the
  grant, or a scheduled future vest a complete list omits is a conflict. A
  scheduled vest on or before `as_of` that the broker no longer lists is counted
  as due and unrecorded. Units a raise adds have no date until a capture lists
  their vests, and a repeated vested count keeps its earlier date. Forfeiting is
  always explicit.
- *Recording a vest* states gross, withheld and net shares and the fair market
  value. It opens the net shares' lot, or links a lot already held of the same
  account and symbol, acquired on the vest date, holding the net shares (an
  adopted lot may hold fewer) with an agreeing basis: then no event and no
  shares are added. A lot already linked to another vest, or by a standing buy,
  is refused. On a feed account only a linked vest with net shares is
  accepted, since the feed already holds them. A vest whose every unit was
  withheld is recorded with no event and no lot.
- The units leave the unvested total exactly when the lot starts counting. The
  same vest again is a no-op; with other figures it is a 409 `vest_conflict`.
  Reversing the vest's event, or undoing a linked one, returns it to
  `scheduled`.

*Not built*: ESPP qualifying flags, corporate actions other than stock splits,
and vest events forecast ahead.

#### What is disclosed

- Lot and grant references are account identifiers: encrypted with a blind
  index, and omitted from an agent's answer unless the call includes
  `external_ids`, and from REST for non-admin tokens. They are always accepted
  as input.
- Plan labels are narrative, withheld with `description`.
- A lot's basis (per share too), proceeds and gains, an event's price and fees,
  and a vest's fair market value are single amounts, withheld with `amount`:
  each, with a share count, gives a cash figure away. Share counts are not money
  and stay. Totals by term are aggregates and stay.

### 8.6 Performance and benchmarks

For any scope and period, Purser gives your gain, your money-weighted return as
the headline, the investment's time-weighted return for the growth chart, a
breakdown from start to end, and a total-return benchmark given the same
deposits. Everything is computed on read and nothing is stored or back-cast. The
arithmetic is `purser/core/performance.py` (no I/O), the daily values and flows
`purser/investments/series.py`, and the service every surface answers from
`purser/investments/performance.py`.

#### Scopes and periods

A scope is every investment account, an account group, a tax type, one account,
a holding or a lot.

| Period | Opens on |
|---|---|
| `1m`, `3m`, `6m` | 30, 91, 182 days before the end |
| `ytd` | December 31 |
| `1y`, `3y`, `5y` | the same date that many years back |
| `all` | the scope's first value day |
| a custom start and end | the end of the day before its start |

These are not the net-worth charts' ranges. An `end` alone is "as of" that day,
and one after today is refused. An opening before the scope's first value day is
clamped to it, and `clamped_from` gives what was asked for.

#### When an account counts

An account's value on a day is its net-worth value: its postings plus the
holdings set in effect (decision 342).

| Account | Counts from |
|---|---|
| with any feed snapshot | its first holdings set: earlier holdings are unknown, and its cash alone is not its value |
| hand-tracked only | its first running balance or set, whichever is earlier |

- On the start day, cash that is money added counts as money added. The rest of
  the value is **joined**: it enters the scope's total and is no gain.
- From its close date an account is out of the scope. Its value the day before,
  less money moved out on the close date, leaves as a negative joined amount, so
  a closing adjustment is neither gain nor loss.
- On a day the holdings change source, the step between the two records, less
  what that day's share events explain, is joined: the ledger holds two counts
  and cannot say why they differ.

#### What is money added

Flows come from the ledger, by the other legs of each row on the account
(decision 343, `series.classify`). A path covers its children for `income`, its
four exceptions and `expenses.fees`.

| Other leg | Read as |
|---|---|
| any `income` category, except the four below | return (income) |
| `income.salary`, `income.employer_contributions`, `income.gifts`, `income.retirement` | money added |
| `expenses.fees` | return (fees) |
| `equity.securities`, `expenses.reconciliation_adjustments` | inside the return |
| uncategorized | inside the return, and reported as money in and money out |
| `equity.opening_balances` | joined |
| any other expense category, `equity.split_clearing` | money added (or taken out) |

- The table applies when the account is the row's only real leg or the row is
  the account's own split. Whatever the category legs leave is a transfer with
  another real account and is money added; so is the account's whole amount when
  it is one line of another account's split.
- A transfer between two accounts of one scope nets out.
- Uncategorized rows stay inside, because an unmarked purchase counted as money
  out would read as an equal gain.
- The Tax tab's dividends and interest use the same rule.

**Shares that move with no cash** are money added at that day's value:

| Movement | Valued at | Dated on |
|---|---|---|
| on an own day: a vest, a `buy` funded from `none`, a `sell` with proceeds to `none`, a `transfer_out`, a `set_quantity` a person or an agent entered (against the count the day before) | the price the projection used that day | its date |
| a Plaid transfer in or out | the set's value per share; the last set that held the symbol when it is gone | the first feed set that shows the count it leaves, else the first set after it whose count changed |
| a vest that links a lot on a feed day | its fair market value, else that set's value per share | the first feed set that shows its net shares |

- An event dated in a feed period moved no value there and is not counted.
  Shares with no price add no value and no flow. A transfer no set reflects yet
  waits.
- An imported `set_quantity` is a trade, whose cash is booked to
  `equity.securities`; shares a Quicken file says moved without cash are events
  of their own.
- A Plaid transfer in of the same symbol and shares within a week of a vest is
  the same arrival: one transfer for one vest, counted once. A price move
  between a vest and the set that shows it is gain.

#### The arithmetic

All of it is `Decimal`. A period opens on the value at the end of the day before
its start, and a flow dated a day happens before that day's value (decision
344).

- *Your gain* is the end value less the start value, money added and joined.
- *Your return* is Modified Dietz, a whole-period figure, until the end passes
  the opening's first anniversary (February 29 counts as February 28). After
  that it is the yearly rate that solves the dated flows (XIRR, days over 365),
  searched between −99% and +1,000% a year. A yearly rate for a few weeks
  misleads, so none is given.
- *The investment return* chains each day's value less its flow over the value
  the day before, on the days with something invested the day before, with its
  yearly rate beside it on the same anniversary rule.
- *The breakdown* (start, joined when not zero, money added, market, income,
  fees, end) rounds every step to the cent and leaves market as the remainder,
  so the steps always sum.
- *A benchmark* takes the opening value and every dated flow into its
  total-return index. A day it needs with no level gives `no_total_return`,
  never a price-only stand-in: a gap must not read as a flat market.

Money and rates round half to even. A figure that cannot be worked out is null
with a reason:

| Reason | When |
|---|---|
| `nothing_invested` | no money was invested over the period to measure against |
| `no_rate` | no rate in the range solves the flows |
| `value_wiped_out` | a chain broke, with the day it did |
| `no_value`, `no_basis` | a value, or a lot's basis, is unknown |
| `no_total_return` | total-return data is missing for a day the figure needs |
| `no_provider`, `pending`, `no_closes` | a benchmark: no provider set, no close stored yet, or none that covers the opening |
| `no_target`, `no_class_benchmark`, `scope_only` | the target mix: no target for the scope, a weighted class with no ETF, or asked for a holding or a lot |

A read takes at most two benchmarks. Naming none uses the first of
`price_benchmarks`; over REST, `none` or an empty value asks for no comparison.

#### The days each figure covers

- *Own span.* A row, a scope's own read and a portfolio line are figured over
  the days they existed: from the later of the period's opening and their first
  value day to the earlier of the period's end and the day before they closed.
  Whether a rate is whole-period or yearly follows that span.
- *A holding's rate and comparison* run from the first day it is held, opening
  on what that day put in, to the day it was sold out. Its dollar figures stay
  the period's. A holding the scope never held in the period is a 422
  `not_held`.
- *A chart's points* are sampled only after every figure is computed on the full
  daily series.
- *"You added"* on a portfolio line is, for an account, money added less
  withdrawals over its span, and for a holding what was put into it less what
  was taken out. Joining is left out.

#### Holdings

A holding's value is its row in each account's set in effect, so a table by
holding plus "Cash and other" adds up to the accounts.

- *Its gain and return* count what its shares paid out to cash, also given as
  `paid_out`. With no total-return data `paid_out` is null, the gain is the
  price's alone, and there is no comparison.
- *Flows.* Every event that moves shares is money into or out of the holding. A
  hand-tracked trade with the account's own cash at a recorded price counts what
  was paid or received, fees included, so a purchase below the close is the
  holding's gain. Every other movement counts at the close.
- *A feed holding's count change.* The shares that arrived or left count at that
  day's price per share, so a bank whose figures stood still while the market
  moved puts no market move into money added; the rest of that day's residual is
  paid out, as on other days.
- *A split on a feed* is read from the bank's own figures, which arrive with the
  count, while a provider's split-day close comes that evening and a plan fund
  has none. It is a split, and no flow, when the count moved by **over a tenth**
  while the holding's value moved as the security did: within **2%** of its
  total return that day, or within **5%** of flat when that is unknown.
- The holding's read also gives the days its count changed, with what went in or
  out, and the security's own total return against the benchmark's.

#### Lots

A lot's total return is its cost per share grown at the security's total return
from the purchase to the end of the read, or to its last live sale; voided
closed lots are left out. The purchase day's close is divided by any split since
that the lot's shares already reflect, so a lot captured after a split is not
read at twice its price. A lot is figured on today's remaining shares, and its
benchmark covers the lot's own days.

#### Breakdowns

A scope of accounts breaks down by account, by holding, by tax type or by asset
class; a breakdown of a holding or a lot is refused. Rows add up to the scope's
figures. A row by account or holding reports `joined` apart from `money_added`.

By asset class, each line of a holding is split by its mix (§8.8): values,
added, joined and paid out in parts that sum exactly, dated flows by weight. The
class's return is money-weighted on its summed flows over its own span, so a
class holding one fund has that fund's return. A class with nothing is left out,
and Unclassified is last. The scope's residual (account cash, income, fees,
true-ups) joins the Cash row, which has no return. When a line's paid out is
unknown the row's is null with `no_total_return` and its gain counts the known
lines. Rows end where the scope's figures do, so a closed account's holdings
never leave into the residual. Today's mixes apply to the whole period.

### 8.7 Gains, the tax view and the sell estimate

Purser reports gains and terms. It estimates no tax owed, detects no wash sale
(a broker's reported adjustment is shown, never applied), and leaves the
broker's 1099-B as the filing record (decision 329).

**Unrealized gain** is a line's value less its cash in transit less its cost
(§8.5 "Cost basis"). A split by term values each open lot at the line's close:
it is null on both terms when shares sit outside every lot or the lots exceed
the count, and null on a term with a lot of unknown gain. A line with no open
lots has no split. Never a partial sum.

**Realized gains** for an account and year (`realized_gains`) sum, by term, the
dispositions with both a basis and proceeds, and count the rest. The Tax tab's
totals equal them for each account.

#### What the tax view covers

`purser/investments/tax.py` serves the Tax tab, its CSV and MCP `tax_summary`.

- The scope is all investment accounts, a group or one account, split by
  **today's** tax type for every year. Taxable accounts are covered; the open
  accounts in scope that are not taxable are named as left out.
- Sales and income count closed accounts. Open lots are those of open accounts.
- The years on offer are this one, the last, and every year with a sale or a
  dividend or interest row. A later year than this is a 422.
- Each tile is its table's total, one figure (short plus long; sales of unknown
  term stay apart), so a tile and its table never differ.

#### Sold in a year

A sale is dated by its trade date and is one of:

| Sale | Cost | `cost_source` |
|---|---|---|
| a live disposition of an effective `sell`, one row per lot drawn, or its shares outside every lot | the lot's basis; unknown for shares in no lot | `lot` |
| a live closed lot with proceeds | the basis of the Purser lot it drew on, else the broker's own figure | `lot`, `broker` |
| an effective `sell` with no disposition | the running average cost, with no acquisition day and no term | `average` |

- A `transfer_out`, and a closed lot with no proceeds, is no sale.
- Totals run by term (`short`, `long`, `unknown`). Rows and shares count every
  sale; proceeds, cost and gain sum only the sales with both figures, the rest
  counted in `without_gain`, never valued as 0.
- Each covered feed account that is open is listed with the as-of day of its
  latest lot capture, or none: its sales exist only as the broker's closed lots.

**The CSV** has the columns of Form 8949 in order, then the part and the
account. Rows run short-term, long-term, unknown, each by sale date.

- Proceeds, cost and adjustment are rounded half up to cents, and the gain is
  worked out from those cells, as the form defines it. The adjustment columns
  are filled only from a broker's adjustment above 0.
- An unknown figure is an **empty cell**, never a guess. That includes cost and
  gain at the running average cost, a valid basis only under an election Purser
  does not know. The screen shows that figure, labelled.
- A cell a spreadsheet would read as a formula is escaped.

#### Not sold yet, turning long-term, income

- *Open lots* are valued at the close the Holdings tab uses and count per lot,
  not per holding. A holding's lots count though some of its shares are in no
  lot. A holding whose lots exceed the account's count is left out everywhere,
  because which lots were sold is not known. A lot with no basis or no price has
  no gain and is counted. The read names everything its totals leave out.
- *Views*: by holding (by value), every lot (the largest loss first), and losses
  only. A holding with no lots is a row with its value and no terms.
- *Turning long-term*: lots long from after today and within **90 days**. A lot
  turns long the day after its anniversary.
- *Income* is the year's `income.dividends` and `income.interest`, children
  included, by §8.6's leg rule, over the whole year. Other income is not in it;
  uncategorized money in is counted, never added. A reinvested dividend is a
  dividend and a buy paid from the account's cash.

Rows are paged, at most 200, and totals cover every page. Single amounts are
withheld with `amount`; totals and tiles are aggregates and stay. The CSV is
made of single amounts, so `withhold=amount` refuses it (422).

#### What if I sell

`tax.sell_estimate` estimates a sale the person describes, today, at the latest
close with no fees. It records nothing, works out no tax and suggests nothing
(decision 371).

- *What it draws on*: lots by a method, by default the account's `lot_method`;
  or named pieces, including shares in no lot, that add up to the quantity. It
  uses the functions that record a sale, so basis, proceeds, gain and term are
  what a recorded sale would carry.
- *A method draws on lots only.* The answer says when the holding has shares in
  no lot, and covers fewer shares than asked when the lots hold fewer. Named
  shares in no lot carry proceeds and no basis, gain or term, and may not exceed
  what is not in a lot. Lots captured today can be drawn on from tomorrow, and
  the answer counts them apart.
- *No close*: proceeds, gains and terms are null, never 0 (`no_price`), with the
  pieces and their basis still listed. Lots with no basis are counted apart.
- *On a feed account* the broker's own method decides the real sale, and the
  answer says the holdings come from the feed.
- *Refused* (422 with a code): `no_lots`, `over_count`, `more_than_held`,
  `quantity`, and the codes recording a sale has (§8.5, plus `allocation`,
  `method` and `hifo_unknown_basis`).

### 8.8 Asset mix and target

#### Where a mix comes from

A security's mix is its share of eight classes in percent: US stocks,
international stocks, bonds, cash, real estate, commodities, crypto and other,
at most four places and adding up to exactly 100 (`security_mixes`). For every
read, the first that applies:

1. the mix the person or their agent stored, with `origin` saying who;
2. a symbol typed crypto (§8.3): all crypto;
3. account cash, and cash in transit: all cash;
4. otherwise **Unclassified**.

Purser infers nothing else: a ticker does not say it is one company's stock or
where the company is, and no provider is asked. One mix per security applies to
every date, so a past day and a whole period use **today's** mixes, and every
surface says so.

The key is a rule of its own (`allocation.mix_key`), with one form in Python and
one in SQL that must agree: ASCII whitespace stripped, then upper-cased when it
reads as a ticker, else the text as sent, so a plan fund with no ticker can have
a mix.

#### The mix on a day

`allocation.mix` answers a scope: all accounts, a group, a tax type or one
account. Its accounts, values and total are the Holdings tab's for the same
scope and day.

- Each line is split into four-place parts that add up to it exactly (largest
  remainder). Account cash and cash in transit are cash parts, so a line holding
  only cash in transit is all cash. A line with no value adds only that cash.
- `share` is a class's percent of the total, null when the total is not
  positive. `bar_share` is its percent of the positive classes, so negative
  account cash is a table row and never a bar length.
- The location grid gives each class by tax type and by account group.
- Classes add up to the total, a class's cells to its value, and a column to its
  accounts, also when the answer is rounded to cents.
- Nothing is withheld: classes and holding values are aggregates. One currency
  is assumed.

#### The mix over time

`allocation.history` uses §8.6's accounts, period and days: each account counts
from its start day to the day before it closed. A day's classes add up to the
Performance chart's value that day. Because this read rounds a day where the day
read rounds each line, one class may differ between them by up to a cent while
the totals agree. The series resource serves at most ten years.

#### The target

A person may set a target mix for all investment accounts, one group or one
investment account, one per scope and never inherited (decision 373). It follows
a mix's rules: a class left out is 0, the shares add up to exactly 100, and an
empty mix clears it. Writes to one scope are serialized, so the audit's before
and after always chain. A closed account's target is kept and read, not written.
A tax type has no target.

**Drift** is on the mix read, for exactly the target's scope:

| Figure | Is |
|---|---|
| `target_share` | the target at the one place shares show |
| `drift_points` | the shown share less the shown target |
| `drift_value` | the class's value less its part of the total, the parts adding up to the total |

- Every class the target names is listed, also one that holds nothing.
  Unclassified has neither target nor drift, so the drifts in dollars plus the
  unclassified value are exactly 0 and the unknown part is never spread.
- Purser keeps no target history. A past day carries no target and no drift, and
  a total that is not positive has no drift.
- Drift is a fact, never advice: no gain or loss colour, no tolerance band, no
  rebalancing figure, and the words are only "Target" and "Drift".

### 8.9 The Investments, account and holding pages

These pages only draw: a client never adds up, scales or rounds money.

#### Investments and an investment account

The Investments page shows Holdings, Performance, Allocation and Tax over a
scope: all accounts, or one of the groups the open accounts use. An investment
account's page shows the same tabs for itself, then Register, and has Tax only
when the account is taxable. It opens on Holdings, or on Register when the link
names a transaction, a view or dates. Its summary, balance chart and forecast
stay above the tabs, except that the chart steps aside on Performance, which
draws its own. A hand-tracked account's positions are edited from Holdings.

| Tab | Lets a person |
|---|---|
| Holdings | group by account, holding, tax type or asset class; open a holding to its lots; find by symbol or name; choose columns; value everything as of a past day |
| Performance | pick a period or dates, compare with up to two benchmarks, see where the change came from and break it down |
| Allocation | see the mix, the grid by tax type or group (not on an account page) and the mix over time; classify a security; set, change or clear a target |
| Tax | see a year's sales, gains and income, what turns long-term soon and what is not sold yet; export the CSV; import lots; estimate a sale |

- The value chart carries a dashed "Starting value plus money added" line, so
  the gap is the gain (decision 325).
- View choices (grouping, columns, folded groups) are kept in the browser. The
  "as of" day is shared by Holdings, Performance and Allocation.
- Any figure a row does not have is a dash. No sentence is generated under a
  table.
- A target is offered only where one can be set: not on a tax type, a past day
  or a closed account. Whether a mix adds up to 100 is the server's decision.
- Picking a figure for Ask your agent is §10's ("Kinds and prompts").

#### What the Holdings read answers

`GET /holdings/portfolio` gives the lines, grouped into sections.

- A past day lists the accounts that were open and had started by that day.
- A summed holding adds shares, value, and the basis and gain of the lines whose
  gain is known. Its split by term needs one on every line. A total is null when
  its accounts mix currencies.
- On a feed account, the rows of one ticker that has a position are one line,
  with that position's lots; `GET /holdings` keeps the feed's rows as sent. A
  line names its connection's provider, or none.
- *By asset class*, each account line is scaled to its part: shares, value,
  basis, short-term gain, money added and paid out split so that the parts add
  up to the line; cash in transit goes whole to Cash and the mix splits the
  rest. Gains are derived after rounding. Price, return and comparison are not
  scaled. Cash also carries the accounts' cash, so each section equals the
  Allocation tab's class and the sections add up to the scope's total.
- Opened to its lots, a holding ends with "Not in a lot": shares and value,
  never a gain.

*Column sets.* Simple, Performance and Tax are built in. A person may save up to
12 of their own: a name of at most 40 characters and two to eight columns, Value
always among them, from one catalog of fields the read already returns (decision
372). They live in the browser: no table, setting or API, and a native client
keeps its own. A stored set the dialog could not have saved is ignored.

#### The holding page

It opens for a holding on either count source and shows its shares, value, cost
and gain; its performance as price, total return or value, against benchmarks,
with a mark on each day its count changed; its lots with their gain and total
return, or an offer to import them; its awards; and the other open accounts that
hold the security. An award or a lot is renamed there, beside where its name
came from, a lot file is imported and a closed lot is voided. Lots and awards
are not otherwise edited from it (§13).

### 8.10 Property

A `property` account (a house, a car, land; the interface says "Asset") is
valued by its postings, like a checking account (decision 113).

#### Changes in value

A change in value is a posted two-leg transaction between the asset and a system
account (§3.2), written by `assets.record_value_change`.

| Kind | Against | For |
|---|---|---|
| `revaluation` (default) | `equity.revaluation` | a gain or loss in value |
| `capital` | `equity.capital` | money put in that no tracked account paid: a purchase before the history, an improvement paid in cash. It never reads as a gain. |

- Money a tracked account paid is a transfer to the asset, not a value change.
- It takes a signed nonzero amount and a date of today or earlier. It is refused
  on a type other than property or loan, and on a closed account. A `reference`
  already used on the account posts nothing and answers with the first change,
  so a retry never posts twice.
- "Worth X on D" is reconciliation (§3.7), which posts the difference the same
  way: a calculator over the same entries, not a second model.
- These rows are neither spending nor income, stay out of matching, transfers,
  rules and detection, need no review, and cannot be edited. A wrong one is
  undone by its own reversal, one a reconcile posted included (decision 215).
- *With a feed*, a reported balance that differs from the asset's register on
  the fetch's ledger day becomes a value change for the difference, by the rule
  §8.11 gives for loans. The drift check leaves both types out.

#### Details, equity and stale values

- `asset_details` holds a `kind` (house, land, car, boat, rv, jewelry, art,
  equipment, other: a label and an icon, never behaviour), an acquisition date
  and an encrypted description.
- A loan's `secured_by_id` names the property that secures it. The asset then
  reports `equity`: its balance plus the balances of its open linked loans, in
  ledger sign.
- An asset reports `gain`, the sum of its entries against `equity.revaluation`,
  and `money_put_in`, its value less that. Both are ledger sums.
- *Stale values.* With `revalue_after_days` set (1 to 3650; none means never),
  an open asset is stale when its value was last stated longer ago than that, or
  never. Stating the value is a live value entry or a reconcile, one that posted
  nothing included. The job at 07:20 UTC emits `asset.stale` once per stated
  value, so a value refreshed and stale again alerts again; `whats_new` reads
  the stale set live, at most 10.

#### Sale or disposal

The sale's money is recorded first, as transfers out of the asset. Disposing
then closes the account as of the sale date, which may not be in the future or
before its latest entry. Closing an asset, this way or the ordinary way, posts
what is left against `equity.revaluation`: a gain or loss at sale, or the whole
value for a write-off (decision 116). So it leaves net worth on that date and
nothing reads as spending.

#### Equity build

A property's page splits its value into owed and equity, from purchase to
projected payoff (decision 294).

- The headline uses the live register and the open linked loans.
- It names four parts: equity at the end of the first day that has both a
  recorded property value and a linked loan balance; the reduction in combined
  debt since; revaluations; and the rest of the asset's dated changes
  (improvements).
- The year's line shows a positive net reduction in owed, from December 31 or
  that first day when later, through today's dated balance.
- A closed linked loan counts in the history before its closing day. Accounts of
  mixed currencies have no combined amount.
- *Ahead*, the property holds its last recorded value, with changes already
  booked on their dates: Purser does not forecast prices. Owed follows each
  loan's Your schedule (§8.11), or stays at today's balance for a loan with no
  terms. A schedule whose payments have ended carries its remaining principal.

### 8.11 Loans

#### The loan ledger

A loan's balance is its register on every surface, net worth included (decision
190). It takes property's three writes: a signed change (`capital` is refused,
since it is an asset's), a reconcile to the lender's statement figure, and the
reversal of either. Closing a loan posts its leftover against
`equity.revaluation`, never to a category. An asset's kind, equity, stale
alerts, gain and disposal do not apply.

**With a feed, the balance is the lender's figure after every sync.** When the
reported balance differs from the register on the fetch's ledger day, Purser
posts the difference as one row, after the import's own passes have run.

- Entries a person or a schedule makes are kept, and that row covers whatever
  the lender's figure does not agree with, at every sync. An entry dated after
  the fetch's ledger day counts until the first sync on or after its date.
- The comparison reads the register itself, so a split line or transfer leg
  still waiting for the lender's row counts like any entry (decision 390). Only
  an open manual transaction or due bill on the account stays out (§3.5), since
  the matcher settles it after the sync. A lender's row that comes after its
  figure causes two adjustments that cancel. Holding a waiting entry back for
  some days was rejected: a feed that reports only a balance would stay off by
  every entry until the release.
- Nothing on the loan waits for the lender's row (decision 406): a transfer into
  it is the paying account's bank row alone, and a `[Loan]` line is never listed
  as waiting. A lender's row of exactly that amount still joins it.
- A feed row that pays the loan down is born in Balance adjustments when no rule
  or payee memory names its category (decision 403): it repeats a payment the
  paying side books. A charge (interest, a fee, a draw) adds to the debt and
  still asks. Only the sign tells them apart, so a refund posted to the loan
  also lands there and is recategorized by hand. A default for every row would
  hide fees.
- A loan with no feed counts every entry. The drift check and the starting
  balance leave loans out; the first lender's row is the opening.

#### Terms

A loan may carry **terms**, what the lender's note says. The terms predict and
the register decides (decision 290): no projection writes an entry.

| Term | Rule |
|---|---|
| kind | mortgage, HELOC, home equity, auto, student, personal, other: a label and defaults, never behaviour |
| original amount, start, first payment, term in months | the first payment defaults to one period after the start |
| payment frequency | monthly, twice a month, every two weeks, weekly |
| required principal-and-interest payment | worked out from the terms when not given |
| `interest_method` | `monthly` (the default): the yearly rate over the payments in a year, on the balance. `daily_simple` (the default for auto, student and personal): rate ÷ 365 per day since the last payment. `semiannual_compound`: the Canadian rule. |
| rate periods | a date, a rate and optionally the lender's new payment; without one, the balance that day is amortized again over the months left. Future ones apply on their dates. |
| adjustable-rate settings | index name, margin, first change, period, first, each and lifetime caps, floor |
| interest only until, balloon due | dates |
| interest category | an expense category in the loan's currency, not a system one. Use a dedicated one for each loan, since interest paid is everything booked to it; Purser does not enforce that. |

Escrow and mortgage insurance are not terms: they are payment-schedule lines and
never part of the loan's arithmetic (decision 296). Every period rounds to the
cent.

#### Payoff

Projections start from the register balance **dated today**, not the headline's
live balance (§3.5). Principal already booked for a later day takes effect on
that day, and a known paid installment fills its slot. All curves come from one
engine (`purser/core/loans.py`):

| Curve | Pays |
|---|---|
| Required payments | the required payment on each due date, at today's rate and later rate periods |
| Your schedule | what the person's schedules pay the loan: the whole amount of a transfer schedule, or a split schedule's `[Loan]` line plus its interest line. Anything above the required payment is extra principal. With no such schedule it equals Required payments. |
| What-if | Your schedule plus an extra each payment, a one-time payment, a recast after it, or a rate from the next change of an adjustable loan. It is never saved: extra payments really planned belong in a schedule (decision 291). |
| Original schedule | the terms from the loan's start and original amount |

- Your schedule reads captured amounts for entered occurrences and the template
  for planned ones. Lines marked to follow the terms divide their amount by the
  loan's dated balance and terms when entered (§6 "Schedule lines from loan
  terms").
- An adjustable loan also reports the payoff if its rate rises to its caps.
- A payment that does not cover the interest grows the balance, and the read
  says so.

**Interest paid** is read from the ledger, not worked out: the live pending and
posted entries of the loan's interest category, dated through today (decision
298). The original schedule fills in only what came before the ledger:

| First entry in the category | Estimated installments |
|---|---|
| dated on or after the first due, in the past or the future | those before the last contractual due on or before that entry, and before today: the entry replaces its own installment's estimate |
| dated before the first due | none |
| no entry | those due before today |

The calendar-year figure uses entries only, never an estimate.

**What the loan page answers**: the rate, the scheduled payment and the next due
date, with the amount due only when it differs; interest paid to date and this
year; interest still to pay on Your schedule; the projected and the original
payoff; and a what-if. *Interest saved over the life of the loan* is the
original schedule's interest less the interest paid and still to pay, so early
payments already made count. It is rounded to $1,000 (to $100 under $10,000) and
hidden under $100 or when the loan is not ahead.

**The payoff chart** draws balance and cumulative interest by date on one money
axis (decision 305).

- Recorded interest reaches the page's interest paid on Today. Your schedule,
  Required payments and What-if start from that figure and end with all interest
  still to pay, later interest already booked included.
- The original schedule's interest rises from 0 at the loan's start.
- A finished scenario keeps its closing values in the day's card. While a
  what-if is ready, the page's figures and its comparison come from that one
  answer.

### 8.12 Net worth and account balances

#### Net worth

Net worth on a day is the sum of postings up to it on real accounts, plus
`equity.split_clearing` (§3.2), plus each brokerage account's holdings set in
effect that day.

- A **closed** account contributes nothing from its close date on, holdings
  included, while every day before stays as it was (§3.4).
- `net_worth_daily` materializes it. Every write that affects a balance or a
  holding lowers `networth_dirty_from`, and a consumer materializes from there
  to today, after such writes and nightly at 07:30 UTC (§3.5). A stored row at
  or after the cursor is never served; readers compute it live. So a backdated
  import heals its whole range with no manual step.
- A range is computed set-based (`networth.net_worth_on`), never with a query
  per account per day.

#### Reported balances

Every surface reports an **open** brokerage account as its postings plus the
market value of its set in effect (`balance_method` `postings+holdings`, with
the set's date and the postings apart), and every other account as its postings
(decision 50). One rule serves them all (`networth._apply_overlays`). It is for
presentation only: `ledger.account_balances`, the running-balance store and the
register's Balance column stay sums of postings.

Two postings bases exist and differ on purpose:

| | Live basis | Dated basis |
|---|---|---|
| Function | `networth.reported_balances` | `networth.account_balance_at` |
| Postings | every pending and posted row, whatever its date | the stored running balance on a date (§3.5) |
| Serves | account listings, the register headline, the forecast's opening balance | `/accounts/{id}/balance`, MCP `account_balance` |
| Cash in transit | left out of the holdings addend, because the posting is already in the basis | counted in the addend |

The forecast keeps the live basis because a future-dated **pending** row is not
an expected one: leaving it out of the opening balance would drop it from the
forecast altogether. The Holdings tab's cash line today is the live postings
less the lines' cash in transit, so that cash counts once, inside its line.

## 9. Security model

This section covers who can call Purser and what each caller may do, how people and
devices sign in, what an agent is shown, where Purser is reached from and what it
calls, what is recorded, and what is encrypted. The central rules:

- **Every request acts as a credential**, whose scopes are checked before the work
  starts. The routes that need none are a short, closed list (9.2).
- **Some acts need a person.** An API token, whatever its scopes, cannot do what 9.1
  reserves for a signed-in person.
- **An `admin` API token is trusted with the whole instance.** Give one only to
  something trusted that far. An agent needs `read` and `write`.
- **The words are encrypted at rest; the numbers are not** (9.10). The promise
  covers the database and its backups, not the running process, which holds the key.
- **An agent's answer is recorded before it is released** (9.9).
- **Whoever controls the host controls the installation**: its commands, its log and
  the key.

| Term | Meaning |
|---|---|
| **Session token** | The credential of a signed-in person: the browser's cookie, or a native device's access token. Only a sign-in creates one. |
| **API token** | A credential made for an agent or a script, sent as a bearer token. An *agent's token* is an API token. |
| **Token kind** | `session` or `api`, set by the server. Attribution (a person or an agent) follows the kind, never the token's name. |
| **Grant** | One signed-in device, browser or native. Every session belongs to one. |
| **Role access** | Whether a session may use its person's role in full: always in a browser; on a native device only when the person approved it at sign-in (9.4). |
| **Client address** | The peer address of the connection, rewritten from `X-Forwarded-For` only for a trusted proxy (9.7). |

### 9.1 Principals, roles and scopes

There are two roles, member and administrator, and three scopes, `read`, `write` and
`admin`. No other scope exists, and minting a token with any other is refused.

- `read` allows every read that is not reserved for `admin` or a person.
- `write` allows every write to the ledger that is not reserved in the same way. It
  does not include `read`, so an agent is given both; a new token has both unless
  asked otherwise.
- `admin` includes `read` and `write` and adds administration.

A member's session carries `read` and `write`. An administrator's carries all three.
The scope check runs before a route's or tool's body, and an MCP tool that does not
declare its scope does not register, so none can be open by omission.

#### What each principal can do

| | Member, in a browser | Administrator, in a browser | Native device, not approved | Native device, approved | API token, `read` / `write` | API token, `admin` |
|---|---|---|---|---|---|---|
| Read the ledger | yes | yes | yes | yes | with `read` | yes |
| Change the ledger; map or ignore the bank accounts a connection delivers | yes | yes | yes | yes | with `write` | yes |
| Administer (list below) | no | yes | no | as the person's role | no | yes, except what needs a person |
| Make an administrator, issue a reset code, link, repair or remove a bank through Plaid | no | yes | no | as the person's role | no | no |
| Change its own person's password | yes | yes | no | yes | no | no |
| Tokens it sees | its person's | its person's | its person's | its person's | itself | its person's |
| Tokens it revokes | its person's | any | its person's | as the person's role | itself | any |
| Devices it sees, renames and signs out | its person's | everyone's | its person's | as the person's role | none | everyone's |
| External account identifiers | yes | yes | yes | yes | left out; MCP `include` returns them (9.6) | on REST; over MCP with `include` |

A native device that is not approved is refused administration with the code
`browser_sign_in_required`. An unknown client or token kind has no role access.

**Administration** covers settings, the AI provider's test and model list, and how
Purser is reached; users (list, add, unlink an SSO identity); minting API tokens;
bank connections (add, remove, and the routes that discover, map or ignore one
account) and the Plaid keys; replacing the feed an account already has; changing the
feed settings of an account (start, sign, drift basis, holdings source, and whether
the bank's figures are cash or cost); fetching and testing prices; admin webhooks,
every token's event subscriptions and callback origins; the audit log; and the
encryption key until its recording is acknowledged (9.10). The routes themselves are
those that depend on `AdminToken` or `AdminSessionToken` (`purser/admin/auth.py`),
plus the write routes that ask for the same when a request replaces a feed or
changes a feed setting.

**Mapping delivered accounts in a batch is a ledger write.**
`POST /connections/map-accounts` and MCP `map_feed_accounts` take `write`: they map
or ignore accounts and may set the feed start of one they map. A line that would
replace a feed is refused without administration (§7.1).

#### Rules about tokens

- **Minting needs `admin`**, so a `read` or `write` token can never copy itself or
  widen its access. An `admin` API token can mint tokens for its own user, with any
  scopes and no expiry. (decision 52)
- **Seeing and revoking.** A token sees and can revoke itself. A person's session
  does so for every token of that person; an `admin` token lists its own user's and
  revokes anyone's. Any other id answers the same `404` as an unknown one. An
  agent's token sees only itself because agents' tokens belong to the administrator
  who made them: one leaked `read` token could otherwise sign the administrator out.
  (decision 75)
- **A token is shown once**, when it is minted. The person may carry it to the
  client or paste it to the agent; Purser says what each means and steers to
  neither. (decision 122)
- **Replacing a token** can keep its integration identity: `replaces_token_id` names
  an API token of the same user. The old token keeps working until it is revoked.
- **Proposing is not a scope.** The agent chooses it call by call: an inactive rule,
  a proposed schedule, a suggestion. Ask-before is the person's setting (9.6) and
  never a limit on a token. No approval gate stands in front of an agent's request.
  What protects the ledger from a direct write is reversal (§4.4) and attribution
  (9.9). (decision 90)

#### What an `admin` API token can do

This is the full measure of the trust it carries. Beyond every ledger read and write
and all the administration above, it can:

- **add people**, as members only. It receives each new member's first code (9.3);
- **mint** further tokens for its own user, **revoke** any token, and **sign out or
  rename** any device;
- **change the SSO settings.** Pointed at an identity provider the holder controls,
  Purser would sign it in as an existing account whose email that provider asserts
  as verified (9.5);
- **choose where Purser sends data and what it calls**: an admin webhook to any
  `http` or `https` URL, whose body carries payees and descriptions; the AI
  provider's address, which receives payees, descriptions, amounts, the categories
  and the stored AI key; a callback origin for MCP event webhooks, by approving a
  request (its own included) or setting the list; the OIDC issuer, which Purser
  fetches discovery from; and a SimpleFIN connection, whose setup token names the
  `https` address Purser claims it at.

It cannot:

- make an administrator, issue or read a reset code for an existing account, or
  change a password;
- read the encryption key once its recording is acknowledged;
- start a Plaid link or a repair, remove a Plaid link, or receive Plaid's account
  mask. It may read Plaid's state, which holds no secret, manage the keys and start
  a sync (§7.7);
- use the routes made for a person: the device connection link (9.7), the consent
  page (9.4), the page behind `present` (9.6), and Ask your agent's own sending,
  replying, resending, clearing and marking seen (§10.8). Only an API token may
  claim or answer a request there.

#### Making someone an administrator

Only an administrator's own sign-in with role access can create a user with the role
`admin`; every API token gets `403`. That is the only place a role is set: setup
makes the first administrator, SSO makes members only, and no route changes a role.
Otherwise an `admin` token could create an administrator, redeem that account's
code, sign in as that person and issue itself a reset code for any account.
(decision 420)

### 9.2 Setup and the first administrator

Whoever completes setup becomes the administrator and is shown the encryption key.
Another device on the home network can reach a fresh instance first, and so can a
page in the owner's own browser through DNS rebinding, even when Purser is bound to
`127.0.0.1`. Neither can read Purser's log, so setup needs a **one-time setup code
printed only there**. (decision 157)

- 16 random symbols from Crockford's base32 alphabet (80 bits), in four groups of
  four. Case, spaces, hyphens and look-alike letters do not matter when it is typed.
- It exists only while there is no user. The first `purser serve` creates it, and
  **every start and every replica prints the same one**, so it is stored encrypted
  and not hashed. The worker and `purser migrate` never print it.
- It is one JSON line on standard output with a `setup_code` key, written past the
  logger so that `PURSER_LOG_LEVEL` cannot hide it. No API response, audit row or
  other log line carries it, and a code someone tried is never stored.

**The route.** `POST /auth/setup` answers, in this order:

| Case | Answer | Audit |
|---|---|---|
| no `setup_code` in the body | `422` | none |
| a user exists, whatever code was sent | `409`, not counted | none |
| the address is locked out (9.3) | `429` with `Retry-After`; the code is not compared | `auth.setup_throttled`, the first refusal of each lockout only |
| no code was issued | `403`, saying to restart Purser | `auth.setup_failed` |
| a wrong code | `403`, saying where the code is | `auth.setup_failed` |
| the right code | the administrator is created and signed in and the code deleted, in one transaction | `auth.setup` |

- Setup requests are handled one at a time, so two of them cannot create two
  administrators.
- The audit rows carry the address and a reason, never a code.
- A spent code cannot reopen setup, even if someone removes every user by hand: no
  code exists until the next start issues a new one.
- **There is no other way to a first administrator.** No command, variable, Helm job
  or seed creates a user, and nobody can choose the code.
- Where every client arrives from one address (Docker Desktop, an untrusted proxy, a
  page in the owner's own browser), a guesser cannot complete setup but **can keep
  it locked** while it keeps guessing. The remedy is to close that page, or bind to
  `127.0.0.1` again, and restart, which clears the count.

**What needs no credential**, before setup and after it. The list is complete, and
`tests/test_setup_code.py` pins the application's own routes in it:

| Route | What it gives |
|---|---|
| `GET /auth/setup/status`, `GET /auth/methods` | whether setup is done, which sign-in methods are on, and the link to the documentation on a forgotten password. The status never reflects a guess. |
| `POST /auth/setup` | needs the setup code |
| `POST /auth/login`, `POST /auth/password/reset` | need a password or a reset code (9.3) |
| `GET /auth/oidc/login`, `GET /auth/oidc/callback` | the SSO exchange (9.5) |
| `GET /.well-known/oauth-authorization-server`, `GET /oauth/authorize`, `POST /oauth/token`, `POST /oauth/revoke` | sign-in of a native device (9.4) |
| `GET /healthz` | names the build: version, commit, build time and schema revision |
| `GET /llms.txt`, `GET /source`, `/openapi.json`, `/docs`, `/redoc`, and the web app's own files | the same for every caller |

`/mcp` and the live sockets are reachable but check a credential themselves.

**SSO before setup.** With OIDC configured and automatic provisioning on, a person
the provider vouches for may arrive first. They become a **member**, the setup code
is deleted, and setup then answers `409`, so the installation has no administrator.

**Recovery.** An owner who meets a sign-in form without having created an
administrator may have lost the instance to someone who read the code, or may have
forgotten an account. The documented path discards an installation only after a
read-only check finds no real account, no transaction, no bank connection and an
administrator created within the hour, and saves the database and `.env` first. A
forgotten password goes to `purser reset-password` instead (9.3).

### 9.3 Passwords, sign-in throttling and password reset

#### Throttling

Failed attempts are counted in memory, one count per process. A lockout refuses the
next attempt with `429` and `Retry-After`, **without checking the password or
code**. (decision 59)

| Setting | Default | What it bounds |
|---|---|---|
| `PURSER_LOGIN_MAX_FAILURES` | 5 | failures per email, any case |
| `PURSER_LOGIN_IP_MAX_FAILURES` | 20 | failures per client address; an IPv6 /64 is one address |
| `PURSER_LOGIN_BACKOFF_SECONDS` | 30 | the first lockout; it doubles with each further failure |
| `PURSER_LOGIN_BACKOFF_MAX_SECONDS` | 900 | the longest lockout |
| `PURSER_LOGIN_FAILURE_RESET_SECONDS` | 3600 | a count is forgotten after this long with no failure and no lockout |
| setup, fixed | 5 | wrong setup codes per address |
| password reset, fixed | 20 | wrong reset codes per address |

- The five settings are read from the environment only. `0` turns a sign-in limit
  off. Setup and reset use the same backoff, and nothing turns their limits off.
- An attempt is charged when it is admitted and refunded when it succeeds, so
  requests sent together cannot pass a limit. A refused attempt neither counts nor
  extends the lockout. A success clears the email's count, never the address's.
- Setup and reset have counts of their own, so failed codes never lock sign-in and a
  person locked out of sign-in can still redeem a code. Neither counts per email:
  that adds nothing against an 80-bit code and would let anyone who knows an email
  block that person's recovery.
- Behind an untrusted proxy every client shares one address, and the per-address
  limits act on all of them (9.7).
- A restart clears the counts, and several processes allow as many times the
  guesses.
- OIDC sign-in and bearer tokens do not pass through the throttle.
- Failed and throttled attempts on these open routes are audited without an actor,
  with the address: sign-in and reset add the email as typed, setup a reason. None
  holds a password or code. Every throttled sign-in is audited; for setup and reset
  only the first refusal of a lockout is, which bounds the rows a stranger can
  write.

**Sign-in does not reveal whether an account exists.** An unknown email, an account
without a password and a wrong password all cost one argon2 verification (against a
stand-in where there is no hash), and get the same `401`, the same audit row and the
same count.

#### Changing a password

`POST /auth/password` needs a person's own session with role access and the current
password. The new password has at least 8 characters, as at setup. A change and a
reset also refuse more than 1,024.

| Case | Answer |
|---|---|
| an API token, or a device without role access | `403` |
| an account that signs in with SSO only | `409` |
| the current password is wrong | `403`, and it counts toward sign-in's lockout of that email |
| locked out | `429` with `Retry-After` |
| the session itself ended meanwhile | `401`, and nothing changes |

On success every session and signed-in device of the person ends, the one that asked
included. A browser gets a new session in the same answer; a native app signs in
again. The change and every refused attempt at the password are audited.

**The invariant.** A sign-in or a change that verified the old password never
succeeds once a concurrent change, redemption or issued code has committed. Every
path that writes a person's password, or makes a session from it, locks their row
before any other row of theirs, and **that lock is never held while a password is
hashed or verified**.

- A sign-in and a change verify first, then lock, then check that the stored hash is
  still the one they verified. If it is not, they are refused as a wrong password. A
  change whose own session ended meanwhile is refused before that (`401`).
- Redeeming a code compares it, hashes the new password, locks, and only then spends
  the code. Issuing one makes the unusable hash first, then locks and writes it.

#### Reset codes

A person who cannot sign in redeems a one-time code. Nobody but the person ever
knows the new password. (decision 164)

| Who issues it | How | Valid for |
|---|---|---|
| an administrator's own sign-in | `POST /users/{id}/password-reset` | 24 hours |
| adding a user | `POST /users` answers with the new person's first code | 24 hours |
| the host | `purser reset-password EMAIL` | 1 hour |

- The code has the setup code's form but is **stored only as a hash**, since it is
  shown once. A copy of the database, even with the key, yields no live code.
- There is one code per person. A new one replaces the last.
- **Issuing ends the old password for good**, and every session of the person with
  it. The account still counts as having a password, so another code can be issued,
  and a linked SSO identity still signs in. A code cannot be cancelled, because
  there is no password to go back to. (decision 423)
- **Adding a user** never takes a password: the request refuses any field it does
  not know. `sso_only` creates an account without a password or a code.
- An administrator cannot issue one for themselves or for an SSO-only account
  (`409`). An API token gets `403`, whatever its scopes.
- **An unexpired host code cannot be replaced through the API** (`409`), only by the
  command run again. Otherwise a second administrator, made from an account someone
  else got into, could swap the owner's code for one of its own.
- The user list shows an administrator when a code expires or that it lapsed, never
  on their own row. The code itself appears in no answer but the one that issued it.

**The host command** prints the code and the page's address to the operator's
terminal, never to Purser's log. It takes no password, so none reaches a shell
history or an agent's transcript. For an unknown email it lists the accounts that
have a password. It needs the encryption key, which it neither shows nor changes. It
first runs any pending migration, so on a newer image it upgrades the database. The
first administrator always has a password, so this command can always recover the
installation.

**Redeeming** (`POST /auth/password/reset`) needs no credential.

- An unknown email, an email without a code, a wrong code and an expired, spent or
  replaced one take the same steps and get the same `403`.
- The code is spent in one atomic step. Of two attempts with one code, one succeeds,
  and a code replaced meanwhile sets nothing.
- Success sets the password, ends every session of the person and signs this browser
  in. A live session cookie the request carried, whoever's it was, is signed out
  too, so no other tab shows one account while writing as another. A refused code
  ends nothing, and an API token is never ended this way.
- Issuing, redeeming and every admitted failure are audited, never with the code.

**On every path:**

- **API tokens survive.** They are separate credentials, and a changed or forgotten
  password is no evidence that one leaked. The screens and the command say so.
- **SSO-only accounts are refused** and never given a password: it would outlive the
  account's end at the identity provider.
- There is no MCP tool and no event. Account security belongs in the audit log.

### 9.4 Sessions, native devices and OAuth

Purser is the OAuth 2.1 authorization server of its own API. Every signed-in device
is a grant, whichever way it signed in. (decision 313)

| Lifetime | Value | Setting |
|---|---|---|
| browser session, in all | 7 days (1 to 365) | `PURSER_SESSION_TTL_DAYS` |
| browser session, without use | 8 hours (1 to 720) | `PURSER_SESSION_IDLE_HOURS` |
| native access token | 15 minutes | fixed |
| native grant, from its last refresh | 90 days (1 to 3650) | `PURSER_GRANT_TTL_DAYS` |
| authorization code | 60 seconds, one use | fixed |
| sign-in request waiting for consent, or for the SSO provider | 10 minutes | fixed |
| API token | none, unless one is given | per token |

The three settings can also be changed while Purser runs (9.11), and the ranges are
the limits on such a change; the environment variables are not checked against them.
A native grant has no idle limit of its own.

#### Browser sessions

- Every browser sign-in (setup, password, SSO, a redeemed code, a changed password)
  creates a grant named after the browser and system it came from.
- The session is a cookie: `HttpOnly`, `SameSite=Lax`, and `Secure` when
  `PURSER_PUBLIC_URL` is `https`. Both lifetimes are enforced on every request.
- Use is recorded at most once a minute. A live read that a server runs again by
  itself does not count as use.
- **The cross-site rule.** The browser sends the cookie by itself, so a request that
  is not a read and carries it is refused (`403`) when another page sent it:
  `Sec-Fetch-Site` is something other than `same-origin` or `none`, or, without that
  header, `Origin` is not the request's own, `PURSER_PUBLIC_URL`'s or a
  `PURSER_ALLOWED_HOSTS` name's (on the port written with the name, else the public
  URL's). `SameSite=Lax` alone would let a sibling subdomain through. A bearer
  token, a read, and a client that sends neither header are unaffected.

#### Signing in a native device

- **Clients are Purser's own**, registered in the code (`grants.CLIENTS`), and hold
  no secret: `purser-web`, which has no authorize flow because its sign-in makes its
  grant, `purser-linux` and `purser-mac`.
- **The request** needs `response_type=code`, `state`, PKCE with `S256`, and a
  redirect to `http://127.0.0.1` or `http://[::1]`, any port, on the registered
  path, with no user information, query or fragment. `localhost`, `plain` PKCE and a
  repeated parameter are refused.
- **An unknown client or an address it may not use is never redirected to**; it gets
  an error page. A valid request is sealed into an `HttpOnly` cookie, and the person
  signs in as usual, by password or SSO.
- **The consent page** names the client, the device, the account and what allowing
  it permits. Only that browser's own cookie session can read or answer it: a bearer
  token, a native device's included, gets `403`, so a device cannot approve another.
- The code is stored as a hash. A wrong verifier, address or client is refused and
  leaves the code usable; **a code presented again after its exchange revokes the
  grant**.
- A `scope` parameter is ignored. The device gets its person's role scopes, worked
  out again at every refresh.

#### Device permissions

A device acts with **role access** only when the person approved it on the consent
page: allowing sends back an identifier derived from the pending request and the
session viewing it, and a request or session that has changed since gets `409`.
Without it, the grant is limited: the device reads and writes the ledger as the
person but can do no administration and cannot change the password. (decision 420)

- Refreshing keeps the approval, and the grant's creation is audited with it.
- To approve a limited device, sign in on it again.
- Role access never adds to the person's role: administration still needs `admin`.

#### Refreshing

- A refresh token is used once. Each refresh gives a new access token and a new
  refresh token and extends the grant.
- **An earlier refresh token presented again, however old, revokes the grant**, with
  no grace period, so a client must refresh one call at a time.
- The replaced access token stops at once, and nothing opened with it outlives it: a
  live connection must send the new token within 30 seconds (§10.9), and an MCP
  event subscription ends and must be made again.
- Refreshing writes no audit row, and a device keeps one identity in the audit log.

#### Signed-in devices

Each person sees, renames and signs out their own devices, and an administrator
everyone's. Another person's device, or one no longer live, is `404`; the list
refuses an API token without `admin` (`403`).

A grant ends when someone signs it out, when its session token is revoked, when its
client revokes it, when a code or refresh token is reused, and when the person's
password is changed, or a reset code is issued or redeemed for them. That ends its
tokens in the same transaction and closes its live connections at once. Each grant
ended writes `oauth.grant_revoke` with the reason, except on the password paths,
whose own audit row records only how many sign-ins ended.

- `POST /oauth/revoke` takes the device's current access token or any refresh token
  it ever had, since whoever holds an old one could end the grant by presenting it
  anyway. It ends the grant only if that was issued to the `client_id` sent. The
  answer is `200` whether or not anything changed; an unknown client gets `401`.
- **Purser does not ask the identity provider again after sign-in.** A person
  disabled there keeps their session or device until it expires or an administrator
  signs it out.
- **Cleanup.** An hourly job deletes dead sessions that nothing refers to, and
  grants that are over and hold no token: revoked, expired, or a browser's whose
  session is gone. An idle native device keeps its grant until the grant expires. A
  device that refreshes at the same moment is never lost, and a refresh makes the
  access token's row again if cleanup removed it. A dead session that made
  something, or that other audit rows name, is kept, expired, as the record of who
  did it.

#### Discovery and proxies

`GET /.well-known/oauth-authorization-server` also gives Purser's version and the
oldest client version it expects; the client compares them, the server enforces
nothing. The issuer is the address the request reached. Behind a proxy that ends TLS
it is `https` only when the proxy is trusted (9.7); otherwise a client that
connected over `https` finds an `http` issuer and stops. SSO works from a native app
only when the app reaches Purser at `PURSER_PUBLIC_URL`, where the provider sends
the browser back.

### 9.5 Single sign-on (OIDC)

SSO is on when the issuer, client id and client secret are all set. Password sign-in
does not depend on it, so a wrong value cannot lock an administrator out. The
exchange follows OpenID Connect Core: the code flow with `state`, `nonce` and PKCE
`S256`.

- All three travel in one `HttpOnly` cookie. Over `https` it has the `__Host-`
  prefix, so a sibling subdomain cannot plant an attempt; over HTTP it is limited to
  `/auth/oidc`. The callback reads only the name its own mode sets.
- Discovery must name the configured issuer and, for an `https` issuer, `https`
  endpoints. Discovery and the provider's keys are fetched at each sign-in, with a
  10-second timeout and no redirects.
- The ID token must be signed with `RS256` or `ES256` and carry `iss`, `aud`, `sub`,
  `exp`, `iat` and `nonce`. With several audiences it needs `azp`, and any `azp`
  must be Purser's client id. An expired token gets no leeway; `iat` and `nbf` allow
  60 seconds.
- A failure gives a fixed message (`400` state, `401` token, `403` account refused,
  `502` provider). The log names the check, never a code or token.

**Which account it signs in.** An identity is the pair (issuer, subject). The first
line that applies decides: (decision 95)

| Case | Result |
|---|---|
| the pair is linked to an account | signs in |
| the subject is linked with no issuer recorded | the issuer is recorded, then signs in |
| the email, asserted as verified, matches an account with no link | linked, then signs in |
| the same, linked through another issuer | relinked: this is how an installation moves to a new provider |
| the same, linked to another subject of this issuer, or with no issuer recorded | **refused** (`403`) and audited; nothing changes |
| the email matches an account but is not asserted as verified | **refused** (`403`) |
| no account matches, automatic provisioning is on and the email is verified | a **member** is created |
| otherwise | **refused** (`403`) |

- `PURSER_OIDC_AUTO_PROVISION` is off by default. Linking, relinking and unlinking
  are audited.
- Only an administrator unlinking the account frees a refused one. The account and
  its password stay.
- An email identifies one account whatever its case, in every path that uses one. It
  is stored as entered.

### 9.6 What an agent sees

An agent that reads data into its conversation may send it to its model's provider,
so it can ask for less, call by call. Nothing is withheld unless the call asks, and
there is no setting or approval step. **It is a privacy aid, not an access control;
scopes are.** Purser's agent guidance teaches agents to withhold what a question
does not need. (decision 125)

| `withhold` | What is left out |
|---|---|
| `payee` | each payee's name is replaced by a stable reference, `py_` and ten characters; the payee text in a suggested transfer rule is left out |
| `description` | descriptions, posting memos, the names of schedules and suggestion drafts, a rule's match text, and a budget's name and notes |
| `amount` | the values of single transactions: row and posting amounts, the register's running balance (which gives each amount away), forecast-event and schedule amounts, a match's variance, a rule's amount bounds |

- The table gives the main fields; each tool's and route's own declaration is the
  full list. A field Purser does not know is refused.
- **Accounts and categories stay**: they carry most of the value, and the person
  chooses their names.
- **Aggregates stay exact**: totals, balances, net worth, balance series and a
  forecast's start, end and low. A total is the answer, so asking for one is the
  choice to see it.
- Amounts are exact or left out, never rounded or blurred.
- **Every field left out is named** in `withheld` (on each item of a bare list), and
  only when this answer really lost it.
- With `amount`, an account's balance history becomes end-of-day balances, since its
  steps are the amounts, and a forecast's daily series keeps only each day's
  balance.
- `read_series` takes the same choice; a direct read of a `purser://` resource
  leaves out only external identifiers.

**External account identifiers** are a separate default. Over MCP they are left out
unless a call passes `include: ["external_ids"]`, which only the tools that return
them take and which accepts nothing else. REST leaves them out for every API token
without `admin`. The digits SimpleFIN appends to an account's name are stripped for
the same tokens. **Plaid's account mask is stricter**: it is never put in a name and
reaches only an administrator's own sign-in, in the browser or on a device approved
for that role, never an API token of any scope (§7.7).

**References work as input.** A payee reference is accepted wherever an argument
names a payee, and as the whole of a rule's match text. Inside free text (a
description, a memo, a note, a name) or as part of a match text it is refused (`422`
over REST), so a reference can never be saved as a payee's real name. A message in
Ask your agent keeps one as written. A name the person typed is still a valid
filter.

**`present`** gives the agent a link to at most 50 chosen rows and a note. The page
behind it reads them in full from a route that refuses API tokens, so the values
reach the person without passing through the model.

#### How withholding is enforced

One engine (`purser/privacy.py`) serves MCP and REST.

- **A declaration is mandatory.** An MCP tool that does not declare what it returns
  does not register, and a test fails for a REST read route without one
  (administration, sign-in and instance routes are exempt).
- **The scrub is central and runs last**, on the finished answer, before it becomes
  text and before the audit records what left.
- **It works by path and by value.** Declared fields are dropped, then every string
  is searched for the withheld names, texts and amounts, so a headline that quotes a
  payee is scrubbed too. A string that is only a number, a date or an identifier is
  left alone.
- **Errors** lose every withheld value and, with `amount`, everything shaped like
  one.
- **An answer that cannot be scrubbed refuses**: a CSV read answers `422` to
  `withhold=amount`.
- **Events fail closed.** `purser/event_registry.py` classifies every key of every
  event type as an amount, a payee, private text or kept, and tests refuse to emit
  an undeclared one. A running instance records it and logs an error, never failing
  the write, and `GET /events` gives a token without `admin` only the declared keys
  and names the rest in `undeclared`. MCP Events serve a closed projection (§10.6).

**What it does not cover.** Write answers repeat what was written, Purser's own
pages show a signed-in person everything, and admin webhooks carry the payee and
description to a destination an administrator chose (9.8). Known side channels,
accepted: counts (how many rows `q` or a rule preview matches, `memo:` and `payee:`
included), the order of a list sorted by a field the call withholds (`sort=payee` with
`withhold=payee`, `sort=amount` with `withhold=amount`), the total of a group of one row, a forecast's omitted net when one event
was left out, and the steps between balances in an aggregate series.

#### Ask me before

One setting, `ask_before`, decides whether Purser asks the person through the
agent's client (MCP form elicitation) before a consequential write. (decision 151)

| Value | What happens when the client cannot ask |
|---|---|
| `never` (default) | nothing is asked of anyone |
| `when_supported` | the write goes ahead |
| `always` | the write is refused, naming where in Purser the person can do it |

These writes ask: `dispose_asset`; `reconcile_account`, when it would post an
adjustment on a date not yet reconciled; `set_starting_balance`, when it would set
or remove one; and `save_budget`, when it would replace the active budget. The list
is what the tools declare with `asking.Ask`.

- The question comes from a dry run that is always rolled back. A dry-run call never
  asks.
- A "no" or a dismissed question writes nothing. For a confirmation the answer then
  says `declined`; for a choice of account it is an error that asks for the path or
  id.
- An answer counts only for the question as it stands on the retry: if a figure has
  moved, the person is asked again.
- With either asking value, an account argument that is neither an id nor a path but
  names 2 to 20 open accounts is put to the person as a choice. The choice is
  carried between rounds sealed under a key derived from the encryption key, and is
  bound to the tool and the token.
- The call's audit row records the setting, each question and its outcome, and that
  the client reported it.

**This is not a security boundary.** The answer is whatever the client reports, so a
script or a compromised agent runtime can answer yes itself, and a `write` token can
do the same over REST without a question. An unattended runtime should not declare
that it can ask.

### 9.7 Network, hosts and TLS

#### Where Purser is reached from

| From | How | Who sets it up |
|---|---|---|
| the machine it runs on | `http://localhost:8000`, published on `127.0.0.1` only. The default. | nobody |
| the home network | plain HTTP, with `PURSER_BIND_ADDRESS=0.0.0.0` and `PURSER_PUBLIC_URL` naming the machine; both are needed | the operator |
| a native app | Purser's own HTTPS port, below. Compose publishes it on `127.0.0.1` only by default, like the HTTP port. | nobody on the same machine; from another, the operator, with the home network's two settings |
| beyond the home network | the operator's own HTTPS reverse proxy | the operator; Purser does not test it |

- **Plain HTTP means passwords and tokens cross the home network unencrypted**, and
  the documentation says so. A self-signed certificate for browsers and agents is
  rejected: each client would trust it separately, and people get past the errors by
  turning verification off, which is worse. (decision 117)
- Hosted connectors reach Purser from their vendor's servers, so nothing on the home
  network lets them in.
- `PURSER_PUBLIC_URL` is the one address Purser gives out, in links and to the
  identity provider.
- Purser cannot see how its port is published. It shows what the deployment reports,
  or `unknown`, never a guess. Addresses and the proxy are set where Purser is
  installed, never in the app.

#### Host names

`PURSER_ALLOWED_HOSTS` lists the other names and addresses Purser answers to,
exactly, each with an optional port. A wildcard stops startup. (decision 132)

- **The MCP endpoint** admits only the public URL's host, these names and the
  loopback names, and refuses any other `Host` with `421`. This is its protection
  against DNS rebinding. The bearer token is checked first, so only a token holder
  is told which address works.
- **The REST API checks no Host.** What protects it is the credential, and the setup
  code before there is one (9.2).
- The names also count as Purser's own origin in the cross-site rule (9.4), and the
  HTTPS certificate carries them.

#### Forwarded headers

Every rule that uses the client address or the issuer depends on this one.

- `X-Forwarded-For` and `X-Forwarded-Proto` are applied **only when the connection
  comes from a proxy listed in `FORWARDED_ALLOW_IPS`**. Unset, no proxy is trusted,
  one on the same machine included. The standard `Forwarded` header is never
  applied. (decision 163)
- A list that trusts everyone (`*`, `0.0.0.0/0`, `::/0`) is a warning at start and
  in Settings. Listing `127.0.0.1` lets any local process choose the address it is
  counted under.
- When a header arrives from a proxy that is not trusted, the process logs it once,
  without an address, and Settings names the address to add.

#### Request size

A request body over `PURSER_MAX_REQUEST_BYTES` (32 MiB; `0` turns the limit off) is
refused with `413` before it is read, because the body is otherwise read before the
caller is authenticated. A Quicken file upload has a limit of its own,
`PURSER_QUICKEN_MAX_FILE_BYTES` (1 GiB), and is read only after authentication, to
disk.

#### HTTPS for native clients

A native app holds a long-lived sign-in and cannot tell the home network from a
hotel's that uses the same addresses, so **it never uses plain HTTP**. Purser serves
it on a port of its own, with a certificate from its own authority. (decision 361)

| | Authority | Server certificate |
|---|---|---|
| Key | EC P-256 | EC P-256, new each time |
| Valid for | 20 years | 90 days |
| Replaced | never by itself, because clients pin it | when fewer than 30 days remain or the names change, checked every 15 minutes; open connections keep theirs |
| Kept | in the database, its key encrypted; the key is decrypted only to sign | in each serving process's memory, never stored |
| Made | by the first `purser serve`, and audited | by each serving process at start |

- **The authority cannot make another authority**, and the certificates it signs are
  for servers only. A server certificate's key stays off the disk where the platform
  allows it.
- A server certificate names the public URL's host, the allowed hosts, `localhost`,
  `127.0.0.1`, `::1`, and the machine's own name and addresses. In a container those
  are the container's, so the host's address must be in the first two settings.
- **The port** is `PURSER_HTTPS_PORT` (8443), TLS 1.3 only. `0` turns it off, and
  the same value as `PURSER_PORT` stops startup. `PURSER_HTTPS_HOST_PORT` says where
  the deployment publishes it. An inert copy (§2.1) serves none.
- **Its failure never stops the HTTP port.** It is logged and shown where a device
  would be connected. A failed renewal keeps the current certificate.

**Connecting a device.** `GET /connect` gives a signed-in person a link with the
address and the SHA-256 fingerprint of the authority, which the web app also draws
as a QR code without calling anyone. The link holds no secret; the person then signs
in (9.4).

- The app trusts that authority alone, for that server only, and checks the name as
  usual, so renewals and new addresses need no new pairing. When `PURSER_PUBLIC_URL`
  is already `https`, the link tells the app to validate that address normally
  instead.
- An API token gets `403`: pairing should come from Purser's own screen. When the
  port is off, has failed or has no authority yet, the answer is `503` with the
  reason, unless the public URL is already `https`.
- **Pairing trusts the link on first use.** The screen is itself served over plain
  HTTP, so an active attacker on the home network could alter the link at that
  moment. `purser admin connect-link` on the host avoids that: it checks the served
  certificate first and prints the same link and fingerprint with no network
  between.

**Two rules without exception.** No setting, flag or documented step turns
certificate checks off or has a browser or an agent use this port unverified. And
Purser's authority is never added to an operating system's, phone's or browser's
trusted certificates: it cannot be limited to one installation's names, so whoever
held its key could stand in for any website. An idea to move browsers or agents onto
it must answer that first.

**A compromised authority** is replaced by stopping every `purser serve`, deleting
its row, starting again and pairing every device again. Rotating the encryption key
does not replace it. A restored backup holds the same authority and key.

### 9.8 Outbound requests

This is every call Purser makes: the bank feeds (§7.1, §7.7), the price providers
(§8.3), the AI provider (§11.6), the identity provider (9.5), the webhooks below,
and Google's icon service, when an administrator saves an agent icon by name
(§10.8). An administrator or the operator turns each of them on. A copy started
inert (§2.1) calls none of them but the identity provider, so that a person can sign
in to it.

- Testing an AI provider or address that is not the saved one never sends the stored
  key. Saving a new address does send it there from then on, which is why only
  `admin` can.
- A price key is sent only to the provider it was entered for.
- No webhook request follows a redirect.

#### Where MCP event webhooks may go

This is the only case in which a token without `admin` can make Purser call an
address of its own choosing, so the destination is the check. (decision 150)

- **Only `https` addresses whose origin an administrator listed** in
  `PURSER_EVENT_CALLBACK_ORIGINS` (scheme, host and port, compared exactly, no
  wildcard). The list is empty by default, which turns webhook delivery off; polling
  needs nothing.
- The origin is checked when an agent subscribes and again before every delivery. A
  subscription whose origin leaves the list ends.
- A private address is allowed when it is listed, because a person's own agent
  gateway usually sits on one.
- **The check covers the whole origin.** A `read` token can have the signed
  challenge posted to any path there, and the error category can tell paths apart.
  List only an origin that does nothing but receive events.

**A refused origin is kept for approval, never allowed by asking.** The subscribe
sends nothing, records a request, and tells the agent whether it was `requested`,
`dismissed` earlier or `not_recorded`. An administrator approves it, which adds the
origin to the list, or dismisses it, after which asking again changes nothing. No
origin is added without that decision: not a private one, not a first verified
receiver's, not one an `admin` token subscribes to. A token with `admin` can decide
a request, its own included. (decision 159)

| Limit | Value |
|---|---|
| requests kept per token, waiting or dismissed | 5 |
| length of a recorded origin | 300 printable ASCII characters |
| a request lapses | 30 days after it was last asked for |
| verification handshakes per token | 5 a minute, failed ones counted; one at a time |
| handshakes at once, all tokens | 4, never on the threads that serve REST and MCP |
| one callback request | 10 seconds in all, at most 64 KiB read back |

- **A subscription belongs to its token** and needs `read`. The token is checked
  again before every delivery, idle time included, and the subscription ends with a
  signed notice when the token is revoked, expires or idles out, or when a device's
  access token is refreshed.
- Callback addresses, arguments and secrets are encrypted. The last error is kept as
  a category, never as the receiver's answer.
- An agent's deliveries run after the administrator's webhooks, in turn, so a slow
  or hostile receiver delays neither them nor another agent's by more than a turn.
- §10.6 "Limits and fairness of MCP Events" has the other limits. A subscription
  this process cannot decrypt is held, ends only after 24 hours, and never ends
  while the process has the wrong key (§10.6 "Events that cannot be read").

#### Admin webhooks

An administrator's webhook goes wherever the administrator says, with no list of
origins, and carries bank text on purpose. (decision 184)

- **Only `admin` adds, edits, tests or turns one off**, each audited without its
  secret, header value or hook token.
- **The optional authorization header** is encrypted and never returned, logged or
  audited. Its name may not be one Purser sets or one that changes how the request
  is framed or routed. A line break, a control character or non-ASCII text is
  refused in the name or value.
- **A header or hook token goes over `http` only to an address that reads as
  private**: RFC 1918, `100.64.0.0/10`, loopback, link-local, IPv6 unique local,
  `localhost`, a name of one label, or one ending in `.local`, `.internal`,
  `.home.arpa` or `.localhost`. A host written only in digits is judged as the
  address it stands for, and one that cannot be read as an address is not private.
- **That judgment is made from the text alone.** Purser does not check where a name
  resolves or where the connection goes. Use `https` where a resolver outside the
  home answers for such names.
- **Moving a webhook to another scheme, host or port** must enter the header value
  or hook token again, or clear it, in the same request.
- An address with a user name or password in it is refused, and a refused request's
  error leaves out the rejected input.
- A webhook that calls an OpenClaw agent must name its event types, because each
  delivery starts a paid turn, and it marks the event's text as untrusted.

One request has 10 seconds in all (20 for OpenClaw). Only the status line and
headers are read, never the body. A pass starts no request after 30 seconds. A
webhook is tested at most 3 times in 10 minutes. §10.7 covers filters, the body and
retries.

#### The delivery log

`PURSER_DELIVERY_RETENTION_DAYS` (30; 7 to 3650; environment only) is how long
finished deliveries and ended subscriptions are kept. A daily job at 08:30 UTC
deletes older ones and writes one audit row when it deleted anything.

- A delivery still waiting is never deleted.
- An admin webhook's delivery row is how it knows a transaction was already
  announced, so it goes only once the webhook has passed that event and the event is
  more than 7 days old.
- A subscription goes only when it has been ended for the whole period, has no
  delivery left, and its verified callback (7 days) has lapsed.

### 9.9 Audit

Every authenticated request and MCP call writes a **call row**, and every mutation
writes a **change row** with the token, the action, the entity and its state before
and after, in the same transaction as the change. A shared request id links the two.
Browser, device and agent are recorded the same way.

#### What a call row holds

- **An inventory of what was shared, without the values**: which kinds of data,
  fields, accounts and dates the final answer held, after withholding. Text or a
  shape Purser does not recognise is marked partial. Empty, denied and failed calls
  stay distinct from successful ones. It is not a copy of the answer.
- **What the call asked to withhold, what was withheld, and what identifying data it
  returned** (`requested`, `withheld`, `identifiable`), and separately the external
  identifiers it asked for and received. All can be filtered on.
- **Who called.** The credential, its owner and its scopes as they were then, and
  the integration. An API token can keep its integration's identity when it is
  replaced (9.1). A token shared by several agents is recorded as that one
  integration, never as a guess at which agent.
- Arguments are shortened, and raw tokens, passwords and headers are never recorded.

#### Capture before release

**An API token's REST answer and every MCP result are released only after their
audit row is committed.**

- If it cannot be written after three tries, the answer is withheld: `503` over
  REST, an error over MCP. **A write may already have happened**, and the error says
  to check before trying again.
- An API token's REST answer over 16 MiB is withheld with `413` and advice to narrow
  the request; a write may already have happened there too. A signed-in person's
  larger answer is sent.
- When the database has no free connection, the `503` that says so is sent first and
  recorded if possible. It carries no data.
- A live read (§10.9) is recorded each time it sends an answer; for an API token the
  row comes first there too.
- **A signed-in person's requests are recorded on a best-effort basis**, so a broken
  audit log cannot lock an administrator out. Their changes are still audited in the
  change's own transaction.
- A separate completion record says the answer was handed to the connection. Without
  it, delivery is uncertain. It never proves that the client received the answer or
  what it did with it.
- A webhook delivery that a receiver accepts writes one row, like a poll of the same
  event, in the transaction that marks it delivered.

#### Reading and keeping it

- The audit log and its export need `admin` and role access. The export is CSV, with
  cells made safe for a spreadsheet, or JSON, and covers every match. The window's
  end is fixed, so rows written meanwhile do not move the pages.
- Rows from before a kind of evidence was recorded never match a filter on it. Each
  process counts its capture failures since it started, for administrators only.
- **Retention is finite and the same for every row**: `audit_retention_days` (90; a
  change in Purser takes 7 to 3650, the environment variable is not checked), pruned
  daily at 08:15 UTC. What ages out with a row is gone: a write's before and after,
  how a category came to be set, and the tie that keeps a dead session's record. The
  `events` table is not pruned with it and stays the lasting record of what happened
  in the ledger.

### 9.10 Encryption and secrets

**The rule.** (decision 36)

- **The narrative is encrypted at rest**: the words that say who was paid, what for
  and why. That is payee and schedule names, transaction descriptions, memos, notes
  on ledger records and budgets, rules' match text, suggestion drafts and evidence,
  agent-panel text, audit and event payloads, and the bank's answers as archived
  (`raw_fetches`). What Purser takes out of an answer follows this list: the bank's
  account ids stay plaintext.
- **Every credential or private key Purser must read back is encrypted too**: bank
  and Plaid access, webhook secrets and headers, the secret settings, the setup
  code, the certificate authority's key.
- **A credential Purser only compares is stored as a hash**: passwords, tokens,
  reset codes.
- **The numeric skeleton stays plaintext**, because the database computes on it:
  amounts, quantities, prices, rates, currencies, dates, statuses, account and
  category paths, ids and content hashes. It is not all that stays plaintext: some
  words do too (below).

**What is encrypted** is exactly what `rotate_key.fernet_columns()` returns, plus
the key check. An encrypted column's name ends in `_enc` and has the type
`EncryptedText` or `EncryptedJSON` in `purser/models.py`; one the code encrypts
itself is named in `_RAW_CIPHERTEXT` (`purser/admin/rotate_key.py`). A new one must
be one of these, or rotation would miss it. The Security settings page lists what
is encrypted in plain words: `ENCRYPTED_COLUMNS` (`purser/api/config.py`) gives each
of those columns its words, and a test fails when one has none. The page also says
what stays readable, in line with the next paragraph.

**Words that stay plaintext** (whatever the function above does not return is not
encrypted): account and category names, paths and descriptions; the names of
investment account groups; the bank's account ids; budget names; security symbols
and names; a Plaid link's institution, account names and masks; users' emails,
display names and SSO issuer and subject; token and device names; admin webhook
addresses and header names; the category the AI provider suggested; every setting
that is not a secret; and what an audit row or event is about (its kind, actor,
channel, time and the ids it names), never its content. Encrypting the database's own files is the deployment's job, and
Purser cannot attest to it.

#### Finding things without decrypting them

- **A keyed hash stands in for a name** where SQL must match one, such as a payee's
  normalized name or a rule's match text. A plain normalized column would leak what
  the ciphertext hides.
- `transactions.content_hash` is keyed as well, so a copy of the database cannot
  confirm a guessed date, amount and description.
- Ids that SQL needs from an encrypted payload are kept in columns of their own,
  such as an event's `dedup_key`.
- **The keys for these are random and stored encrypted** (`encryption_keys`): one
  for names, one for content hashes, one for payee references. They are never
  derived from the main key, because a rotation would then invalidate every hash and
  reference.

#### The key

`PURSER_ENCRYPTION_KEY` is a Fernet key, or several separated by commas: the first
encrypts and every one decrypts.

- **Without it nothing starts.** Every role command stops before it listens.
- **A wrong key stops startup too**, naming both fingerprints: the database holds a
  known value encrypted under the right one.
- The setup wizard shows the key once for recording. After the administrator
  acknowledges it, the route answers `410` for good. The acknowledgment is audited.
- **Rotating.** Restart every Purser process with `<new>,<old>`, run
  `purser admin rotate-key`, then drop the old key. The rewrite is one transaction
  and never exposes plaintext. Hashes and references do not change. A process that
  still holds only the old key can read nothing until it is restarted; nothing is
  lost.

#### Secrets from files

`PURSER_ENCRYPTION_KEY`, `PURSER_DATABASE_URL`, `PURSER_OIDC_CLIENT_SECRET` and
`PURSER_AI_API_KEY` each have a `_FILE` form that names a file holding the value.
(decision 156)

- **Any doubt stops startup**: both forms set, or a file that is missing, not a
  regular file, unreadable, empty, not UTF-8 or over 64 KiB. An empty variable
  counts as unset, and whitespace around the value is dropped.
- **The content is never shown.** The error names the variable and the path. A path
  that cannot be opened is quoted only when it is absolute and its parent directory
  exists and is not the root, since anything else may be the secret itself.
- The value is never put in the environment or passed to a child process, and no
  settings error or traceback prints it. The error is deliberately not a
  `ValueError`, which would carry every setting in its message.
- A file keeps a secret out of `docker inspect`, not away from whoever runs the
  host. Purser does not check its permissions, because Kubernetes and Swarm mount
  secrets readable by all; the documentation recommends owner UID 999 and mode 0400.
- **The shipped Compose files must not require the key themselves**
  (`${PURSER_ENCRYPTION_KEY:?}`): Compose checks that before it merges an override,
  so no override could switch to a file. Purser's own startup error is the guard.
  (decision 158)

### 9.11 Runtime settings

An administrator changes a fixed set of settings while Purser runs, through
`/config`; the fields of `ConfigUpdate` (`purser/api/config.py`) are the list. A
stored value overrides the environment's, and resetting a key returns to it. Every
change is audited.

- **Secret settings are write-only**: `ai_api_key`, `oidc_client_secret`,
  `price_api_key` and `price_fallback_api_key`. They are encrypted, no route returns
  them, and the audit log records only whether they are set. The Plaid keys follow
  the same rule through their own routes (§7.7).
- **Storing "nothing" differs from resetting.** The few keys in `NULLABLE_KEYS` take
  an explicit `null`: for the issuer or client id it turns SSO off, and for the AI
  key it means no key, even when the environment sets one. Any other key refuses
  `null`, and a blank client id or secret key is refused (`422`), not read as
  `null`.
- **What decides how Purser is deployed is read from the environment only**: the
  database address, the encryption key, the listening address and ports, the public
  URL, the allowed hosts, the log level, the documentation's address, the delivery
  log's retention and the sign-in throttle. A stored value that took effect only at
  a restart would be a trap.

### 9.12 Search over the narrative

SQL cannot search encrypted text, so **`purser serve` keeps a decrypted copy of the
searchable text in its own memory**: payee names, descriptions, posting memos and
the rows' memos. It is never written anywhere, so nothing new is stored at rest.
(decision 135)

- A search finds the matching ids in memory. Every other filter, the order, the
  total and the page come from SQL on the plaintext skeleton.
- **A search sees every committed row**, those the separate worker wrote included,
  and every committed change to a memo or to a pending row's text. Statuses, dates
  and amounts are never copied, so they are never stale.
- A check every ten minutes rebuilds the copy if it no longer agrees with the
  database, as after a restore.
- Until the copy is built, or in a process that never builds one, the rows are
  decrypted for each search. The answer is the same, only slower. The copy belongs
  to one key and one database and is never used with another.
- **An index of hashed words at rest is rejected.** It would store how often each
  word occurs, which can be matched against the words banks use, and lose
  substrings.

#### The search grammar

One syntax (`purser/core/search_query.py`) serves the register's search box, REST
`q` and MCP `q`. A query is a list of clauses separated by spaces, and **every
clause must hold**, together with the call's other filters. There is no `OR`.

| Clause | Finds |
|---|---|
| `word`, `"a phrase"` | that text anywhere in the payee, the description or a memo |
| `payee:` `desc:` (or `description:`) `memo:` | the same, in that field only |
| `payee:py_…`, or the reference alone | exactly that payee |
| `account:` `category:` | any part of a name or path; a category includes everything beneath it |
| `amount:` | the size of the row's amount, without a sign: `42.10`, `>100`, `<=20`, `10..20` |
| `date:` | a year, a month or a day, a comparison or a range |
| `status:` | one or more of `expected`, `pending`, `posted`, `void`, separated by commas |
| `is:` | `needs-review`, `debit` or `credit` |

- **A leading `-` excludes.** It is refused on `amount:`, `date:`, `status:` and
  `is:`, except `-is:needs-review`.
- Case, accents and punctuation do not matter (`7-eleven` finds `7 eleven`). Letters
  and digits of every script are kept.
- `amount:` compares the amount in the account searched. With no account given, it
  compares any of the row's real accounts; for a split, its own line.
- `memo:` reads posting memos and the row's memo. `desc:` never reads a memo, so a
  rule never matches on one.
- **Typo tolerance is asked for.** `word~` also finds a word one edit away: a letter
  added, dropped, changed or swapped with its neighbour. It works for one word of 3
  to 32 characters without a digit.
- When a search with one text word finds nothing, the answer may suggest the nearest
  spelling (`did_you_mean`). It needs the copy in memory, and is left out when the
  call withholds the payee or the description.
- **Half-typed queries work.** An empty value or an open quote is accepted. An
  unknown `word:` is ordinary text, because bank descriptions contain colons, unless
  it is one letter from a field's name, which is an error naming the fields.
- Clauses that contradict each other match nothing. A malformed value or an unknown
  payee reference is an error (`422` over REST).
- A query has at most 1,000 characters and 40 clauses, and more is an error.

#### Completing a payee

`GET /payees` (`read` scope) completes a payee as it is typed, from the payees the
ledger has (decision 431). Any `read` credential gets the same list: Purser has no
per-account access.

- **What matches.** A payee whose name, or a later word of it, starts with `q`,
  folded as search folds text. An empty `q` lists every payee; punctuation alone
  lists none. `q` has at most 200 characters; `limit` is 8 by default and at most
  50.
- **What counts as a use.** A row the register shows today: pending, posted, or a
  manual transaction waiting for its bank row, dated on or before the ledger day. A
  plan, a voided row and a corrected or replaced row are not uses, and a payee with
  no use is not listed. Nor is a row Purser makes itself a use while it has the name
  Purser gave it: a change in value, money put in, a starting or opening balance, a
  reconciliation's or a brokerage's balance adjustment. Those are not names anyone
  would enter; one that another row also has is listed for that row. A payee merged into another counts under the surviving name,
  which is the only one matched and listed.
- **Order.** Payees used in `account` first, even over a better match elsewhere;
  then names `q` starts before names with a later word it starts; then uses in the
  account, uses anywhere, the latest use, the name.
- **Category.** With `account`, each item carries the category last chosen for that
  payee in that very account, money in or out, from the rows payee memory reads
  (§11.5): never the uncategorized placeholder, and null when there is none.
- **Where the names come from.** The names are the in-memory copy's, which keeps
  each payee's spelling beside its folded form; until the copy is built each call
  decrypts them. Counts, dates, the order and the category are read from SQL on
  every call. `withhold=payee` gives references in place of names.
- A client waits for a short pause in typing before asking, and drops the answer to
  an earlier text.
- **Which fields.** A client completes every field a person types a payee into,
  never one that holds text to match (a rule's, a schedule's bank payee text, a
  webhook's). The list opens on typing only and picks nothing until the person moves
  to a payee, so any name may be typed. Escape closes it and keeps the text
  (decision 435).
- **The category it brings.** Only in Add transaction, and only while the person has
  picked no category: a payee taken from the list fills Category with its
  `category`, for as long as the field names that payee.

## 10. MCP and agent interfaces

This section covers what Purser offers an agent or another program beyond plain
REST: the MCP tools and their answers, the Needs attention list, the widgets and
series, events and webhooks, the requests a person sends an agent from the page,
and live reads. §9 owns tokens, scopes, withholding, "Ask me before", the audit
trail and where webhooks may go.

Three rules hold throughout:

- **One service.** A REST route and an MCP tool that do the same thing call the
  same function, so they give the same figures and the same refusals.
- **Purser computes, the agent reads.** An answer arrives complete and added up.
- **Nothing here widens access.** A widget, an agent request, a subscription and a
  live read all work under the caller's own token and scopes.

| Term | Meaning |
|---|---|
| headline | the one-sentence text of a tool answer |
| structured answer | the tool's `structuredContent`, checked against its declared schema |
| widget | an HTML view of a tool answer, shown by hosts that support MCP Apps |
| series | a full-resolution body behind a `purser://` URI |
| type, level | what a Needs attention item is, and how pressing its type is |
| MCP Events | the event subscriptions an agent makes for itself |
| admin webhook | a delivery an administrator set up |
| agent request | a question or a change a person sends their agent from the page |
| anchor | the thing on the page an agent request points at |

### 10.1 Design rules for tools

The complete list of tools, with arguments, descriptions and defaults, is
`docs/src/content/docs/reference/mcp-tools.md`. `scripts/export_mcp_catalog.py`
builds it from the code and CI fails when it is out of date. This section holds
the rules the tools share, and 10.10 the meanings that belong to one tool.

- **One call answers one question.** Totals, counts and comparisons come from
  Purser. An agent never adds up rows, and a total covers everything that matched,
  not only the rows listed.
- **A list is whole rows.** A row is never cut short. A list that left something out
  says `truncated` or counts the rest, and names the way to it: an offset, a cursor,
  a `purser://` URI or another call.
- **A write names what it changed** and does not echo everything around it. A
  refused write says why and what to do instead.
- **Every tool declares its scope and what it emits** where it is registered (§9.6).
  A missing scope or declaration fails at import. A tool that emits a payee,
  private text or a single amount takes `withhold`; one that emits external
  identifiers takes `include`; the answer lists what was left out in `withheld`.
- **Every call is audited**, a denied one included. The call's row and the rows of
  what it changed share one `request_id`.
- **Transaction ids** in arguments, answers, messages, events and links are the
  public ids of §4.8. A read returns the current transaction; the history gives the
  exact revisions.
- **Every answer has at least one text block.** An empty bare list answers the text
  `[]` beside `{"result": []}`. A gateway may rebuild an answer from its text
  blocks, so an answer without one would lose its structure too.
- **Every answer is checked against its declared schema.** A mismatch fails the call
  and names the path, never the values.

**Errors** are plain sentences. A refusal a caller may handle in code starts with a
stable code and a colon, for example `preview_stale:` or `cash_already_recorded:`.
A refusal by the database gives its one-line reason at most, never the statement or
its values, and a write that lost to another at the same moment is told to try
again. A call that withholds fields has them removed from its error text too.

**Dry runs.** `dry_run` is offered by the writes that change many rows, or rows whose
result is hard to foresee: batches, splits and merges, trades, reconciliation, a
starting balance, a void, feed mapping. It is not on every write; the reference
shows which. A dry run writes nothing to the ledger and never triggers "Ask me
before" (§9.6).

- It is off by default, except on the three batch captures
  (`record_position_events`, `upsert_lots`, `upsert_awards`), where it is on. They
  commit with `dry_run=false` and `expect_hash` set to the preview's `plan_hash`. If
  anything has changed since, the commit is refused with `preview_stale`. Sending
  the same capture again does nothing.
- `map_feed_accounts` without arguments answers the proposed plan and writes
  nothing.
- `recategorize_with_ai` still sends the rows to the provider in a dry run, and they
  count toward the daily limit (§11.4).

#### Titles and behaviour hints

Every tool publishes a title and all four MCP hints, because the protocol reads a
missing hint as the worst case (decision 147). They come from one table,
`purser/mcp/toolmeta.py`. A tool with no entry fails at import; an entry with no
tool fails a test.

| Hint | True when |
|---|---|
| read-only | the tool writes nothing but its audit row. It is derived from the tool's audit kind, never written by hand; a read-only tool is also published as idempotent and not destructive. |
| destructive | a call can remove, void, reverse, replace or overwrite something recorded. A write that only adds is not. |
| idempotent | a repeat with the same arguments changes nothing more outside the audit log. A refused repeat counts; one that appends an event, refreshes a suggestion or archives another fetch does not. |
| open world | the call itself reaches a system outside Purser: `trigger_sync`, `refetch_feed` and `recategorize_with_ai`. An event sent later by the worker does not count. |

Tests prove the read-only and idempotent hints by calling each tool. The title is
also sent as `annotations.title` for older clients. `tools/list` is sorted by name,
so clients and prompt caches see a stable order. The server's own entry carries the
name `Purser`, its version and its icon as `data:` URIs, never an external address.

### 10.2 Response size and the tools allowed past the target

A typical answer stays under **500 tokens**, measured as 1,900 characters of JSON.
That is a target, not a ceiling. A tool whose complete answer is a short table of
computed rows may pass it, up to the bound named for it here. Do not cut such an
answer to reach the target: an agent that gets half a table rebuilds the rest by
hand. Past its bound a tool lists whole rows, counts the rest and says where the
next page starts.

| Tool | Bound | How it fills it |
|---|---|---|
| `needs_attention` | 15,700 characters | 10.4 |
| `budget_status` | 3,400 characters | Lines over budget first, largest overage first, then projected over, then the rest by size; totals and counts cover every line. The extra detail on over and projected-over rows is added only within 1,900, so a small budget stays inside the target. |
| `tax_summary` | 3,000 characters, 20 rows a list | Sections are paged by offset. In the summary, lots turning long-term are fitted before the accounts left out. |
| `sell_estimate` | 3,000 characters, 20 lot rows | Lot rows are paged by offset; the totals always come whole. |
| `investment_performance` | 5,000 characters, 12 rows | Not paged. The rest are summed into one "Other holdings" or "Other accounts" row with a count, so the table adds up. |
| `asset_mix` | 2,500 characters, 12 symbols or holdings | The classes always come whole; the symbols or holdings are paged by offset. |
| `record_position_events` | 6,000 characters, headline included | Counts, hash and the first refusal, cut at 1,500 characters. Detail for each event comes only when asked, at most 20 events a page. |
| `recategorize_with_ai` | one entry a transaction, at most 100 | The caller needs every row's outcome; `counts` is the summary. |
| `categorize_transactions` | at most 50 refused ids | Refused rows are grouped by reason with their counts; `refused_unlisted` counts the ids not listed. Changed rows are never listed. |
| `read_series` | exempt; refuses a body over 200,000 characters | It returns a document whole. The refusal says to narrow the window. |
| `read_skill` | exempt; one `SKILL.md` | It returns a document whole. |

These tools fit their rows to the target itself, keeping what matters most:

- `forecast_balance`: the event that makes the low, then the largest by size, listed
  in date order. `omitted` holds the count and net of the rest, so
  `start_balance + listed events + omitted.net = end_balance`. `truncated` means the
  size dropped an event; one left out by the caller's `materiality` is only in
  `omitted`.
- `suggest_budget`: the largest categories. A parent whose figures equal its one
  child's is left out.
- `list_budgets`: the active budget first.
- `list_holdings` for one account, `list_lots` and `list_awards`: a page at a time.
  `list_holdings` pages by symbol, so no position comes twice. Each page reads the
  newest set, so a position added meanwhile before the cursor is not listed.
- Unvested units (§8.5): `list_awards` sums them for each symbol on its first page
  only, largest first, in at most half the target so that awards still fit.
  `unvested_truncated` says symbols were left out; `GET /accounts/{id}/awards` has
  them all. `list_holdings` shows the three largest symbols of an account and counts
  the rest in `unvested_more`.

### 10.3 Discovery and docs

- **`describe`** gives a new session the data model, conventions, category tree,
  accounts, rule counts, review counts, the list of skills and the sync limit in one
  call. What every session needs is there or in the server's `instructions`.
- **Skills** are step-by-step guides for a whole job, one
  `purser/skills/<name>/SKILL.md` each (decision 152). They are static text, the
  same on every instance. They are served through the MCP Skills extension, and by
  `read_skill` for clients and gateways that forward only tools. The installable
  `skills/purser/` is generated from the same files by `scripts/export_skills.py`.
  Guides kept outside the server were rejected: they could describe tools the server
  does not have.
- **`llms.txt`** and the tool guide are generated from the same source as
  `describe`. Tools meant only for a widget are left out.
- **OpenAPI descriptions** are written for agents: when and why to use a route, not
  only what it does.
- **The docs site** (`docs/`) is the layer above, with its own `llms.txt`, each page
  as raw markdown, and the OpenAPI document.
- **`search_docs`** searches a prebuilt index that ships inside the package
  (decision 41), so it works offline. Fetching the site at run time would make a read
  depend on the network, and an index built only into the image would be missing from
  a package install. `PURSER_DOCS_URL` sets the links in its results.

### 10.4 Needs attention

Everything Purser asks a person to look at is sorted into **types**, and each type
has a **level**. One table, `TYPES` in `purser/attention.py`, defines both for the
web app, REST and MCP; nothing restates it (decisions 148 and 154).

| Level | Title | Counted | Meaning |
|---|---|---|---|
| `problem` | Problems | yes | something may be wrong |
| `decide` | To decide | yes | waits for a decision |
| `recommended` | Recommendations | no | optional |
| `done` | Done for you | no | done, shown for information |

The types, in the order they are shown:

| Level | Key | What it holds |
|---|---|---|
| `problem` | `late_bills` | late planned payments and deposits (§5.22) |
| `problem` | `unmatched_entries` | late entered rows that no bank row has matched (§5.22) |
| `problem` | `reconciliation_adjustments` | reconciliation differences nobody has explained or accepted (§3.7) |
| `problem` | `sign_changes` | an account whose bank sent rows again with the opposite sign, with up to three mirrored pairs as evidence |
| `problem` | `bank_connections` | a bank login that needs the person |
| `problem` | `rules_to_closed_accounts` | an active categorize rule whose target account is closed (decision 201) |
| `decide` | `payment_variations` | "Confirm matches": proposed matches |
| `decide` | `possible_transfers` | transfer cards, then bank rows that may belong to a split's account line |
| `decide` | `split_entries` | one bank row that exactly equals several waiting split entries, or a merge undone in the last week by a change to its pending row (§3.3) |
| `decide` | `uncategorized` | rows with the review reason `uncategorized` (§4.10) |
| `recommended` | `recommended_schedules` | recurring payments Purser found (§6.8) |
| `recommended` | `category_rules` | suggested splits and trade rules, and transfer rule cards from before a link offered its own rule (§5.17), which nothing files now |
| `recommended` | `uncategorized_other` | one item while other uncategorized rows exist that need no review, such as imported history |
| `recommended` | `stale_prices` | an open brokerage account with holdings valued at an old price (decision 399) |
| `done` | `confirmed_automatically` | matches a schedule's rule confirmed and split entries the matcher settled, in the last 7 days |

- A kind of suggestion (§6.9) that no type names becomes a type of its own at `decide`,
  with no actions. It is counted until someone classifies it.
- A pending row an API token wrote is not a type. Nothing records an intent to
  propose, so it is a pending row like any other.

**The count** is the sum of the `problem` and `decide` types. It is the same number on
the web app's link, on the Dashboard and in `needs_attention`. Two matches that
compete for one row are two decisions. For `uncategorized`, only rows dated today or
in the `attention_uncategorized_days` days before it add to the count (1 to 3650,
default 90, env `PURSER_ATTENTION_UNCATEGORIZED_DAYS`). It goes by transaction date,
not arrival, so a first sync that brings months of history does not flood it. Older
rows stay listed.

**Each item is a card a person can judge**: account, both dates, descriptions and
amounts, with differences also said in words, not only in colour.

**Actions.** An item carries the decisions it accepts as complete tool calls:
`{label, tool, arguments, needs?}`, where `needs` names what the caller must supply.

- The labels are the web app's button words. `withhold` changes neither labels nor
  arguments.
- A decision no tool can carry out is left to the item's `url`: undoing an automatic
  match, activating a draft rule, changing a rule to a closed account, signing in at
  a bank.
- A late bill offers the actions of §5.23. An unmatched entry offers one: find its
  bank row, or, when none of its accounts has a feed, mark it paid with the actual
  amount and date. Correcting the entry itself is left to `url`.
- Purser never merges split entries on its own. The item lists up to three
  combinations with their evidence and the person picks one. Keep is not offered:
  an entry that no row fits belongs to the account's reconciliation (decision 228).

**Dismissing.** Only recommendations can be dismissed (`dismiss_recommendation`,
`POST /attention/dismiss`, write scope; decision 235).

| Type | What dismissing does |
|---|---|
| `recommended_schedules`, `category_rules` | rejects every open card of the type that is not snoozed, for one account if given, for good and without undo. `confirm_count` must equal the current count, so a card filed since is never dismissed unseen. Each card is recorded as if rejected alone. |
| `uncategorized_other` | snoozes it for 30 days, hides it for good, or restores it. The review summary and `describe` still give the count. |

**The two reads**

- `GET /attention/summary` answers every type and level with its counts and nothing
  else. It uses count queries only, so every page can call it.
- `needs_attention` answers the types that hold something, each with its counts, its
  first items (`limit`, 1 to 10, default 3) and the existing call that pages the rest.
  `account` narrows it. Its `kind` argument takes a type's key and keeps that type's
  items, while the totals still cover every type and the headline names that type
  first.

Its answer is fitted to 15,700 characters a round at a time: every type's first item
before any type's second. The filling stops after the first round in which an item
did not fit. Counts are always exact and `truncated` says an item was left out. The
bound is sized so that every type shows its first item when all are busy, except the
last one, `confirmed_automatically`, which asks for no decision. A new type needs the
bound checked again. A review type names at most three accounts and a stale-price
item at most five holdings, largest first.

**Links** carry ids only and start with `PURSER_PUBLIC_URL`.
`/needs-attention?type=<type>&card=<id>` opens the page at a card. A link to a row, an
account's feed page, a search or a Holdings tab starts with `/?attention=` instead,
because a browser that opens `/accounts/<id>` directly gets the REST route. The group
names of older links still work, also as the tool's `kind`, except `review`: it
became two types, so there it is refused with their names.

**Withholding.** Payees become references. Descriptions, labels, memos and item
amounts are left out, a combination's total and difference included. The headline
holds only titles and counts.

### 10.5 Presentation layer

Eight read tools answer in three tiers: `forecast_balance`, `net_worth`,
`spending_summary`, `list_recurring`, `whats_new`, `balance_history`,
`budget_status` and `needs_attention`.

1. a one-sentence headline;
2. a compact structured answer with a declared contract;
3. a widget, named in `_meta.ui.resourceUri` and served as an MCP resource
   (`ui://purser/<name>`) under the MCP Apps extension (SEP-1865).

A host without MCP Apps gets a complete answer from the first two.

**Widgets** are built with the image from `frontend/widgets/` and hold no account
data. The host gives a widget the tool's answer and passes its calls back as tool
calls, so a widget has the token's scopes and no more. They share their chart parts
in `frontend/widgets/lib/chart.ts`. A registered widget with no
`frontend/widgets/<name>/index.html` fails a test. A widget draws first from the
structured answer and may then read the full series. Two answers of different shapes
are never merged on the server: the balance history widget fetches its forecast
itself.

**The Needs attention widget is the only one that writes**, and only by calling the
tool an item's action names, with its arguments unchanged (decision 149).

- A `needs` other than a category opens the item's `url`.
- Undo appears only where an existing tool undoes the decision.
- After each decision the model is told the type, id and label, never a payee,
  description or amount.
- When the agent's call withheld fields, the widget reads them for the person through
  `attention_details` (at most 50 ids). That tool is declared for widgets only, but
  the host enforces this, not Purser. So a widget-only tool must never return
  anything a `read` token could not already read.

**Series.** Full-resolution data stays out of the structured answer, behind
`purser://` resources. They use the same bearer authentication as the tools and are
exempt from the size target.

| URI | Body |
|---|---|
| `purser://forecast/{account}/{horizon}` | every forecast day |
| `purser://net-worth/daily` | net worth a day |
| `purser://balance-history/{account}/{period}` | the balance at every change, each point with its `transaction_id` |
| `purser://budget-status/{budget}/{period}[/{category}]` | the complete status table; `YYYY-MM`, `YYYY` or `START_END` |
| `purser://budget-history/{budget}/{months}` | budget against actual a month; `12m`, 1 to 60 |
| `purser://budget-suggestions/{lookback}[/{category}]` | the complete suggestion table |
| `purser://investment-performance/{scope}/{period}` | the daily series with the first configured benchmark, never the target mix |
| `purser://asset-mix/{scope}/{period}` | the mix on every day, with today's mixes applied to past holdings |

- **A URI a tool hands out always resolves, and covers exactly what the answer
  covered.** The tool and the resource check and resolve a window with one function.
- A balance history period is a window ending today (`30d`, `90d`, `1y`, `all`) or an
  explicit `START_END`. It returns at most 5,000 points, oldest first, and says
  `truncated`. It is one point a change, not a day, because that is what the register
  shows.
- Net worth, performance and asset mix go back at most ten years, because each day is
  a full valuation. Net worth's `all` never starts after today.
- An investment scope is `all`, `group:<group>`, `tax:<tax type>`,
  `account:<account>` or, for performance, `holding:<account or all>:<symbol>`,
  `holding:group:<group>:<symbol>` or `holding:tax:<tax type>:<symbol>`. A lot has no
  series.
- **`read_series`** returns the same body byte for byte, for clients and gateways that
  forward tools but not resources (decision 77). It takes `purser://` URIs only. A
  widget tries the resource first and then this tool.

### 10.6 MCP Events

An agent can be told about events instead of asking again and again. The server
offers the MCP Events extension (`io.modelcontextprotocol/events`, SEP-3415):
`events/list`, `events/poll`, `events/subscribe` and `events/unsubscribe`
(decision 150). These are protocol methods the agent's runtime calls, not tools.
There is no push stream. Every method needs the `read` scope.

- **The catalog** (`purser/event_catalog.py`) declares each event type once: its
  description, payload schema, filters, which keys are single amounts, and how the
  payload is built. Filters are applied before delivery.
- **Payloads are for triage**: ids, account and category paths, dates, codes and
  amounts, never a name, description or bank message. They are built when the event
  is served. `GET /events` still answers the stored payload.
- **Polling** always works and keeps no state in Purser. The caller holds an opaque
  cursor. A position older than `maxAgeMs` or 30 days is moved forward and the answer
  says `truncated`.
- **Webhook subscriptions** follow the specification's webhook mode: the client's own
  signing secret, Standard Webhooks signatures, a handshake that proves the URL wants
  the events, a lease the client renews, and a final message when the subscription is
  ended or its token revoked. Only `https` origins an administrator listed in
  `PURSER_EVENT_CALLBACK_ORIGINS` are allowed; the list is empty by default, so
  webhooks are off (§9.8).
- The older webhook profile some platforms ship is accepted too. A client on the
  2026-07-28 protocol gets `-32027` for a callback failure; an older one gets
  `-32015`.

#### The barrier

An event can become visible after a later one, because its transaction started
earlier and committed later. So polls and deliveries read only events older than the
start of the oldest client transaction still open on the database. No event is
skipped, but one long transaction delays them all. The webhook job therefore commits
each delivery on its own and holds no transaction across an HTTP call. Counting only
transactions that have written was rejected: one that writes later would need its own
guard.

#### Limits and fairness of MCP Events

A `read` token must not be able to stall Purser or crowd out another agent, so
everything an agent can grow has a bound. §9.8 has the handshake limits.

| What | Limit |
|---|---|
| Events in a poll | 50 by default, at most 100 |
| Stored events one poll looks at | 500, so a narrow filter can answer an empty page with `hasMore: true` |
| Suggested wait between polls | 60 seconds |
| Subscriptions for a token | 100 |
| Lease | 5 minutes to 7 days, 24 hours by default; `ttlMs: null` gets the longest |
| A verified URL stays verified | 7 days for the token |
| A replaced secret still signs | 15 minutes |
| Attempts | 5, after waits of 1, 2, 4 and 8 minutes; 410 and 413 are final |
| Queued in one pass | 100 for a subscription, 200 for a token |
| Waiting deliveries | 500 for a subscription, 1,000 for a token; nothing more is queued until they drain |
| Sent in one pass | 50, and none started after 30 seconds |
| Kept after they end | `PURSER_DELIVERY_RETENTION_DAYS` |

- **The caps only delay.** A subscription's position stops before the first event it
  did not queue, and the cursor handed back never passes a waiting delivery.
- **Delivery is at least once.** `webhook-id` names the delivery, not the event.
  Renewing a live subscription keeps its position, whatever cursor is sent.
  Subscribing again after it ended, with an older cursor, sends the events after that
  cursor again.
- **Agents take turns.** Admin webhooks are served first and their work is committed,
  so an agent's failure cannot touch it. The agents' pass then goes round the tokens
  and their subscriptions. When a receiver refuses the connection, fails TLS or does
  not answer, that token's other deliveries to the origin wait for the next pass and
  use no attempt.
- **Handshakes.** Two subscribes by one token to one URL at once send one challenge,
  and the second waits for it up to 15 seconds. A refusal names the limit reached and
  `retryAfterMs`. The limit is kept in memory, so each serving process counts its
  own; a shared one would need the database.
- **A database error of Purser's own** stays with the subscription it happened in. It
  keeps its position, shows `internal_error`, and is tried again on the next pass.

#### Events that cannot be read

The database holds a known value encrypted under the right key (§9.10), called the
**canary**. When a stored value does not decrypt, reading the canary tells two
faults apart (decision 162).

**This process has the wrong key**, as after a key rotation it was not restarted
for. The delivery job does nothing at all and logs `webhooks.key_mismatch`: nothing is
queued, sent, counted or ended, and no late-bill event is written. A poll stops before
the event with `hasMore: false`, and a renewal is refused. A restart with the current
key carries on from there.

**The key is right and one row does not read.** Nothing behind it is held up:

| Where | What happens |
|---|---|
| a webhook | The event is queued unfiltered and tried again after 1, 2, 4 and 8 minutes, then hourly. It is passed only after 24 hours **and** five attempts. The audit log names the event and the delivery, never the payload. If it reads again, its attempts start afresh and its filters are applied; an event that does not match is closed unsent. |
| a poll | It passes the event at once, because the caller keeps the cursor and loses nothing. `skipped` names it with a cursor just before it, and it counts toward the page. |
| a subscription's own URL, arguments or secret | It is held: nothing is queued, sent or lost. After 24 hours it ends as `faulted`. |

The day covers a rotation that restarts one process long after another. A renewal's
`deliveryStatus` shows a hold, a failure and the last ten events passed, and the
administrator's list shows the same facts. An agent can always renew or end its
subscription, since the row is found without reading its stored values; a renewal
under the right key writes them again.

Known limit: `GET /events` fails a page that holds an event that does not decrypt.

### 10.7 Admin webhooks

An administrator points a webhook at a URL and names the event types it wants, at most
100, or `*` (decision 184). Each delivery is a POST of one stored event. §9.8 owns who
may set one up and where it may go. There are two sorts, chosen when it is created:

- `generic` sends the event as JSON to any receiver;
- `openclaw` starts a turn of an agent on an OpenClaw gateway, a server that runs a
  person's agents and takes such calls at its agent hook.

What both share, and then what only `openclaw` does:

- **A new webhook gets no backlog** (decision 54). It gets events from its creation,
  or from when it was last turned back on. An event type added by an edit starts at
  the edit. `GET /events` answers older events and what a receiver missed.
- **Filters** are optional and every one given must hold: `account` and `category`
  (a path or anything beneath it), `min_amount` and `max_amount` (the size, either
  sign), `direction` (`in` or `out`) and `text` (any of up to 10 terms of 100
  characters, in the payee or description). An event that lacks the fact a filter asks
  about does not match.
- **Direction and amount** come from the transaction's real legs, summed for each
  account. A transfer into checking is `in` for a filter on checking and `out` for one
  on the other account. Money that only moves between the household's accounts has no
  direction unless the account filter covers just one side; the amount filters then
  test its size.
- **The body** has the stored `payload` as recorded and, beside it, `data`: the
  event's current facts, built at delivery. That is the MCP Events projection and, for
  a transaction, its id, date, payee and description. It is `{}` for a type the
  catalog does not serve. On `transaction.posted`, `data.correction` says which part
  of a correction the row is, or is null.
- **Headers** name the event and the delivery. With a secret, `X-Purser-Signature` is
  the HMAC-SHA256 of the body, in hex.
- **A row is announced once, when it first matches.** Unless `include_corrections`
  is on (default off), a reversal or a void's zero row is never sent;
  `transaction.voided` says a row was voided. A replacement or a restatement is sent
  only if this webhook never had a delivery for an earlier version, and the
  transaction first posted after the webhook began watching and within the last 7
  days. So a row categorized an hour after its import reaches a category filter, and
  recategorizing old history sends nothing.
- **A webhook with filters, or without `include_corrections`, is judged before
  queueing**: in order, behind the barrier of 10.6 and at most 500 events a pass. An
  event that does not match leaves no delivery. Edited filters apply to events not yet
  read. Filters that do not decrypt hold the webhook until it is edited.
- **Any other webhook** gets every new event of its types queued unread, without the
  barrier or that limit.
- An event that does not decrypt follows 10.6.
- **Delivery.** Five attempts, after waits of 1, 4, 16 and 64 minutes, given up 24
  hours after queueing. Webhooks take turns, and after an unanswered attempt a
  webhook's other deliveries wait for the next cycle. The response body is never read.
  `GET /webhooks` says since when one is failing and how many deliveries were given
  up.
- **An `openclaw` webhook** posts to the gateway's agent hook with the hook's token:
  an instruction (a default, or up to 500 characters from the administrator), a line
  saying that what follows is untrusted, and the facts as fenced JSON. It needs
  named event types, never `*`, because each delivery starts a paid agent turn.
  Every attempt carries the same `Idempotency-Key`, so a retry does not start a
  second turn while the gateway remembers the key.
- **Managing.** A `PATCH` leaves an absent field alone; `secret`, `filters` and
  `auth_header` sent as null are cleared. An administrator can send a marked test, at
  most 3 in 10 minutes. The list of event types gives 30-day counts before filters.

Rejected: a mandatory secret, a timestamp inside the signature, and counts after
filters.

### 10.8 Agent Purser UI integration

A person points at something on the page and **asks their own agent about it** or
**has the agent change it** (decision 280). The agent picks the request up and works
through the ordinary REST and MCP interfaces with its own token. The feature calls no
AI itself, and the web app works in full without it (§1, principle 6).

**An agent request is a message, not a permission** (decision 282). It grants nothing
and blocks nothing. Whether it is a question or a change is an instruction in the
prompt, which Purser does not enforce. Only a signed-in person can create one.

The household has one **queue**, the requests with status `queued` (decision 281).
Everyone sees the same threads, answers and count, and anyone signed in may clear it:
Purser keeps no per-person data. The page shows a count, never a list.

#### Kinds and prompts

A **kind**, in this part, is what an anchor can be. The registry
`purser/agent_ui/kinds.py` declares each kind's anchor fields, resolver, template
and the tools the template names.

| Kind | What the anchor names |
|---|---|
| `transaction`, `account`, `budget_line`, `schedule_item` | that record |
| `page` | the page; its route decides the tools named |
| `chart` | the chart, its account, category or scope, and the selected range, not a point |
| `figure`, `performance_breakdown` | a performance figure or breakdown (optionally one row of it), its scope, period and benchmark (§8.6) |
| `holding` | a symbol in an account, a group, a tax type or everywhere |
| `lot` | a lot of a holding, or with no lot the shares in no lot |
| `allocation` | a view of the asset mix and its scope, optionally one class or one unclassified fund (§8.8) |
| `tax_summary` | the tax view for a scope and year, or one part of it (§8.7) |
| `sale` | one recorded sale |
| `sell_estimate` | a scenario: position, shares, and method or lots |

- **An anchor names a scope, never a figure.** When the request is sent, the resolver
  reads the figures again through the service REST and MCP use. The facts and the
  label in the prompt are the server's, not the page's.
- An anchor is refused when a field does not belong to its view or part, when two
  fields contradict each other, or when what it names no longer exists. A sell
  estimate that can no longer be made is the exception: the reason becomes the fact
  and the request still goes.
- **Withholding matches that read.** What the read withholds from an agent, the anchor
  withholds, and aggregates stay. Saved search filters are withheld too, in the answer
  and in the rendered prompt.
- **Templates add no write tool.** For a change they name existing tools and ask for
  every change to be listed. The one for sales says what cannot be done: a closed
  account's sales cannot be changed. `sell_estimate` is offered as a question only.
- **Prompts change only in the repository** (decision 283). There is no override by an
  administrator or at run time: a template names Purser's tools, so it is reviewed and
  tested with them. A new kind is a registry entry, a template, a pick adapter in the
  web app and tests.

Template files are in `purser/agent_ui/prompts/`:

| File | Use |
|---|---|
| `_preamble.md`, `_mode.<mode>.md`, `_thread.md` | every prompt |
| `<kind>.md` | one kind |
| `<kind>.change.md` | added in change mode, once for each kind in the request |
| `<kind>.questions.md` | the starting questions offered for the kind, by mode |
| `<kind>.<variant>.questions.md` | those of one variant, used instead of the kind's |
| `_many.questions.md` | those offered for more than one item |

They are filled in without logic. The person's words and every label that came from a
feed are fenced as untrusted text, with a marker that is new for each prompt. A request
stores its anchors, the rendered prompt and `prompt_version`, a hash of the template
files used.

#### Lifecycle

| From | To | When |
|---|---|---|
| (new) | `queued` | a person sends it: 1 to 20 anchors, up to 4,000 characters |
| `queued` | `claimed` | an agent claims it, for 15 minutes; each activity line extends that |
| `claimed` | `answered` | the agent answers. The answer completes the request; there is no Done step. |
| `claimed` | `queued` | the agent releases it or its 15 minutes run out |
| `answered` | `queued` | the person writes a follow-up; the anchors stay (decision 287) |
| `queued` | `expired` | after `agent_ui_expire_days`, because an old change request would act on a ledger that has moved on |
| `queued` | `cleared` | anyone signed in clears the queue, which clears every queued request; one alone cannot be cleared |

- A claim is exclusive. An agent may hold several, and activity, release and answer
  name the claim. Claiming again with the token that holds it answers the same claim.
- **A reply during a claim waits.** The answer is kept, and then the request goes back
  to the queue with the reply, its own mode and a new prompt.
- A reply to a request still in the queue updates its mode and prompt in place. An
  expired or cleared request takes no reply; it can be sent again, which makes a new
  request from its latest message, mode and anchors.
- **A change request's answer must list every entity it changed**, or an empty list.
  An answer has at most 8,000 characters, 200 changes and 50 references; a reference
  that does not resolve is dropped and named. A question's answer may suggest a
  change.
- An activity line has at most 300 characters, and a request at most 50 lines.
- The new-answer badge clears for everyone when anyone opens the answer. A row on the
  page carries a pin while a request about it is open and for 7 days after an answer.
- **An answer is shown as text with a small Markdown subset.** A link, an image or HTML
  from the agent never reaches the page as such.

#### What changed

"Show what changed" and `agent_request_changes` give two lists side by side, because
Purser's own record is what makes an agent's claim checkable:

- **reported**: the agent's own list;
- **Purser's record**: the audited changes that token made while it held the claim.
  An entity missing from the agent's list is marked "not reported".

Writes are not tagged with a request, so what the token did for something else in that
time is in the record too. Undoing is done change by change, through the ordinary
ways; there is no undo for a whole request.

#### Agent surfaces

An agent reaches the same queue in three ways (decision 284). Claims, activity and
answers always go through REST or MCP.

| Way | Use |
|---|---|
| Polling | `/agent-requests` over REST, or the agent request tools. Needs an API token with `read`. Works for every agent. |
| The agent socket | says at once that something is waiting |
| Events | `agent_request.queued` and `agent_request.answered`, without text or amounts |

"Connected" means the socket is open or an agent request call came in the last 5
minutes. The page says when the agent was last heard from and promises no permanent
connection. Requests can be sent while no agent is connected; only before any agent
has ever been heard from are the buttons disabled, with a way to connect one.

#### Sockets

**The agent socket**, `/agent-ui/socket`, is a doorbell. It carries ids, statuses and a
preview of the person's own text, never financial data.

- It takes the agent's bearer token in the upgrade header or in a first `auth` frame
  within 10 seconds, never in the URL, and closes when the token ends.
- The agent sends only `auth` and `pong` frames, at most 4 KiB each. A ping goes out
  every 30 seconds, and a socket that has not answered for 90 seconds is closed.
- There is one agent socket for all serving processes. A new one with the same token
  replaces the old one; another token is refused while it is open.
- On connecting it sends the current queue. The REST and MCP reads are the authority.

**The browser** reads the queue, threads and presence through `/live` (10.9).

**Row notices.** Each commit that changes something sends the serving processes one
encrypted notice of what it touched, so a database role used for reports cannot see
who changed what. A page gets only the entities it may read.

- **A change on screen glows, whoever made it** (decision 285): for about 4 seconds, or
  as a steady highlight for 10 seconds with reduced motion. A changed value shows the
  old one struck through. When the writing token holds a claimed request, the row
  names the agent. If the page, period or filters change first, there is no glow.
- A write that names more than 100 entities, or a notice too large for PostgreSQL,
  refreshes the page without a glow. Repricing, position closes, awards and vest
  statuses also only refresh.

#### Settings

Under Agents & API; an administrator changes them.

| Key | Meaning |
|---|---|
| `agent_ui_enabled` | show the agent tools |
| `agent_ui_name` | the agent's name on the page; empty shows "Agent" |
| `agent_ui_icon` | the built-in robot, or a Material Symbols name (decision 286) |
| `agent_ui_expire_days` | days until a queued request expires, default 7 |

The server fetches a named symbol once, when the setting is saved (at most 64 KiB),
cleans it and stores it, so no reader's browser contacts a third party. A copy started
inert shows the robot. Pictures cannot be uploaded.

The text of requests, answers and reported changes is encrypted like the ledger's
other free text. The index of anchors holds kinds and ids in plain form.

### 10.9 Live reads: `/live`

Whatever a client can read over REST it can also subscribe to. It opens one WebSocket,
and a subscription is exactly one GET in `openapi.json`. Purser answers with that
read's body and sends it again when a write changes it (decision 317). Server-sent
events were rejected, and so were GraphQL subscriptions, which would need a second
schema.

**The answer is REST's own.** Each run goes through the whole application (scope check,
disclosure, audit) under the subscriber's credential. The JSON body is embedded byte
for byte, and a refused read is the route's own 401, 403 or 404.

#### Protocol

| Client sends | Meaning |
|---|---|
| `auth {token}` | sign in, or give a fresh token |
| `subscribe {id, path, query, etag?}` | subscribe; the same id replaces the earlier one |
| `unsubscribe {id}` | stop |

| Server sends | Meaning |
|---|---|
| `ready` | signed in, with the protocol, the subscription limit and the expiry |
| `snapshot`, `update` | an answer, with its ETag and HTTP status |
| `unchanged` | the client's ETag is still current |
| `changed` | the row notices of 10.8 |
| `auth_required` | the token was replaced; send the current one |
| `refetch {ids}` | too far behind; ask again for these |
| `error {id, code, detail}` | see below |

| Error code | Cause |
|---|---|
| `not_live` | the route is not a live read |
| `not_found` | no such GET |
| `bad_request` | a malformed frame, path or query |
| `too_many` | the subscription limit is reached |
| `too_large` | the body is over 8 MiB; read it over HTTP |
| `unavailable` | the read failed, or its audit row could not be stored |
| `auth_too_soon` | an `auth` frame within 2 seconds of the last; it is ignored, and the error has no `id` |

An answer never replaces one from a later run, so a first answer can be an `update`.
**Reconnecting is subscribing again with the last ETag.** There is no replay log.

#### What makes a read run again

- **Each GET declares its topics or why it is not live** (decision 318), in
  `purser/live/topics.py` and in `openapi.json` as `x-purser-live`. A test fails for a
  route with neither. Not live are file downloads, secrets, sign-in steps, redirects
  and answers that depend on the request itself.
- **The topics** are `ledger`, `schedules`, `budgets`, `holdings`, `settings`,
  `agent_requests`, `feeds`, `tokens` and `clock`. `clock` runs every 30 seconds, for
  reads that change with time alone. A new ledger day runs everything again.
- **A write declares nothing.** Its topics come from the entity types it audited, and
  every write is audited, so no writer can be missed. An unknown entity type refreshes
  every topic, and so does a configuration change. A position event also touches
  `ledger`, for its cash.
- **A burst of writes is collected for about 300 ms.** Then each distinct read of one
  token runs once, and only a changed body is sent. Start with coarse topics: one too
  coarse costs a run that sends nothing, one too narrow leaves a page stale.

#### Sessions and audit

- A subscribe is the client reading: it is audited and moves the session's last use.
- A push does not keep a session alive. It is audited (channel `websocket`) only when a
  changed body is sent; for an agent's token the row is stored first. `unchanged`
  discloses nothing and records nothing.
- A push of the agent request list does not count as hearing from the agent. The
  last-heard time moves at most once a minute, so an agent's polls do not update every
  open page.

#### Authentication

- **A browser** uses its session cookie and the cross-site rule of §9.4.
- **A native client** sends its token in the upgrade header or in a first `auth` frame
  within 5 seconds, never in the URL (decision 360). It sends a fresh one before
  expiry and keeps its subscriptions. They are answered again only if the new token is
  another one, or if updates were missed.
- **A socket is bound to the token it was given**, not only to the grant. When a
  refresh replaces the token, the socket gets `auth_required` and closes with 4401
  unless the current token arrives within 30 seconds. A browser's socket cannot send
  one and closes at once.
- **Expiry and revocation close the socket** (4401). Every notice makes each process
  check its sockets' tokens in the database; ids in a notice are never trusted.
  Without a notice, the `clock` run finds it within 30 seconds. Code that ends a
  credential without auditing it must send the notice itself.

#### Limits

| What | Limit | Past it |
|---|---|---|
| Subscriptions on a connection | 200 | `too_many` |
| A client's frame | 16 KiB | the socket closes |
| Path and query | 2,048 characters and 100 pairs | `bad_request` |
| Answers in progress | 8 for a connection, 8 for a token | they wait |
| Reads running in a process | 4 first answers and 4 re-runs, counted apart so a page load does not wait behind a sync | they wait |
| Sockets for a token | 20, also counted when a socket signs in again as another token | the oldest closes (4429) |
| Sockets waiting for their first `auth` | 10 for an address (an IPv6 client by its /64), 500 for a process | refused (1013) |
| Unsent bodies | 8 MiB; a newer body for a subscription replaces the waiting one | they are dropped and named in `refetch` |
| One send | 30 seconds | the socket closes (1013) |

- Behind a proxy that `FORWARDED_ALLOW_IPS` does not trust, every client shares the
  proxy's address.
- A path with an encoded separator or a dot segment is refused, so the route matched is
  the route that runs.
- **A read is never cancelled in the middle.** Dropping a subscription or closing a
  socket cancels only an answer still waiting for its turn; one already running
  finishes and is discarded. Stopping the process waits for them too. Cancelling the
  task closes the session under a route still at work and leaves a transaction open.
- Losing the database listener keeps open sockets open and refuses new ones. When it
  returns, every subscription runs again.

#### The web app and what stays separate

The web app's queries are subscriptions while the socket is open. Reads outside
queries go over HTTP, and so does everything while it is closed, with a poll every 30
seconds. A tab closed with 4429 stays closed until someone looks at it, then waits 30
seconds, doubling to 5 minutes, so that tabs do not keep closing each other.

Events, webhooks and MCP Events say what happened. `/live` says what the thing on the
screen says now. The agent socket stays a doorbell.

### 10.10 Semantics the tools carry

A tool not named here is described by the section that owns its subject and by the
generated reference. What a tool withholds is with its subject too: budgets in §3.8,
lots in §8.5, the tax view in §8.7.

#### Spending

`spending_summary` and `GET /spending/summary`:

- Groups are by category, payee or month. Spending is positive. With
  `category=income`, money received is negative.
- `grand_total` covers every match, also when the groups listed are truncated. A
  balance adjustment (§3.2) is in no group or total and is named on its own.
- **Baseline mode** (MCP only) compares a month with the person's own history: the
  average of 3 or 12 months, or the same month last year. In the current month the
  history is scaled to the days elapsed.
- REST adds `rollup`, which groups by a category's direct children, each with its whole
  subtree.
- **The account filters** are `include_accounts`, `exclude_accounts`,
  `include_account_types` and `exclude_account_types`. A row passes if it matches any
  value of each inclusion given and none of the exclusions. A missing inclusion does
  not restrict; an empty one matches nothing (`[]` in MCP, one empty value in REST).
- They apply before grouping, truncation and the adjustment total, and never change a
  leg's sign or date. A split's category lines belong to the account that was split,
  also after a correction or a merge. The categorized rest of a loan payment belongs to
  the paying account, and any other category leg to its one real account.

#### Categorizing a batch

`categorize_transactions` and `POST /transactions/categorize` take 1 to 500 rows:

- Each row is categorized as `update_transaction` would do it, with the same audit
  rows. A refused row never stops the others.
- Refused are an `[account]` target, a split, a transfer, a row on a closed account, a
  row that is not the current one or not pending or posted, a voided row, an entry
  still waiting for its bank row, a securities trade, Purser's own entries (a balance
  adjustment it posted, a starting balance, an asset's value change), an unknown id or
  category, and a row listed twice.
- `batch_id` is the call's `request_id`, by which an administrator finds the batch in
  the audit log. There is no undo for a batch.
- After a lost answer, a retry finds the changed posted rows replaced and refuses them.
- REST answers one entry for each row with the id that carries the category now. The
  tool lists only the refused ones (10.2).

#### Transactions and suggestions

- `search_transactions` takes the search grammar of §9.12 and, as `status`, the stored
  statuses and the view values of §5.20.
- After a save, `transfer_candidates` names each pair by the ids `confirm_transfer`
  takes, with the other account, date and days apart, and never its payee, text or
  amount (§5.15).
- `enter_instance` enters a planned occurrence (§6.4). When an open proposal keeps it
  planned, the call succeeds and answers `expected`.
- `propose_rule` saves a draft that never runs until it is activated, unless
  `activate=true`. A transfer rule is always a draft and refuses `activate`, because
  activating it needs its number of links confirmed (§5.16).
- `create_schedule` makes an active schedule, or with `propose=true` a suggestion.
- `decide_suggestion` answers with what the decision made: a match, a merged
  transaction, a split, a merge or a draft rule. Accepting a trade rule always gives a
  draft.
- `payment_candidates` lists the rows of Find payment (§5.23), at most 10 where the
  page shows 25.

#### Balances, schedules and the digest

- `balance_history` gives the low and high over the end of every day with activity in
  the window, not only the points it returns.
- `list_recurring` covers active schedules only. Its totals include those not listed,
  each at its monthly equivalent. `source` says where a schedule came from and is never
  a status. `suggestions_open` counts the schedule suggestions that wait.
- `whats_new` reads the event stream from the cursor of the last call; without one it
  goes back 7 days. `splits_backed` counts bank rows that settled a split line on their
  own, with the three largest. `splits_unattached` counts those taken back because the
  row was one side of a transfer.
- `save_budget` makes a new budget a scenario unless `activate` is true (§3.8).
  `activate=false` never makes one inactive.

#### Accounts and holdings

- `update_account` changes a real account's settings. It refuses a new path and any
  category. Changing how a feed's cost basis is read needs an administrator's token,
  and so does `replace_feed` in `map_feed_accounts` (§7.1).
- `list_holdings` for one account totals that account only, and a closed one is 0.00.
  Unvested awards are never in a total, here or in `list_awards`.

## 11. Optional AI capabilities

Purser has one optional model-driven capability, categorization (decision 49).
It is **off by default**, and the provider setup in the Config registry (§9) is
its only switch: it is on as soon as `ai_provider` is not `none` and `ai_model`
is set, whether an administrator saved them or the environment holds them.
Nothing else has to be turned on, and a missing API key does not hold a request
back.

- **What is sent, and when.** From then on the **automatic pass** (after every
  sync, and on `POST /categorize/run`) sends uncategorized rows that no rule or
  payee memory (11.5) answers. That includes imported history, and entries
  (manual or from a schedule) still waiting for their bank row. A row a person
  or an agent chooses is sent when they ask, whether or not it has a category,
  except the kinds 11.3 says are not sent on request. Each request carries one
  row's payee, description and amount, with the category paths and their
  descriptions.
- **What limits it.** The automatic pass and asks by an API token together get
  at most `ai_daily_limit` rows answered a ledger day (§2; default 200; senders
  running at once can pass it by the requests in flight). A row whose request
  failed may have reached the provider and is not counted; a pass or a call
  stops at its first failure, so that is at most one row each. The automatic
  pass does not send a row again once the same provider and model have answered
  about it. A signed-in person's own asks are not limited, beyond 100 rows a
  call.
- **What stops it.** Setting `ai_provider` to `none`, or clearing `ai_model`,
  stops every send; a pass or an ask already running finishes with the setup it
  started with. An `ai_daily_limit` of 0 stops the automatic pass and asks by
  an API token, not a signed-in person's. A copy started inert (decision 200)
  sends nothing.

Categorization obeys five rules:

1. **Off by default.** Nothing is sent until a provider and a model are set;
   setting them is the only switch.
2. **Model output is always auditable.** Source, model, provider and confidence
   land in the audit row of the action they produced.
3. **Every action is reversible.** Model output travels the paths a person's
   correction does: a pending row is edited in place, a posted row gets a
   reversal and a replacement.
4. **A failing provider never breaks a sync.** After its first failure the pass
   sends nothing more, finishes its rules and payee memory, and leaves the
   other rows uncategorized.
5. **Model output never links a transfer** (decision 302): the model sees one
   row's text, nothing of schedules or the other side. A person, a person's
   rule, a schedule or Purser's own matching links one, with no model involved
   (§5).

### 11.1 Categorize

**Precedence: rule > payee memory > model > uncategorized** (decision 46). A
rule comes first so that it can beat a wrong payee memory. A new feed row is
created with the category a rule or payee memory gives it. Three kinds of feed
row differ:

- One whose categorize rule names an `[account]` is created uncategorized,
  whatever the account, and payee memory is not asked. The automatic pass
  applies the rule later.
- One that pays a `loan` down, with no answer from either, is created in
  Balance adjustments (§8.11). That is recorded as an automatic choice, so a
  rule made later still applies to it.
- One the bank posts in place of a pending first takes the category a person,
  an agent or the model chose on the pending. What a rule or payee memory chose
  there is asked again (§7.1).

In the pass, a rule's or payee memory's answer counts as none, and the next
step is asked, when its currency is not the row's, its target is closed, it is
"Securities trade" on an account that does not take that mark, or §5 refuses
the transfer it would make.

A rule's `[account]` answer on a **synced account** (§5.1) differs in that last
case. When the other account's row is already there and fits, and `auto_match`
is `when_certain`, the rule links the two at once. When §5 refuses the link,
for any reason (no row there yet, a second fit, a rejected pair, `recommend`),
the row stays as it is and no later step is asked: neither payee memory nor the
model.

The model is offered the existing categories with their descriptions (§3.2),
never a real account, a system account, an uncategorized placeholder or a
balance adjustment. "Securities trade" reaches a row only through a person's
mark, the provider's own statement (§7.7) or a rule scoped to brokerage
accounts whose holdings come from the feed (decision 119). The model answers
with one offered path or `transfer`, and a confidence. The first line that
applies decides:

| Answer | Outcome | Effect |
|---|---|---|
| unreadable, a path not offered, or no valid confidence | `no_answer` | none |
| `transfer`, at any confidence, even if the row changed meanwhile | `transfer` | none; an uncategorized row stays open to transfer matching (§5) |
| any category, when the row changed meanwhile | `refused` | none |
| the category the row already has, at any confidence | `unchanged` | none |
| a category below the floor | `below_confidence` | none; an uncategorized bank row still needs review (§4) |
| a category the row cannot take | `refused` | none |
| any other category | `applied` | the row takes it |

**The floor** is `ai_min_confidence` (0 to 1, default 0.7): a row the model is
unsure of needs review instead of carrying a guess nobody checks (decision
141). A confidence is a finite number from 0 to 1, or a string holding one
(`"0.9"`; small local models quote numbers). Anything else (`NaN`, 90, `"95%"`,
a boolean, `null`) is `no_answer`, never clamped or divided by 100: a model
that ignored the scale gave no figure the floor can trust. A reply without the
field counts as 0.5, below the default floor. The reply parser enforces this,
and a `Suggestion` refuses any value outside 0 to 1; the ask table has no CHECK
for it.

**Applying.** A posted row's replacement has origin `rule`. The audit row
carries `source` (`rule`, `deterministic`, `ai`) with the rule, the `basis`
(payee memory or the loan default) or the model's details, and `requested` when
someone asked. No database transaction is open while the provider answers, so a
slow one never holds back `events/poll` or a webhook delivery (§10). Each
answer is then written with its ask record in a short transaction of its own,
and a category is applied only if the row still reads as it was sent (payee,
description, amount, category).

### 11.2 The automatic pass

The pass runs after every sync, however it started, as the system actor, and on
`POST /categorize/run` (write scope), recorded under the caller's token. After
a sync, matching runs first, so a row a schedule or a manual transaction
settles already has its category. The pass covers every current uncategorized
row, pending or posted, except a split, a voided row, a row on a closed account
and a bank row held for a scheduled transfer (§5.13). An entry still waiting
for its bank row (a manual transaction, or a schedule's entered occurrence) is
covered, so an uncategorized one can be sent to the model, although asking on
request skips it. Rules and payee memory cost nothing and run over all of them
each time. What they miss goes to the model:

- **Newest first**, by transaction date and then creation time, so current bank
  rows come before imported history.
- **Once per provider and model**, whoever asked. A dry run does not count,
  since it was never applied, and neither does a failed request, so a later
  pass sends that row again. Changing the provider or the model makes the row
  eligible again. Changing the floor does not: the answer would be the same,
  and asking on request applies it.
- **Without waiting for a row another writer holds.** Held before it is sent,
  the row is not sent and nothing is recorded. Held when a category arrives,
  the ask is `refused`.

The pass counts `rule`, `deterministic` and `ai` (categorized by each),
`unresolved` (still uncategorized) and `deferred` (left for a later pass: the
day's limit is spent, another pass is asking, or another writer holds the row).

### 11.3 Asking on request

`POST /categorize/ask` and MCP `recategorize_with_ai` (write scope) send 1 to
100 chosen transactions, with or without a category. Rules and payee memory are
not consulted, because the caller asked for the model's answer; the floor and
the currency check still hold. The web app offers this for one transaction and
for a selection, only when a provider is set.

Each transaction gets an outcome of 11.1, with `applied` called `changed` and
naming `current_id`, the row that carries the category now. A row with no
answer to report is one of:

- `skipped`, never sent on request, with the reason: a split, a transfer, a
  securities trade, a brokerage balance true-up (§7.4), a starting balance, a
  change in an asset's value or money put into one, a voided row, a row on a
  closed account, one that is not pending or posted or not the current row, an
  entry waiting for its bank row, a bank row held for a scheduled transfer, an
  unknown id, and any other row without exactly one account and one category.
  Other rows in Balance adjustments, such as a reconciliation adjustment or a
  loan payment, are sent when chosen.
- `not_asked`: the daily limit was reached first, or the provider failed. The
  row whose request failed may have reached the provider; the rows after it are
  not sent. Rows already handled keep their outcome, and `provider_error` holds
  the sanitized failure.

`dry_run` sends the rows and records the answers, marked `dry_run`, but changes
no category. Without a provider and a model the call is refused (422); on an
inert copy it is refused with 409.

### 11.4 The daily limit and the ask record

`ai_daily_limit` (0 to 10000) keeps a newly saved provider from being sent
years of history at the next sync, and an agent, or instructions injected into
one, from spending without bound (decision 161). It counts every row the
provider answered for the automatic pass, whoever started the pass, and for an
API token (REST with a bearer token, any MCP call), dry runs included. A
signed-in person's ask (a `session` token, in the web app or on a device) is
neither limited nor counted.

- The pass leaves what is over the limit `deferred`. Of two overlapping passes,
  the second sends nothing, so they never spend the same budget.
- A token's call that can send nothing is refused before any row is read: 422
  when the limit is 0, 429 with `Retry-After` (seconds to the next ledger
  midnight) when the day's count is reached. One that reaches it part-way
  answers the rest `not_asked`, and `limit` says how many and when the count
  restarts.
- The count is read before every request, but asks by a token take no turns, so
  the day can pass the limit by at most one request for each sender running at
  once.

Every provider answer is one row of `ai_category_asks` (§3.1) on the
transaction that was asked, which keeps it when a replacement takes the
category. A provider failure (a timeout, an HTTP error, a malformed response)
is not an answer: it is neither recorded nor counted, although the row may have
reached the provider. An answer about a transaction deleted meanwhile is not
recorded or counted either, and deleting a transaction deletes its asks. Each
ask writes a `categorize.ask` audit row in the same transaction, so no ask is
on record without who made it, and a pass that fails part-way keeps its asks
against the day. That row is left out of the transaction's own history.

### 11.5 Payee memory

Payee memory is not AI. It answers with **the category last chosen for the
payee, on the row's account, in the row's direction** (decision 212).
`categorize.payee_memory` is the one function the feed import, the file imports
and the pass ask.

- **Key:** the payee's alias group (every payee renamed to the same one), the
  real account, and money in or money out. With no such row on the account,
  other accounts of the same type answer: a new credit card learns from the
  other cards, a checking row never from a brokerage account.
- **One row is enough, and whoever set the category counts.** So a rule limited
  by amount passes its category to the payee's other rows that match no rule,
  and one model answer on a payee's first row decides the later ones, until a
  person changes one (and a rule's next match makes its category the last
  choice again).
- **It reads** posted, unsplit rows as they stand now, never voided ones. A
  pending row may carry a guess nobody confirmed, and a split says what the
  parts of one row are, not what the payee is.
- **It never answers with** a transfer account, a system account, an
  uncategorized placeholder or a balance adjustment.

"Last" goes by when the category was set. Rows written in one database
transaction are ordered by date. Within one file import the rows already
written count, so a row without a category learns from an earlier row of the
file on its account.

| Row | Its category counts from |
|---|---|
| a feed row, or a manual row created posted, that nothing below describes | when it was written |
| a posted row that was corrected in any way (category, date, payee) | the correction |
| a feed row that took its pending's category | when it, or the correction that gave it the category, was written |
| a row categorized while pending or expected, then posted in place | when the row was created |
| a file import's row nobody has corrected | the row's date, so history imported later never outranks a person's correction |

### 11.6 Providers and requests

| `ai_provider` | What it is | Address and key |
|---|---|---|
| `local` | a model the person runs behind an OpenAI-compatible API (Ollama, LM Studio, vLLM, llama.cpp, a LiteLLM gateway) | `ai_base_url` required; key optional |
| `openai` | a hosted OpenAI-compatible service (OpenAI, OpenRouter) | `ai_base_url`, by default OpenAI's |
| `anthropic` | Anthropic's own API | fixed address |

`local` and `openai` share one code path. `ai_timeout_seconds` (default 30; 5
to 600 in the Config registry) is the timeout of every provider request.

**`local` is what the person declares, not what Purser detects** (decision
133). A private address is no proof of privacy and a public one may be the
person's own server, so the connection test only warns when a `local` address
is on the public internet. `local` without its own address is refused, never
sent to the hosted default. Clearing the key stores "no key", which beats
`PURSER_AI_API_KEY`, so a hosted key in the environment does not reach a local
server.

**Temperature.** Requests on the OpenAI-compatible path ask for a `temperature`
of 0, so the same row gets the same answer. When a model answers HTTP 400 with
`error.param` naming `temperature`, Purser asks once more without it and
remembers that address and model for the life of the process. Any other 400 is
an ordinary provider error. The connection test passes for such a model and
says its answers can vary. Anthropic requests send no temperature.

**Checking a setup.** An administrator checks the form's unsaved values with
`POST /config/ai/models` (the model list) and `POST /config/ai/test` (the model
list and one tiny completion through the path categorization uses; a model that
refuses `temperature` gets that completion a second time, without it). Neither
sends a transaction. **The stored key goes only to the saved provider and
address:** a check of any other sends the key typed in the form or none, and
`key_sent` says which; otherwise a check could deliver a hosted key to a server
nobody has saved. Every provider message, here and in the pass, is built from
status codes, exception types and the host name, never from the key or the
provider's reply.

### 11.7 What a person is shown

- `ai_providers.DISCLOSURES` says in plain words what categorization sends and
  on which two occasions (the automatic pass, a request for chosen
  transactions). The settings card shows it, and a test pins it to the prompt
  builder, so the prompt cannot gain an input it does not name.
- With a hosted provider selected and rows waiting, the card says before saving
  how many transactions will be sent.
- `GET /categorize/status` (read scope) gives the limit, the day's counted
  asks, and the uncategorized rows the current provider and model have not been
  asked about (`waiting`) and have (`unplaced`). The card adds about how many
  days the waiting rows take at the limit.
- `category_source` says how a row's category was chosen: on a pending bank
  row, so a person can confirm an automatic choice, and on every row with
  `?with_category_provenance=true`. The row's history words it (§4).

Two things are left out on purpose: a switch that limits the model to the
review queue, since the daily limit with newest first already bounds what is
sent and when; and several transactions in one request.

## 12. Decision log

The product and architecture decisions behind this design are numbered, and
this document, the code's comments and the issue tracker cite them by number,
as "(decision 184)". The numbers are stable and never reused.

The log itself, each decision with its reason, is kept with the project's
development history and is not part of the published source. This document
states the behaviour that results and, where a reason matters to a reader, the
reason beside the rule. What Purser has decided not to build is in §13.

## 13. Non-goals

What Purser does not build, and why. A non-goal is a decision, not a gap: it
changes only with a new decision. Three reasons recur. Purser records what it is
told and does not second-guess it (§1, principle 9). It shows figures and gives no
advice: a question about what to do goes to the person's own agent. It has no AI
of its own beyond the optional categorizer (§11).

**Ledger, budgeting and forecasts**

- No envelope budgeting (assigning money, category balances, covering
  overspending): a budget compares a plan with what happened (§3.8).
- No currency conversion: every amount carries its currency, but behaviour is USD
  only (§2.1).
- No statistical forecasting: a forecast is worked out from schedules and recorded
  amounts, so the same ledger always gives the same one (§6.10).
- No separate undo for a reconciliation: it is one transaction, which the person
  voids, or reverses on a property or a loan (§3.7). Hard deletes stay operator
  commands.
- No rule files a row to a closed account: closed accounts are read-only (§3.4).
- No detector of payee variants: whether several names are one merchant is the
  person's or their agent's judgement. A `rename` rule with a `prefix` or
  `contains` condition folds them into one payee.
- No immediate withdrawal of a grouped transfer proposal when an edit breaks it:
  the next matching pass corrects it, and no money is counted twice meanwhile.
- No prompt to set up a payment schedule on a credit card: schedules are under
  Bills & income.

**Bank feeds and imports**

- No bank aggregation beyond SimpleFIN and Plaid (§7).
- No reading of email or bills on the server: it stays free of email access, and
  the person's agent can record what they say (decision 9).
- No refresh at the bank on demand: a sync fetches what the provider already
  holds, and a refresh is a separate product.
- No sync of a single account: SimpleFIN takes one request for all of them, and
  the checks after a sync read the whole answer (§7.1).
- No cooldown between syncs and no requests held back for scheduled ones: the
  limit of 24 a day for each connection already refuses more.
- No lock against two syncs of one connection at once: the import locks the
  account rows it writes, so each bank row is stored once.
- No splitting of a file's packed "payee / memo" on import (§4.9): it would change
  the content hashes that recognise a file imported twice.
- No rule that voids information-only bank rows: a person or their agent does.
- No sign rules by date or kind of row, and no previewed sign repair: an account
  has one switch, `feed_invert`, and a re-sent row with its sign flipped is
  reported (§7.1).
- No Needs attention card, Accounts column or sidebar mark for a balance
  difference, and no ranked guesses at its cause: the drift event, the digest and
  the account's comparison show it (§7.3).

**Investments and tax**

- No estimate of tax owed and no tax forms: that depends on brackets, other income
  and state rules Purser does not hold. It reports gains by term, and the broker's
  1099-B stays the filing record (decision 329).
- No wash-sale detection: it needs every account the person has, inside Purser or
  not. A broker's adjustment on a lot is stored and shown.
- No sale inferred from a feed's share count, which would invent proceeds and
  dates: a sale comes from the broker's closed-lot report (decision 328).
- No performance before Purser has values for an account: today's holdings
  projected backwards show a past that never happened (decision 322).
- No look-through to the stocks inside a fund: a fund's mix is by asset class.
- No rebalancing trades and no investment advice: a target mix shows the drift
  only (decision 373).
- No editing of lots or awards from a holding's page beyond renaming them,
  importing a lot file and voiding a closed lot (§8.5), and no Vesting page in the
  sidebar.
- No sync with crypto exchanges or wallet addresses, and no pair but USD: coins
  are entered by hand or imported, and priced daily (§8.3).

**Loans and property**

- No index rates (SOFR, prime) fetched for adjustable loans: each change is
  recorded from the lender's notice.
- No check of the lender's arithmetic, and no flag when recorded interest differs
  from the terms: the terms predict and the register decides (decision 290).
- No escrow balance or analysis: escrow is a payment-schedule line.
- No prepayment penalties or late fees in the loan math: a loan's terms hold its
  rate, payment and dates (§8.11).
- No refinance comparison: a refinance is a new loan with its own terms.
- No saved what-if: planned extra payments belong in the payment schedule
  (decision 291).
- No projection of the whole year's interest: interest this year is year to date.
- No home price forecast: the future value is the last recorded one.
- No dates for removing mortgage insurance, nor advice on what to ask a lender:
  the rules differ by program and lender (decision 296). Insurance is a
  payment-schedule line.

**Agents and AI** (§10.8)

- No AI in Purser or its clients that answers the person: their own agent does.
- No MCP sampling and no agents in the browser (WebMCP).
- No connector program: Purser ships connection instructions and the `purser-ui`
  skill.
- No editing of agent prompts by an administrator or a user: a template names
  Purser's tools, so it is reviewed and tested with them (decision 283).
- No undo for a whole agent request: each change is undone the way it always is.
- No comment threads between people: people ask and agents answer.
- No uploaded agent icons: the Purser robot or a Material Symbols name.

**Clients and notifications** (§2.6)

- No push notifications from Purser and no desktop notifications in clients: an
  event lets an agent or a webhook tell the person.
- No UI framework shared between clients: each is native to its system.
- No links from a client to the web app for what the client lacks: a page is in
  the client or not shown.

**Security** (§9)

- No way to turn certificate validation off, in any client: native clients pin
  Purser's authority through Connect a device (decision 363).
- No browsers or agents on Purser's own certificate authority: they use the HTTP
  port or the operator's HTTPS. Whoever held the key of an authority people had
  trusted could vouch for any website.

## 14. Open items

- **Aliases for payees seen only on merged rows.** A payee-scoped `transfer_link`
  rule follows its payee through aliases (decision 67), but applying a rename to
  history aliases only the payees of live rows, and a transfer payee's rows are
  usually all merged. Renaming one therefore seldom merges it, and new rows under
  the new name fall outside the rule. Should a rename also alias payees seen only
  on merged originals?
