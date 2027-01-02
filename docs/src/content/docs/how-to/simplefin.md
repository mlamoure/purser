---
title: Connect banks with SimpleFIN
description: Claim a SimpleFIN setup token, map feed accounts to the ledger, schedule syncs, backfill history, and scope each account with feed_start.
---

SimpleFIN Bridge is Purser's live feed path: an aggregator hands the Bridge your
bank data, and Purser fetches it on a schedule. Every payload is archived
verbatim to the append-only `raw_fetches` archive before anything touches the
ledger, and every imported row traces back to those bytes.

A row's identity is its content — account, date, amount and description —
never the bank's transaction id, which can change between fetches. Two
identical charges on one day (the same merchant, the same amount) are still two
rows: within one fetch, the second identical row is the second **occurrence**
of that content, an identity of its own. Every sync re-fetches the last seven
days so pending charges can settle, and that overlap adds nothing, because each
fetch numbers its identical rows from one again and lands on identities already
in the ledger.

## Connect

Get a **setup token** from your SimpleFIN Bridge account page. Paste it into
the setup wizard or go to **Settings -> Connections** and select **Connect**
after pasting it under **Add a SimpleFIN connection**. Setup tokens work once.
Paste them only into Purser, never into a chat. Purser exchanges the token
for an access URL and stores it encrypted. The wizard starts the first sync.
In Settings, select **Sync now** on the connection to see its accounts.

By default, the wizard and **Settings -> Connections** also list Plaid as
**Coming soon**. Choose SimpleFIN for a SimpleFIN Bridge token.

## Add a second connection for another person's accounts

One SimpleFIN connection can include several banks. If your partner's
accounts already appear under your connection, [map them there](#map-feed-accounts-to-ledger-accounts).
If your partner uses a separate SimpleFIN Bridge account, you can connect
both to the same Purser household. Keep the first connection in place.

1. Get a fresh setup token from your partner's SimpleFIN Bridge account.
2. As a Purser admin, open **Settings -> Connections**. Expand
   **Maintenance and schedule** at the bottom of the page.
3. Under **Add a SimpleFIN connection**, paste the token and select **Connect**.
4. Go back up to **SimpleFIN**. Select **Sync now** on the new connection.
   Check the banks and accounts it lists.
5. Select **Map** beside each account you want to add. Choose its existing
   Purser account or create a new one.

**If both connections show a joint account**, map it only once. Purser lists
the two copies separately, even if the first is already mapped. Select
**Ignore** beside the second copy. Creating a second Purser account for it
could count the same money twice.

Each connection has its own **Fetches today** count. Using all 24 fetches
in 24 hours on one connection leaves the other free to sync.
To [remove one connection](#remove-a-connection), check the accounts listed
under **Remove this SimpleFIN connection** before confirming. Those accounts
keep their history and become manual. The other connection keeps syncing.

## Map feed accounts to ledger accounts

Discovered feed accounts are not ledger accounts until you map them. The setup
wizard's map step covers the accounts found at setup; an account your bank adds
later shows as **not in Purser yet**, first under its bank, in **Settings -> Connections**.
Select **Map** beside it (admins only) and either create a new Purser account
(name, type and ledger path; cards and loans default under `liabilities.`) or
pick an existing open account in the same currency. Confirm the destination
and choose **Available history** or **Specific start date**. On an existing
account, Purser proposes the day after its last posted transaction or the
account's later start date. The date is inclusive. Choose an earlier day
to fill a gap when the provider still has the history. Check for overlaps
with entries already in the register.

Purser verifies the selected account with SimpleFIN before it saves the link.
An account with no activity or a zero balance can connect. If Purser says
**Unable to verify this account**, retry, choose another account or cancel.
Your prior link stays in place. Once the link is saved, previously fetched
transactions within the cutoff can import. **Start from the
bank's balance** (ticked for a new account) then adds one starting entry so
the account matches the balance the bank reports:
[Start an account from the bank's balance](../starting-balance/). Only mapped accounts
sync. Closing a ledger account unmaps it, and the feed account reappears as
unmapped — reopen and remap to resume.

### Manage one bank link

From the account, open **Account options → Account settings → Bank feed**.
**Connection** shows **Connected**, **Sync problem** or **Manual**, with the
provider, account and last successful update when available. **Resolve sync
problem** opens the next step. A bank account that stops appearing stays linked
until you replace or disconnect it. The notice in **Needs attention** opens
that account's Bank feed.

**Disconnect this account** stops updates for that account and keeps its
register, recorded balances and the other bank links. **Connect to a bank**
lets you select an available account. Under **Advanced**, **Change start date**
sets an inclusive cutoff for future imports. An earlier date can bring in
older transactions when SimpleFIN still has them. A later date can leave a
gap. Pending entries dated before the new start date may need manual review.

### What Purser proposes

SimpleFIN states an account's name, its bank, its currency, its balances and
(for investment accounts) its holdings. It does not state what kind of account
it is, and **after mapping the type can change only among checking, savings
and cash**. Purser
therefore proposes one and says what the proposal rests on:

| The feed shows | Proposed type |
| --- | --- |
| A word for the product in the name ("Savings", "Visa", "Mortgage") | That product |
| A cash product's name, and holdings as well | That product, marked unsure: say whether it is really an investment account |
| No such word, and holdings | Brokerage |
| No such word, and a debt with credit left | Credit card |
| No such word, and a debt with no transactions | Loan (marked unsure) |
| Nothing that says | Checking (marked unsure) |

Checking, savings and cash accounts work the same way in Purser, so a type
among those three can be corrected later: **Account options -> Account
type…** on the account's page, `PATCH /accounts/{id}` with `type`, or the
agent tool `update_account`. Only the account's icon changes; nothing in its
register does. A credit card, loan, property or brokerage account keeps the
type it was mapped with.

For a brokerage account it also proposes the investment kind, from the same
words of the name: "Roth" with "401k" or "403b" is `roth_401k`, "Roth" alone
`roth_ira`, "IRA" `traditional_ira`, "401k", "401(k)" or "403b" `401k`, and any
other brokerage account `brokerage`. The kind fills the account's group and
tax type, and it can be changed at any time (see
[investment account kind](../../explanation/balances/#investment-account-kind-group-and-tax-type)).

It also proposes a name (the bank's, without the masked account digits) and a
ledger path, both kept clear of accounts you already have, and it points out
an account that a second login at the same bank delivers again (a joint
account), which should be ignored rather than mapped twice. The map form
starts from this proposal; change anything before you confirm.

### Let your agent map them

An agent with a `read + write` token can do the mapping. `map_feed_accounts`
with no arguments answers the plan above for every account still waiting and
changes nothing. The agent shows you that plan, and after your answer applies
the lines you agreed to with your corrections, in one batch that lands whole
or not at all. It names each account by an opaque reference: the bank's
account ids, the masked digits and the balances are never shown to it. Over
REST the same call is `POST /connections/map-accounts`. A brokerage line also
carries `investment_kind`; send another on the line to change it.

```json
{
  "plan": [
    {
      "ref": "fa_k3v9q2m7x4tb",
      "institution": "Example Bank",
      "bank_name": "Everyday Checking",
      "action": "map",
      "name": "Everyday Checking",
      "type": "checking",
      "type_basis": "name",
      "confident": true,
      "path": "assets.everyday_checking",
      "starting_balance": true
    }
  ]
}
```

An agent can also map a bank account onto an existing account (`account` on
the line), but only one that takes no feed yet. If the account already takes
another bank account's feed, the line is refused and the answer names that
feed: mapping onto it would replace the feed, the other bank account would wait
to be mapped again, and the new bank's transactions would land in the account. Only an
admin can replace a feed: use the map form, which marks such accounts "replaces
its current feed", or send `"replace_feed": true` with an admin token. The
answer then names the feed it replaced, in the dry run too. The rows the
earlier bank account delivered stay in the account; if you ever repair the
account's bank transactions (`purge-feed-rows`, see the
[CLI reference](../../reference/cli/)), the purge will not delete them unless
you choose to, because a replay rebuilds only the current feed's transactions.

Mapping cannot be undone from the app. To remove an account that was mapped
with the wrong type, close it first (**Close…** under **Account options** in its register, or
`POST /accounts/{id}/close`; closing unmaps it), because `delete-account`
refuses an account attached to a feed. Then use the `delete-account` command
described in the [CLI reference](../../reference/cli/), and map the bank
account again.

Until you decide, the Overview lists each such account under **bank accounts
not in Purser yet**, with a link that opens its row.

### Ignore an account you do not want

Select **Ignore** instead of **Map** when the account should stay out of the
ledger. The usual case is a joint account that two bank logins can both see:
SimpleFIN delivers it once per login, and only one copy should be mapped. The
page says so when an unmapped account has the name of a mapped one. An ignored
account is listed last with **Track again**, is no longer reported as waiting
(in the app, or to agents as `not_connected`), and nothing about it is
imported or deleted. Mapping it later imports its fetched transactions as
usual.

For checking, savings, cash and card accounts, discovery also shows the
bank's `available_balance` when it differs from the balance: the cash you can
spend, or the credit left on a card.

Each discovered account names its bank login: `org` is the login's name and
`conn_id` its SimpleFIN id. Two logins at one bank (for example, two people who
share a joint account) show as two logins, each listing its own copy of the
shared account; map one of them. If two accounts in one fetch arrive with the
same id, both are flagged `ambiguous` and neither syncs until the bank sends
distinct ids.

## Read bank balances without administration

`GET /accounts/{id}`, `GET /accounts/{id}/balance` and MCP `account_balance`
include the same `bank_snapshot` with ordinary **read** scope. No connection
discovery or administrator identity is needed. The account detail and balance
surfaces include it; account lists stay compact. Reading it does not sync the
feed, record a reconciliation, learn a new basis or change financial data.
Normal read auditing still applies.

- `kind: latest` means the most recent archived sync report, even if the
  enclosing ledger balance was requested with a historical `as_of` date.
- `balance` is the bank-reported balance; `available_balance` is separate and
  retained even when equal to it. Available balance can mean remaining credit
  on a card, and is neither ledger cash nor simply balance minus pending items.
  `available_balance_status` distinguishes reported, missing and invalid values.
- Amounts are decimal strings in `currency`. Missing or invalid amounts are
  null, never zero. `source` identifies SimpleFIN without revealing bank numbers,
  external identifiers, credential URLs or other accounts in the payload.
- `balance_at` preserves a real source instant (epochs rendered in UTC; an ISO
  timestamp retains its offset). This does not identify the bank's local time
  zone. `balance_date` is the day of an instant in your household's time zone
  (the `timezone` setting), or the original date-only value. `time_precision` is `timestamp`, `date` or `unknown`; date-only values
  never acquire a midnight timestamp. `fetched_at` is the separate ingestion
  timestamp, not the time the bank measured its balance.
- `freshness` is `fresh`, `stale`, `future` or `unknown`. `age_days` compares
  `balance_date` with the ledger day; staleness uses `feed_stale_days`.
- `status` distinguishes disconnected/closed/disabled accounts, no snapshot,
  an account missing from the payload, ambiguous provider IDs and missing or
  invalid bank balances. Unknown values and comparisons stay null.

For cash, card and loan accounts, and brokerage accounts set up to compare
cash, `comparison` gives the Purser balance and online balance difference for
today. A loan is compared with the balance the lender reported, as a checking
account is with its bank's. Each sync moves a loan's register to the lender's
figure, so after a sync the difference is what you entered since; a loan has
no clearing marks. A feed that sends no currency is taken to be in
the account's currency; `currency` stays null. `ledger_cutoff: today` uses the household ledger day.
The response gives both ledger totals and the effective, learned and pinned
basis. `ledger_balance` follows that basis. `difference` is the Purser balance
minus the online balance, with pending activity included in the Purser balance.
`not_cleared_total` includes bank-pending rows when the bank uses the posted-only
basis. `unexplained_difference` is the difference less that total.

For any other brokerage account the broker's balance is the account's whole
value, so Purser values the account's holdings at the market values the same
fetch reported (`holdings_value`) and adds the register's cash
(`cash_balance`); that sum is the Purser balance it compares, shown as the
Purser balance at the bank's values. It can differ from the account's balance
elsewhere, which values the holdings at Purser's own prices. A price that
moved since the fetch makes no difference, so a difference means the cash or
the positions are wrong. Purser's own share counts are the ones valued, at
the fetch's price per share; a holding the fetch does not price (one it does
not list, or lists with no value or a value of zero) keeps Purser's own value. When the fetch lists no priced holdings while the account holds
some, `comparison_unavailable` is `no_holdings`; a holding with no value at
all gives `unpriced_holdings`.

Posted file-import history contributes to the Purser balance and has no
clearing mark or entry in **Not cleared**. If the online sync later supplies
the bank transaction for a side, that side shows the bank's clearing state.

The account page in the Purser UI links to **Not cleared** when the balances
differ and the not-cleared total is nonzero. **Difference** shows the full
gap when it differs from that total. The online balance shows the bank's
balance date, while the account header shows the provider and the last sync.
The comparison shows **not compared** when the online balance is stale. When a
usable bank balance is unavailable, `comparison_unavailable` gives the reason and
`register_balance` gives the account's ledger figures by themselves. A checking,
savings, cash or credit-card account with no bank feed has them too, for the
count of what is not cleared.
The existing sync alert uses its own comparison and emission policy.
`matches_either_basis` says whether the bank balance equals either of today's
ledger totals.

## Bank errors and connection status

Purser asks SimpleFIN for protocol version 2, which gives every error a
code and, where it applies, the bank login or account it concerns:

| Code | Meaning | What to do |
| --- | --- | --- |
| `con.auth` | A bank login needs attention | Log in to that bank again in SimpleFIN Bridge |
| `act.failed`, `act.missingdata` | One account's data could not be fetched completely | Usually clears on a later sync |
| `gen.auth` | SimpleFIN rejected Purser's access | Reconnect with a new setup token |
| `gen.api` | A note for developers, such as a request window longer than the Bridge recommends | Nothing |
| `con.access` | Purser's own: SimpleFIN Bridge refused Purser's access (HTTP 401, 402 or 403), so every sync fails; its Needs attention item has no institution | Renew Purser's access at SimpleFIN Bridge |

If SimpleFIN Bridge refuses Purser's own access (you revoked it at the Bridge,
or the Bridge subscription lapsed), every sync fails until you renew Purser's
access at SimpleFIN Bridge. **Needs attention -> Bank connections**,
`feed_status`, the Connections page and the digest's `feed` section say so,
and the warning clears by itself at the next sync that completes. No
`feed.auth_required` event fires for it; a webhook subscriber sees each
failed sync's `sync.failed` with `access_refused`. If the access was revoked
for good, connect again with a new setup token, map its accounts onto the
same Purser accounts, then [remove the old connection](#remove-a-connection).

A sync whose fetch carries a `con.*` or `act.*` error, or `gen.auth`, sets the
connection's status to `warning`; the next clean fetch sets it back to
`active`. A refusal of Purser's access (`con.access`) is no fetch at all: it
leaves the status at `error` until a sync completes. `GET /connections` lists the latest fetch's errors as `last_issues`
(`code`, `msg`, `conn_id`, `account_id`) beside the plain messages in
`last_errors`, and a sync result carries the same `issues`. A server that still
answers in version 1 sends messages without codes; they read as code `gen.`,
and any of them sets `warning`.

## Know when a bank stops updating

A bank can stop updating while every sync still succeeds: SimpleFIN keeps
returning the last balance it saw. After each sync Purser checks every bank
login and every mapped account and raises an event when a problem starts and
again when it clears:

- `feed.auth_required` — a bank login needs you to log in again;
- `feed.account_failed` — an account failed to download on two syncs in a row;
- `feed.stale` — an account's bank balance date is more than
  `feed_stale_days` old (default 4; set it with `PUT /config` or
  `PURSER_FEED_STALE_DAYS`);
- `feed.recovered` — one of these cleared.

The agent digest (`whats_new`) lists what is open in its `feed` section on
every call until it is fixed, so a daily brief keeps naming the bank. When a
bank needs a new login, log in again in SimpleFIN Bridge; the next sync clears
the problem.

## Recover what a bank outage missed

While a bank is stuck, every sync still succeeds, so each sync asks only for
the last few days. When the bank comes back it has the outage's transactions,
older than that window. Purser notices the account's balance date jump past
the window and, in the same sync, fetches that account again from the date it
froze (focused requests of at most 45 days each, reaching at most 90 days
back, the Bridge's limit). The
sync result and audit row report it as `gap_repair`. If the day's fetch budget
is spent or the request fails, the repair is kept and the next sync runs it.
When the outage began more than 90 days ago, `gap_repair.unreachable_before`
marks the date before which rows must be imported by hand
([QIF or CSV](../import-qif-csv/)).

For a gap the automatic repair did not see (for example one from before this
feature), re-fetch a range yourself:

```bash
curl -X POST "$PURSER_URL/connections/$CONNECTION_ID/refetch" \
  -H "Authorization: Bearer $PURSER_TOKEN" -H "Content-Type: application/json" \
  -d '{"start": "2026-08-10", "end": "2026-10-12", "accounts": ["assets.checking"]}'
```

`end` defaults to today, and the range may cover at most 90 days, both dates
included (fetched in
45-day pages, each one of the day's 24 fetches); `accounts`
are ledger paths and default to every mapped account. Agents use the MCP tool
`refetch_feed`. Rows already in the ledger are skipped, so a repeat run imports
nothing. Matching and categorization follow in the background after a refetch imports rows.

## Bank health in the app

**Settings -> Connections** shows the same picture for people. Each connection
opens with a summary in words (how many banks need a new login, how many
accounts are not in Purser yet or have stopped updating), then one list of
every bank login with its status (ok, needs login, error) and each
account it delivers with the Purser account it feeds (or "not in Purser yet"), its
bank balance date and age (stale ones flagged), and what the latest sync
carried. **Re-fetch a date range** runs the refetch described above for a range
and the accounts you pick on that connection. Leave the selection empty to
include all mapped accounts on that connection. **Stale after (days)** next to the sync schedule sets
`feed_stale_days`. After **Sync now**, a note says what an outage repair
recovered or why it was postponed.

## See every feed account (agents)

`GET /connections/inventory` (read scope) lists every account SimpleFIN
delivers, grouped by bank login, whether or not a ledger account takes it: the
login's error, and per account the ledger account it feeds (or none), how many
days old its bank balance is (`stale` past `feed_stale_days`), how many
holdings and transactions the latest sync carried, and any account error. It
answers "did my new account show up?" without admin rights. API tokens without
admin scope never see SimpleFIN ids, and the masked account numbers banks put
in names (`(1234)`, `*1234`) are removed. Agents use the MCP tool
`feed_status`: one line per bank login plus only the accounts that need
attention (`not_connected`, `stale Nd`, an error code). An ignored account is
not reported as `not_connected`.

## Sync now

A sync started by hand has the same outcome as a scheduled one. It answers
as soon as the new bank transactions are in. Then, without anyone asking, the
matching pass matches bills, paychecks and transfers to them, and
the categorization pass (rules, payee memory, then the configured model)
files them. On a ledger with years of history matching can take a minute,
so neither holds the page or the agent waiting. After a sync that brought
something new, the page reads its data again 30 seconds, 2 minutes and 5
minutes later, so matched bills and new categories appear without a
reload.

- **On an account page**, **Sync now** sits beside **Last synced** in the
  header of an open account a live connection feeds. It syncs the account's
  connection, every account the connection delivers, and a hint says which.
- **On the Accounts page and the Overview**, one **Sync now** syncs every live
  connection, with one request.
- **Under Settings -> Connections**, each connection's card keeps its own
  **Sync now**, its outage-repair note and its fetch count.
- While a sync runs the button reads **Syncing…**, for as long as the bank
  takes to answer and the new rows take to import.
- After a sync a line says what came in. On an account page it speaks of
  that account: "3 new transactions", or "No new transactions · Bank last
  reported Nov 16, 2026". A sync fetches what SimpleFIN already holds; it
  cannot make a bank report, so a second press usually finds nothing. On the
  Accounts page and the Overview the line counts every account and says how
  many connections synced ("4 new transactions · 2 connections synced"); a
  connection that failed is named with its provider's message, and the
  others still count. When the provider reported something with the sync (a
  bank that needs a new login, say), the line adds "SimpleFIN reported with
  the latest sync: see Connections".
- Once a connection's requests for the day are used, its **Sync now** is
  switched off and its hint says when the next request is available. On the
  Accounts page and the Overview that happens only once every connection
  has used its requests.

Members (read + write) may sync from every one of these places, as from
**Settings -> Connections**.

Through the API, `POST /connections/{id}/sync` syncs one connection and
`POST /connections/sync` syncs every connection that is not removed, one
after another (a failure of one never stops the rest), answering one entry
per connection. Each answer lists, for every account the connection feeds,
the new rows (`imported`) and when its bank last reported (`balance_date`).
`GET /connections` gives `next_fetch_at`, when a request is available again
once the day's limit is used, and `one_login`, whether the connection is one
bank login. Agents call `trigger_sync`, with `account` to sync the connection
that feeds one account. Every one of these answers once the import is done;
matching and categorization follow shortly after, so a bill the new rows pay
may still read as open in the answer itself.

## Sync schedule and the fetch budget

The schedule is a runtime setting (not an environment variable), on the
**Sync schedule** card under **Maintenance and schedule** in
**Settings -> Connections** (admin): **Once daily at…** a time you choose
(06:30 by default), **Every 12 hours**, **Every 6 hours** or **Every hour**. The interval presets land a run just before the
matching job. SimpleFIN
Bridge allows **24 fetches per day**; the hourly preset sits exactly at that
budget, and the per-connection guard fails soft beyond it. Each run starts
at a random point in the 10 minutes after its slot, as SimpleFIN asks apps to
spread their fetches. **Sync now** and `trigger_sync` share the same 24 a
day; beyond them a sync is refused with the same words until the oldest
request of the last 24 hours leaves the window. Agents should call
`trigger_sync` when the user wants fresh data, not on every question.

A sync whose time passes while the machine is asleep or Purser is stopped is
not lost: Purser runs it once when it wakes or starts, however many were
missed. A connection whose last attempt failed is not tried again at every
restart.

The daily time is a clock time in the household time zone (`PURSER_TIMEZONE`,
**Settings -> General**), stored as the hour and minute of `sync_schedule` in
`PUT /config`, and the scheduler reads it in that zone. It stays at the same
time on the clock when daylight saving starts or ends: 06:30 in New York is
06:30 in winter and in summer. On the night the clocks change, a time the
clocks skip runs an hour later and a time in the repeated hour runs twice.
Changing the household time zone keeps the clock time and moves the sync to
the new zone. The interval presets run on fixed UTC times.

Members (read + write) see each connection's summary, its banks and accounts,
**Sync now** (here, on the account pages, the Accounts page and the Overview)
and, under **Maintenance and schedule**, **Fetch older history** and
**Re-fetch a date range**. Bank balances, the comparison with Purser,
**Map** and **Ignore**, adding a connection and the schedule are admin-only.
The schedule, older history, re-fetching, the comparison basis and adding a
connection all sit under **Maintenance and schedule** at the foot of the page.

Every request asks for at most 45 days, the span SimpleFIN recommends: a first
sync (88 days) takes two requests, and a long backfill, an outage repair or a
refetch takes one request per 45 days. Each counts against the daily budget.

## Pending transactions

Banks report a charge as **pending** before it posts, and Purser imports it as a
`pending` row. Every sync re-checks each open pending on a checking, savings,
cash or credit card account against the bank, not only the last week's: the
fetch reaches back to the oldest such pending (and a week before it), up to
44 days (one request within the Bridge's recommended 45 days). Pendings on brokerage, loan and property (asset) accounts
never stretch the fetch: some investment feeds list every purchase as pending
indefinitely, and those accounts are valued by holdings or moved to the
reported balance anyway.
They are still resolved whenever the fetch covers their dates.

- A split on a pending row carries only when Purser links the posted row to it.
- When the bank posts it, the posted row replaces the pending, whether it
  arrives with a new description or date, with the very same ones, or with
  digits of its reference masked. The posted row keeps a category you or the AI
  gave the pending, ahead of your rules and payee memory. To keep the category a rule or payee memory suggested,
  open the pending row’s **More actions** menu and choose **Confirm category**.
  Editing the description leaves the suggestion open. A
  pending matched to a bill or to an entry you typed in is handled through
  that match instead.
- If you set a pending withdrawal or deposit to **Transfer** and choose the
  other account, an unambiguous posting for the same amount keeps that
  transfer. The bank's posted date and description appear in the register,
  and each account counts its side once. When the posted amount differs, several
  rows fit, or the posted row already has your category or a match, ask your
  agent for **what’s new**. A pending transfer needing review names its former
  destination. Check that account and the posted bank transaction before assigning the
  transfer. If another bank transaction already backs the transfer, Purser keeps it and
  imports the new bank transactions. Both can count in the register until you decide.
  **What's new** gives the bank account and the retained transfer ID. Compare
  the rows with your statements. To undo the link, reopen a closed account
  from its register if needed, then choose **Unlink transfer** on the transfer’s
  register row. This restores the original bank transactions for you to reconcile.
  A transfer you entered yourself can also receive its bank transaction.
- When a pending disappears, Purser first looks for its posted row: same
  account, same amount, dated within 7 days either way. A posted row for
  another amount (a tip added) is a new row, categorized as any new row is.
- A pending the bank dropped with no posted row is voided and emits a
  `pending.vanished` event. The `whats_new` digest counts these and lists the
  ones above its materiality threshold. A dropped refund is worth chasing. If
  the bank posts the same charge in a later sync, the posted row is imported and
  keeps the category, payee, split and memo you gave the pending. A bank that
  masks the reference of a row that already posted adds nothing: Purser counts
  each posted row once against the copies the bank lists.

A pending older than 44 days no longer widens the fetch and stays as it is
unless a backfill or refetch covers its date. Void it yourself if your bank no longer shows it.

### Re-described rows

A fetch that reaches back past the last week also brings older posted rows the
ledger already holds. Banks sometimes rewrite a posted row's description weeks
later (a merchant name gains a suffix, say), and because the description is part
of a row's identity, that copy would otherwise land as a second row. Purser
skips it as **re-described** when the account already has a posted row from an
earlier sync on the same date for the same amount, under a description the
bank no longer lists. Sync and backfill results count these as
`skipped_redescribed`. A
row that posted late with no such neighbour imports normally, and so does a
row a disappearing pending may have posted as.

### Duplicates the guards miss

Two identical rows in one fetch are kept as two rows: two equal charges on one
day are usually real. A copy the bank delivers again on another day, or with a
store number added to its description, is not caught by the re-described and
masked-reference checks either, because they need the same date. When you know
a row is such a copy, void it (see
[Void a duplicate or information-only row](../../how-to/review-new-transactions/#void-a-duplicate-or-information-only-row)).
The original keeps its place in the bank's identity, so no later sync,
backfill or refetch brings it back, and the account's drift clears.

## Backfill older history

The first sync reaches 88 days back. To page **older** history,
use **Fetch older history** under **Maintenance and schedule** in **Settings -> Connections** (or `POST /connections/{id}/backfill`,
write scope). Backfill walks backward in windows of at most 45 days (the
Bridge's recommended span), archiving each verbatim, and latches complete after
four consecutive empty windows (180 days with nothing). It never
moves the forward sync anchor, shares the daily fetch budget (reserving two
fetches for scheduled and manual syncs), and resumes from a saved cursor if
interrupted. A result may carry a `qif_overlap` warning when a backfilled range
meets manually imported rows; identical rows still dedup by content hash. You
can scope a backfill to specific accounts so onboarding one need not re-fetch
the rest.

## Remove a connection

An admin removes a connection under **Settings -> Connections -> Maintenance
and schedule -> Remove this SimpleFIN connection** (or `POST
/connections/{id}/remove` with `{"confirm": true}`, admin scope). It stops
syncing for good. Its accounts keep every transaction and starting balance and
become manual until you map them to another connection; the answer lists them.
What had cleared stays cleared, and until then you
[clear new transactions yourself](../../how-to/reconcile-an-account/#an-account-with-no-bank-feed).
Purser forgets the stored access but cannot revoke it: SimpleFIN Bridge has no
call for that, so revoke the access there if you want it stopped. A removed
connection leaves the inventory, `feed_status`, Needs attention and the
digest at once; **Settings -> Connections** keeps its card, marked removed,
with nothing left to map or sync. If a sync was fetching at the moment you
removed the connection, its card can come back with a warning: select
**Remove** again.

When you map the accounts again onto a new connection, Purser proposes
importing from the day after each account's last posted transaction (above).
Under a new connection the bank's account ids may differ, and a row's identity
includes that id, so a date you move earlier can bring rows in twice. A
pending transaction the old connection left open is replaced by its posted
copy when the bank posts it on or after that date. If the bank dates the
posted copy earlier, the copy is skipped and the pending stays pending
(Purser never voids as vanished a pending dated before an account's start
date): void it or match it by hand.

## Scope an account with feed_start

`accounts.feed_start` is a per-account date: the importer skips bank transactions dated
**strictly before** it, across sync, backfill, and map re-import alike. Set it
to partition an account's history cleanly — manual import owns everything before
the boundary, the feed owns everything on or after it. It is import-time only:
setting it never deletes rows already in the ledger, and skips are counted as
`skipped_before_feed_start`. Set it via `PATCH /accounts/{id}` (an explicit null
clears it), or with the mapping (`feed_start` on `POST /connections/{id}/map`
and on a `map_feed_accounts` line, which a write token may send; a line onto an
existing account that already has rows takes the later of its own
`feed_start` and the day after its last posted row unless it gives a date).
A pending dated before an account's `feed_start` is never voided as vanished
(it is not the feed's), though a posted copy the feed brings still replaces
it. The typical rollout is to set it at
the manual/feed boundary when you first map the account.

## Fix a sign-inverted feed with feed_invert

Some feeds deliver an account's transactions with the signs flipped:
deposits arrive as negative amounts (seen on some brokerage, HSA and
retirement accounts). The symptoms are an asset account whose balance trends
negative and transfers that never pair (both legs carry the same sign). On the
account's page, open **Account options → Account settings → Bank feed**,
choose **Reverse amounts** and save (admin; or set `feed_invert` with
`PATCH /accounts/{id}`) and the importer negates every feed amount for that account
from then on. The inversion happens after content hashing, so a row's
identity stays exactly what the bank sent: flipping the setting never
re-imports history, and rows already in the ledger are never rewritten.
Correct an existing wrong-signed row like any other row, or purge and replay
the account's bank transactions (see [the CLI](../../reference/cli/)).

The setting covers every row the account imports, so it fits a bank that
signs everything one way. It cannot say "flip contributions but not
dividends", or "flip from this month on".

### When a bank changes its sign convention

A bank can change how it signs an account's amounts partway through its
history, for some kinds of row or for all of them. When it does, it often
sends again, with the new sign, transactions Purser already has (the last
week of every sync overlaps the one before, and a backfill or refetch reaches
further). Purser recognises such a copy exactly: a posted transaction with
the same account, date, description and amount as a row it imported from an
earlier sync, with the opposite sign, while the bank no longer lists the
original on that date.

- A copy of a **posted** row is skipped, so the money is never counted twice.
  That includes a row Purser has since linked into a transfer or matched into
  a split: its money is still there, in the transfer or split, which the
  report then points to.
- A copy of a **pending** row imports as usual (the pending is then handled
  as any pending the bank stopped listing), so the only copy is never lost.
- A row that arrives **pending** is never treated as a copy: a pending is
  dated by when it was made, so a pending refund can fall on the date of the
  charge it refunds.

Both are counted in sync, backfill and replay results (`sign_changed`, and
`skipped_sign_changed` for the skipped copies), listed on the sync's audit
entry, and reported once per original row:

- **Needs attention** shows a **Bank sign changes** problem for the account:
  what the bank re-sent, each pair's date with what the bank sent before and
  now, and a link to the account's settings. **Acknowledge** clears it; it
  comes back only when the bank re-sends another row this way, never for the
  copies it already reported.
- A `feed.sign_changed` event (see [Events](../../reference/events-webhooks/)),
  and a `sign_changes` line in the agent's `whats_new` brief.

A purchase and a refund of one amount at one merchant on one day are not a
sign change: the bank still lists the purchase. Two such rows arriving in one
sync are not either. A pending the bank dropped is no evidence: a copy of
it imports as a new row. A row you voided (see
[Void a duplicate or information-only row](../../how-to/review-new-transactions/#void-a-duplicate-or-information-only-row))
is different: a posted row's flipped copy is that same line, so it is
skipped too and the card says it mirrors a voided row. A voided pending
never holds back what the bank later posts, so its flipped posted copy
imports, as an open pending's does, and the card says it mirrors a voided
row.

What to do: check the account's new transactions. If the bank now sends every
kind of row with the opposite sign, flip **The bank sends amounts with the
opposite sign** and correct the new rows that landed backwards (or purge and
replay the account's bank transactions since the change). If only some kinds of row
changed, correct those rows as they arrive; a setting scoped by row and date
is planned.

On a brokerage account whose holdings come from the feed, a backwards row
that is not a copy is also caught by the balance true-up (see
[Mark brokerage buys and sells](../brokerage-trades/)): when its adjustment is
exactly what rows imported with the wrong sign would leave, the adjustment
still posts, and its `account.balance_adjusted` event names those rows in
`suspect_sign`, which `whats_new` lists as `suspect_true_ups`.

## Loan balances follow the lender

A loan or mortgage feed often reports a balance but few or no transactions.
A `loan` account is a ledger like any other: its balance is its register.
The loan follows its lender: an entry you make is kept, and the next sync
on or after its date brings the balance back to the lender's figure. When
the lender's balance differs from the register on the sync's day, Purser
posts one row labelled **Balance the lender reported** for the difference.
Transactions the feed delivers import as usual. A payment entered on the paying
account (a split's loan line or a transfer) is part of the register like
any entry, so the balance lands on the lender's figure whatever transactions the
lender uses for it, including none. A lender transaction that pays the loan down is
filed in
[Balance adjustments](../../explanation/categories/#balance-adjustments),
so it is never counted as income; a fee or interest charge still asks for
a category.
A loan is never part of the balance-drift check.
See [Loans](../../explanation/balances/#loans).

An account mapped as `property` is a ledger instead: when its reported
balance differs from its balance on the sync's day, Purser posts a value
change for the difference (see
[Track a house or other asset](../hand-valued-assets/#an-asset-with-a-bank-feed)).

## Brokerage balances add holdings to cash

A brokerage feed reports cash transactions and a **holdings** snapshot side by
side. Purser stores each as what it is — cash movements become ordinary
postings, holdings become rows in `holdings_snapshots` — and every balance
surface reports the two **added together**: the postings sum plus the market
value of the latest holdings snapshot at or before the date you asked about
(`balance_method: "postings+holdings"`, with `balance_as_of` naming the
snapshot date). The cash-only figure rides along as `postings_balance`.

A market value *adds* to the postings sum: a brokerage account's cash is real
money the feed already told you about, so dropping it would understate the
account.

An account with no snapshot yet reports the postings sum alone, and a closed
account keeps its postings answer so a stale snapshot cannot resurrect it.
Net worth uses the same rule, so the account page and `net_worth` agree here
too. See [Balances](../../explanation/balances/) for both methods and the two
bases they are applied to.

### Cost basis from the feed

A feed holding can carry a cost basis, and Purser stores it as the holding's
**total** basis, which the holdings table and `list_holdings` use for gains:

1. With no `cost_basis`, the basis is the shares times the purchase price per
   share (`purchase_price`) when the feed sends both, else unknown. Under
   **Leave unknown** (below) it is unknown too.
2. A `cost_basis` that matches the shares times the purchase price, allowing
   for the price and the total each being rounded to the cent, is the total
   and is kept as sent.
3. Otherwise, a `cost_basis` equal to the purchase price is read as per share
   and multiplied by the shares.
4. Otherwise the account's **Cost basis** setting says what
   `cost_basis` is: **Total for all shares** (the default, SimpleFIN's
   convention), **Per share** (multiplied by the shares) or **Leave unknown**
   (the basis is unknown, so the line shows no gain and the totals leave it
   out; a purchase price sent without a cost basis is not used either). A purchase price that is not the average cost (the price of the last
   buy, say) therefore never replaces the total the feed sent.

Institutions differ: some send the cost per share where SimpleFIN expects the
total, which shows as a basis far below the value and a gain near 100% on
every line. Change the setting under **Account options → Account settings → Bank feed** on the account's page (admin; or `feed_cost_basis` with
`PATCH /accounts/{id}`, or `update_account` with an admin token). It applies
from the next sync; to re-read the holdings already synced, run
[`purser admin rederive-feed-basis`](../../reference/cli/#purser-admin-rederive-feed-basis)
on the host.

### When the feed sends no holdings

Some brokerage feeds deliver the account's cash but no holdings at all. Switch
such an account's **holdings source** to `manual` (admin,
`PATCH /accounts/{id}` with `{"holdings_source": "manual"}`) and enter its
positions in Purser: the feed keeps importing the cash, stops recording holdings
for that account (`holdings_skipped_manual` in the sync result), and the
positions you record are priced daily and added to the balance the same way.
See [Enter holdings in Purser](../../how-to/manual-holdings/).

## Watch accounts converge

**Settings -> Connections** shows an admin, per account, the bank's balance and
its date and a **Compared with Purser** column (matches, or how far off), from
`GET /connections/{id}/discovered`, recomputed live from the latest archived
payload. **How balances are compared**, under **Maintenance and schedule**,
lists both balances and the `drift` side by side. It is the convergence meter while you
onboard or backfill — expect drift to shrink toward zero as history fills in.
After every successful sync, Purser checks for remaining drift after accounting
for entries in **Not cleared**. That drift can emit a `balance.drift` event.
It is a **warning only**: it never fails a sync,
never adjusts the ledger, and never writes financial rows. See
[Events and webhooks](../../reference/events-webhooks/) for the event, and
[`whats_new`](../../reference/mcp-tools/) for the agent-facing digest. When the
drift is real and you have the statement balance,
[reconcile the account](../../how-to/reconcile-an-account/).

Banks differ on whether the balance they report counts pending charges, so
the drift is measured on the basis each account's bank uses, reported as
`drift_basis` and shown next to the drift: `posted_only` when the bank leaves
pendings out, `pending_inclusive` otherwise. Purser learns the basis per
account from its recent syncs (the one whose drift held steady wins), so a
standing gap at a bank that leaves pendings out stays one number while charges
come and go instead of moving with every pending. The same basis rides on the
`balance.drift` event (`mode`) and on each `whats_new` drift line (`basis`).
An account's first syncs have nothing to learn from yet, so the smaller of the
two drifts decides until its history tells them apart. The ledger balance
column always includes pendings.

An entered scheduled transfer counts on both accounts. Each feed clears its
own side when its bank transaction joins the transfer. The bank's balance calculation
uses its own receipt date, and the register keeps the transaction date.

A brokerage account's feed balance is usually its total value, so brokerage
accounts are left out of the check. The exception is a cash sweep whose
positions are entered in Purser: an admin can say its feed balance is its cash
(`PATCH /accounts/{id}` with `{"feed_balance_is_cash": true}`, or **Feed
balance is cash** under **Account options -> Holdings…** on the account page),
and the account is then checked like a
checking account. See
[Enter holdings in Purser](../../how-to/manual-holdings/#check-a-cash-sweeps-balance).

## Pin an account's drift basis

When an account's history is short or misleading, pin its basis by hand: the
**Basis** select under **Maintenance and schedule -> How balances are compared** offers **Auto** (showing the basis
Purser learned) and the two pins. Over the API, an admin sends
`PATCH /accounts/{id}` with `{"drift_basis_override": "posted_only"}` or
`"pending_inclusive"`; `null` clears the pin and absent leaves it alone. Only
checking, savings, cash and credit-card accounts, and a brokerage account
whose holdings are entered in Purser and whose `feed_balance_is_cash` is on,
take a pin (the drift check
runs on nothing else), and the change is audited.

A pinned basis wins over the learned one everywhere it is reported:
`GET /connections/{id}/discovered` sets `drift_basis_pinned` (and still shows
the learned pick as `drift_basis_learned`), the `balance.drift` event carries
`basis_pinned: true`, and the `whats_new` drift line carries `pinned: true`.
The pin chooses whether the bank's pending transactions explain part of the difference.
Purser keeps learning underneath the
pin, so clearing it brings back exactly the basis its history picks. Because
setting or clearing a pin changes the reported drift, it can open one new
`balance.drift` episode.
