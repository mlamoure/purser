---
title: Balances
description: Why a balance is recorded rather than recomputed, the two methods that produce one, and why you should never derive a balance by summing rows.
---

A balance in Purser is **recorded, not recomputed**. Every surface that shows
one — the register's Balance column, the account headline, the REST endpoints,
the agent tools — reads a stored number rather than adding up transactions on
demand. This page explains what is stored, the two ways a balance is
produced, and the one rule that matters if you are an agent.

## The rule

**Never derive a balance by summing rows.**

Purser already knows the answer, and summing a page of transactions cannot
reproduce it: a page is a window, corrections supersede rows rather than
editing them, and voided rows still appear in history. Ask for the balance you
want instead.

## Running balances are stored per row

Purser keeps a running balance for every (account, transaction) pair where
that transaction has a posting on that account. The number is the account's
balance immediately after that transaction, accumulated in a fixed total order
so it never depends on how a query happened to sort.

That order is `(date, created_at, transaction_id)`, ascending for accumulation
and exactly reversed in the register. The transaction id is the final tiebreak
because every row imported in one database transaction can share the same date
and creation timestamp. Stored running balances and display order use the same
canonical key, so same-day balances stay stable.

It is derived data — rebuildable from postings at any time, never authoritative
over them — but it is maintained *transactionally*: the recompute happens
inside the same database transaction as the write that invalidated it. A reader
can never observe a stale register. A nightly job re-checks the whole store
against the postings and rebuilds if anything disagrees.

Two consequences worth knowing:

- A balance exists only for **chain-head** rows that are `pending` or `posted`.
  A voided row, a superseded correction, or an `expected` row has no running
  balance, and surfaces render it blank rather than repeating the previous row.
- The same transaction has a **different** running balance in each account it
  touches. A transfer has two. This is why a balance is only meaningful from a
  named account's perspective.

## The two methods

What a surface reports as an account's balance depends on the account type, and
the answer says which method produced it: `method` in MCP `account_balance` and
`balance_history` and in `GET /accounts/{id}/balance`, and `balance_method` on
the REST account rows. MCP `list_accounts` and `describe` carry
`balance_method` only on an account the holdings overlay values
(`postings+holdings`).

| Method | Applies to | What it means |
| --- | --- | --- |
| `postings` | checking, savings, cash, credit cards | The stored running balance alone. An account that starts from the bank's balance has its [starting balance](../../how-to/starting-balance/) as its first row: what it held before the first transaction the feed delivered. |
| `postings` | property (a hand-valued asset) | Its value is a ledger: a change in value is an entry against `equity.revaluation`, and reconciling sets the value on a date. See [Track a house or other asset](../../how-to/hand-valued-assets/). |
| `postings` | loan | Its balance is its register, like any account. A lender feed that reports only a balance adds a dated "Balance the lender reported" row whenever the lender's figure differs from the register on the day of the sync; a payment you enter counts; reconciling sets the balance on a date. See [Loans](#loans). |
| `postings+holdings` | brokerage | The latest holdings market value is **added to** the postings sum. Brokerage cash is real money the feed already reported, so it is not discarded. The holdings come from the feed's snapshots or, for an account whose holdings are [entered in Purser](../../how-to/manual-holdings/), from its positions priced at the newest close. |

When the holdings overlay produced the answer, `balance_as_of` names the date
of the snapshot used, and `postings_balance` carries the cash-only figure
alongside. Closed accounts always answer from postings: closing zeroes the
account, and a stale snapshot must not resurrect it.

Net worth uses these same rules, so an account page and `net_worth` agree.

### Investment account kind, group and tax type

Every brokerage account also says what kind of investment account it is
(`investment_kind`: `brokerage`, `stock_plan`, `traditional_ira`, `roth_ira`,
`401k` for a 401(k) or 403(b), `roth_401k`, `hsa`, `529` or `other`), the group
it is shown under (`investment_group`: `brokerage`, `retirement` or `other`)
and its tax type (`tax_treatment`: `taxable`, `tax_deferred` or `tax_free`).
Other accounts have none of the three.

| Kind | Group | Tax type |
| --- | --- | --- |
| `brokerage`, `stock_plan` | `brokerage` | `taxable` |
| `traditional_ira`, `401k` | `retirement` | `tax_deferred` |
| `roth_ira`, `roth_401k` | `retirement` | `tax_free` |
| `hsa`, `529` | `other` | `tax_free` |
| `other` | `other` | `taxable` |

Setting the kind fills the group and the tax type from this table unless the
same request sets them; set either on its own when the table does not fit (an
account outside the US, an HSA you keep as retirement money). A new brokerage
account is `brokerage` unless you say otherwise, and so is every brokerage
account that existed before these fields did. Set them with
`PATCH /accounts/{id}` (write scope), from the account page's **Account
options -> Kind and tax type**, or ask your agent (`update_account`);
`GET /accounts` and `list_accounts` show them, and the account page shows the
kind and tax type as badges under its name. The map form for a bank account
proposes the kind from the same words of the bank's name that propose the type
(see [Connect SimpleFIN](../../how-to/simplefin/#what-purser-proposes)).

They describe the account and group it on screen: when your investment
accounts sit in more than one group, the sidebar, the Accounts page and the
Overview list them under **Brokerage**, **Retirement** and **Other**, each with
its subtotal and its [favorites](../../explanation/api-first/#favorite-accounts)
first, and the **Investments** page groups them the same way. None of
them changes a balance, a holding's value or net worth.

## Two bases, deliberately different

There are two ways to ask "what is the balance", and they differ on
future-dated rows:

- **As of a date** — `GET /accounts/{id}/balance?as_of=`, MCP `account_balance`.
  Reads the stored running balance at that date and stops there. A row dated
  after `as_of` is not counted.
- **Right now** — the accounts list, the account headline, MCP
  `list_accounts`. Includes every `pending` and `posted` row regardless of
  date, because that is what your bank's "current balance" means.

Both apply the same overlay. The difference only shows up when the ledger
holds a future-dated row — a pending charge that has not settled, or a
scheduled entry you posted early. Forecasts start from the **right now** basis
for exactly this reason: a future-dated pending row must not vanish from a
projection.

## Balance over time

Because a running balance is stored per row, a balance history is a read
rather than a computation. `GET /accounts/{id}/balance/series?start=&end=`
returns one point per transaction that moved the account, each carrying the
balance after it, the delta, and the transaction id to drill into — plus the
`opening` balance carried into the window, so `opening` plus every `delta`
equals the last point.

The window defaults to the last 90 days. Points are oldest-first. Past 5000
points the response sets `truncated` rather than quietly dropping the tail.

This is the **postings history** for every account type, and its `method` is
always `postings`. A price move has no transaction, so it has no point here: a
brokerage account's `opening` and points are its cash. For what an account is worth over time, chart it.

### Charting a balance

To chart what an account is worth day by day, use
`GET /accounts/{id}/balance/history?range=1y`. Each point is the
account's reported end-of-day balance by the same two methods (a brokerage
account's cash plus its holdings), on dates sampled across
the window: daily for a year, weekly for five, at most `max_points` (default
400, up to 1000). `range` is one of `1m`, `3m`, `6m`, `ytd`, `1y`, `5y`,
`10y` or `all`, ending today; `start` and `end` override it. The window starts
no earlier than the account's first activity. `ranges` lists the windows the
account's history covers (a window is covered when the history begins before
its first day), and a window it does not cover answers as `all`: the Purser UI
offers only those. The response carries the change
over the window (`change`, and `change_pct` when the window does not open at
zero) and the `low` and `high`, all computed by the server. The account page
in the Purser UI draws the account's chart read (below), which is built on this
series.

The account type decides the method once for the whole window — an account
does not change how it is valued partway through. The close cutoff, though,
applies per date: history before a close keeps its overlay, and from the close
date onward the account reads from postings.

`low` and `high` rank every day with activity in the window, not only the
sampled points: a day with a transaction and, for a brokerage account, a day
with a holdings snapshot, plus the close date. Between those days the reported balance does not move, so a sparse
series cannot hide an extreme.

## Reconciled balances

Reconciling an account posts one adjustment for the difference between a
statement balance and the register on that date, and records it. It compares
against the same chain-head rows the running balance uses, on a basis you
choose: posted rows only, or posted plus pending. You can instead name the
transactions the statement includes, and it compares against the cleared
balance plus those. An account with no bank feed is compared with its whole
balance unless you name them. Nothing re-checks it
afterwards: a later write moves the balance like any other, and
voiding the adjustment undoes the reconciliation. Manual brokerage accounts
require `component: "cash"` and reconcile only cash, excluding securities and
unvested awards; share price changes never move cash. See
[Reconcile an account](../../how-to/reconcile-an-account/).

An adjustment corrects the record, so it keeps the balance right on its date
without counting as spending or income: it goes to the one
[balance-adjustments category](../../explanation/categories/#balance-adjustments),
which every spending report leaves out and shows on its own line.

## Loans

A loan is a ledger like any other account: its balance is its register, so a
payment you enter, an interest charge and the lender's own transactions all count, and
the balance on any date is what the register says on that date.

A mapped loan follows its lender: an entry you make is kept, and the next
sync on or after its date brings the balance back to the lender's figure,
with a dated row labelled **Balance the lender reported** for the
difference. Transactions the lender sends import as usual. This holds for a payment
entered on the paying account too (a split's loan line or a transfer),
whatever the lender sends to describe it: one transaction, several, or none.
Nothing on a loan waits for the lender's own transaction: the paying account's bank
transaction is the whole transfer, as for an account with no feed, and a split's
loan line counts as soon as it is made. A lender transaction equal to the payment
still joins it, in the same sync it arrives; the lender's other transactions stay
its own. A payment you enter on the loan itself, on one side only, works the
same way: it counts from its date, waits for no bank transaction and is never listed
as unmatched, and the lender's next balance is compared with a register that
has it. It stays pending and is never posted by hand, so that a lender transaction
equal to it can take its place. If you enter one the lender's balance already includes, both stay in
the register until the next sync brings the balance back. A transfer pays the whole amount to the loan, so the lender's
interest share ends up in the balance adjustment, never in spending: to
track interest, pay with a split, a loan line for the principal and an
interest line. If the lender posts a payment a few days after you
enter it, a sync in between brings the balance back to the lender's figure,
and the sync that brings the lender's transaction posts the opposite row: the two
cancel. The adjustment is a balance change outside spending and income.
A transaction the lender sends that pays the loan down (a payment, a principal-only
payment, or the principal, interest and escrow parts of one) repeats money
your paying account already records, so Purser files it in
[Balance adjustments](../../explanation/categories/#balance-adjustments): it
asks for no category and is never counted as income. A charge the lender
adds (interest, a fee, a draw on a line of credit) still arrives
uncategorized and asks. A category rule, or the category you chose before
for that payee on the loan, comes first. A refund or credit posted to a
loan (a rebate, a merchant refund on store financing) lands in Balance
adjustments too; recategorize it by hand when it is real income. On a
loan with a feed, these lender payments make up most of the Balance
adjustments line on the Spending page.

To state the balance yourself, reconcile the loan to the lender's figure, with
the amount owed as the statement prints it (positive), or record a change in
ledger sign (negative when the amount owed grew): see
[Reconcile an account](../../how-to/reconcile-an-account/). A wrong change is
undone by its reversal.

Loan terms predict the payoff, and the register decides the balance. The
Payoff chart starts at the balance dated today. A future-dated posting
takes effect in the projection on its ledger date. The account headline
continues to show the ordinary live balance. Pick a dedicated interest
category to track what you have paid. See
[Track a mortgage or loan](../../how-to/track-a-loan/).

## For agents

Ask `search_transactions` with an `account` and each row carries `balance` —
the same number the register shows, from that account's perspective. Without an
`account` there is no perspective, so there is no `balance` field at all; with a
category there is none either, since categories are virtual and hold no running
balances.

For a single point in time use `account_balance`. For a balance over time use
`balance_history(account, period)` — one call, not a loop over dates. For a
total across rows use `spending_summary`. In no case should you add up
`amount` fields yourself.

`balance_history` picks the density itself and tells you what it picked, so a
naive call cannot blow your context: `30d` is a true daily series, `90d` lands
on every third day, `1y` on every fourteenth. Its `series`, `current`, `low`
and `high` are the balance the account reports, by the `method` it names (a
brokerage account's cash plus its holdings). `low` and `high` are computed
over **every** day with activity in the window rather than the returned
points — a transaction, and a holdings snapshot for a brokerage account — so they stay true even when the series is
sparse: a low on the 19th is reported correctly by a series that never
contains the 19th. `movers` names the biggest movements. Full per-transaction
resolution is behind `series_uri`, which serves exactly the window the tool
summarized (for `all`, the whole history): up to 5000 points, oldest first,
with `truncated` set past that. It is the postings history, like
`/balance/series`: for a brokerage account it is the cash alone.

`low` and `high` are **end-of-day** balances: each day counts with the balance
it closed at, never with a value it passed through on the way. Purser orders
one day's rows by when they were recorded, not by when the bank processed them,
so that order never produces an extreme. A paycheck imported as a gross pay
line followed by its same-day tax and benefit deductions is not a high, and a
duplicate charge reversed the same day is not a low. The per-transaction points
behind `series_uri` still show those intra-day steps.

The three questions and their tools:

| Question | Tool |
| --- | --- |
| One account, over time | `balance_history(account, period)` |
| Everything, over time | `net_worth(period)` |
| One account, looking forward | `forecast_balance(account, days)` |

`net_worth(period="all")` starts at the ledger's earliest activity but at most
ten years back, and its `series_uri` serves that same window day by day.

### Charting net worth

`GET /networth/history?range=5y` is net worth for a chart, sampled like an
account's history: daily for a year, weekly for five, coarser beyond, at most
400 points, so `all` reaches the first day of history however many years the
ledger holds. `range` takes the same windows as an account's history; without
one the answer opens at `1y` when the history covers a year, otherwise at
`all`. `history_start` is the first day the ledger has anything (a transaction
or a holdings snapshot), `ranges` the windows that history covers, and a window
it does not cover answers as `all`. `change` and `change_pct` are computed by
the server. The **Net worth** card on the Overview draws the net worth chart
read (below), built on this series, and offers only the windows in `ranges`;
the one chosen is kept in the address (`?networth=10y`). For one point per day
use `GET /networth/series`, which spans at most ten years.

### Chart reads

Every chart in a Purser app reads one request that returns everything the
chart shows, already worked out by the server, so the web app, a native client
and your agent show the same figures:

- `GET /accounts/{id}/charts/balance?history=3m&forecast=30`: an account's
  history and forecast in one answer. `history` is a window (or `off` for the
  forecast alone) and `forecast` the days ahead. It returns the points (what
  is owed, on a card or loan), the lowest point or the most owed, Today, the
  minimum balance or credit limit, the days with scheduled transactions and
  each one's occurrences (payee, signed amount, and the transaction,
  schedule and slot that identify it, as Bills and Needs attention do), the
  first day the forecast goes below zero, below the minimum or over the limit,
  and the figures of the summary tiles.
- `GET /charts/net-worth?range=5y`: today's net worth, assets and liabilities
  with the window's points and change.
- `GET /charts/spending?start=2026-11-01&end=2026-11-30`: spending by
  top-level category with each category's share, the rest as one bar, income
  and what is left over; add `previous_start` and `previous_end` for the
  change from an earlier period, and `tag` for one tag's figures alone.
- `GET /budgets/{id}/charts/actual?period=2026-11`: budget against actual, a
  bar per top-level budget line. Bars whose categories share a name carry their
  parents' names (`Auto › Insurance`).

A percent change of 1,000% or more is left out (`change_pct` is null): from a
window that opens near zero it means nothing, and the amount says it alone.
The figures are the ones `/balance/history`, `/forecast`, `/networth/history`,
`/spending/summary` and the budget status report, so they always agree.


## Future value on the Overview

The Overview keeps current owned values prominent in the **Net worth** card
and its **Assets**. When unvested awards exist, the card adds an **Including
unvested** line for each; expand **Unvested stock** for valuation details.
With no unvested awards, the card shows only the current values. The future totals add the current
recorded value of unvested stock to owned value, assuming all captured awards
vest. These are gross amounts before tax withholding, using recorded stock
prices; they do not predict future prices or guaranteed proceeds.

Owned balances and the historical net-worth chart continue to count owned
assets. Unvested awards enter owned holdings only when a vest is recorded.
Closed accounts are excluded from the future view; hidden accounts count.

If remaining units or a usable price are missing, the Overview labels the valuation
incomplete and shows the known priced portion. Full future totals stay unknown.
Stale prices are identified, with the oldest price date shown. Awards in a
non-USD account require currency conversion and leave the total incomplete.

The read-only `GET /networth/potential` endpoint supplies this current snapshot.
All sums are calculated by Purser; no balances or awards change when it is read.
