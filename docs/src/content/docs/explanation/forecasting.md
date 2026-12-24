---
title: Forecasting
description: Why Purser forecasts deterministically from schedules and running balances, with no statistical models, and how shortfalls surface.
---

Purser's forecast answers "will this account dip below zero before payday?" and
it answers it the same way every time. The forecast is **deterministic**: it is
your current balance plus the expected transactions your schedules already imply
-- not a prediction learned from a model.

## Schedules plus running balances

A forecast starts from a real, stored balance and walks forward, applying each
`expected` instance that active [schedules](../../how-to/schedules-and-bills/)
materialize on the horizon. The result is a daily series where every step is a
**named, dated event** — the rent on the 1st, the paycheck on the 15th — carrying
the running `balance_after` at that point. The narration and the chart come from
exactly the same data, because the events array *is* the chart.

A schedule with [split lines](../../how-to/schedules-and-bills/#split-lines)
moves money on more than one account. While an occurrence is planned, every
account one of its `[Account]` lines names gets that line as an event on the
occurrence's date: a paycheck that sends 600.00 to savings shows +600.00 in
the savings forecast on each payday. Once the occurrence is entered it is a
pending split counted in each account's balance, so it is no longer an event,
and nothing is counted twice.

## No statistical models, by design

There is no regression, no seasonality model, no machine-learned trend. That is a
choice, not a gap. A deterministic forecast is **explainable**: every projected
movement traces to a schedule you can inspect and edit, so when the number
surprises you, you can see precisely which expectation caused it. A statistical
forecast that is confidently wrong about your rent is worse than useless for
planning cash.

## Balance card

Open an account in the Purser UI and choose separate history and forecast ranges.
The Balance card shows the change over the history, the lowest balance across
the entire chart and its date, and the forecast end when the projected balance
moves. Credit cards show **Most owed**. The history change excludes the forecast,
and one marker on the chart identifies the low or most owed.

## Shortfalls

At 07:15 UTC Purser projects the next 30 days for open accounts with a minimum
or a credit limit. It emits `forecast.shortfall` when the expected balance falls
below the minimum or the expected amount owed exceeds the limit. It emits once
per account and first breach date. The event stream, webhooks and `whats_new`
can report the warning. Calling `forecast_balance(account, days)` reads the
projection and emits no event.

The projection's `first_shortfall` is the first day the expected balance is
below the floor, counted from today after what is due today. When today's
balance is already below it, `opening_shortfall` is true, even if a deposit
due today lifts the line back above. The account chart then says the account
"is below zero now" (or below its minimum) rather than naming a later day.

### Minimum balance

In the Purser UI, use **Account options → Set minimum balance…** on a checking,
savings or cash account. The chart draws a dotted minimum line. If the lowest
point is below it, the **Lowest** figure shows how far below and on which date.
A minimum is a decimal string in ledger sign. Use `POST /accounts`,
`PATCH /accounts/{id}` with `{"min_balance": "500.00"}`, or
`update_account(account, min_balance="500.00")`. Zero warns before an
overdraft. Other account types reject a minimum (422).

### Credit limit

Use **Account options → Set credit limit…** on a credit card. Enter a positive
amount in the account’s currency. The **Amount owed** chart draws a dotted
limit line. When the forecast exceeds the limit, the **Most owed** figure shows
the excess and its date. Below today’s Purser balance, the account displays
**Credit remaining**, or the amount over the limit. The **Online balance**
hover shows the bank’s available credit when supplied. That figure comes from
the bank. The Purser calculation uses your saved limit and today’s ledger balance.

Over REST, send `{"credit_limit": "10000.00"}` to `PATCH /accounts/{id}`. An agent
can call `update_account(account, credit_limit="10000.00")` and read the setting
with `list_accounts`. Both settings use the `write` scope and record an
`account.update` audit entry when changed. **Clear**, explicit `null` over REST,
or `""` in MCP removes the threshold and stops its alerts.

## Horizon semantics

The horizon is a count of days forward from today, up to 365. Schedules
materialize their instances on a rolling 60-day window; for slots past that the
forecaster expands the rules on the fly, so a 180-day call still shows every
occurrence. Those events are flagged `projected` — the rule expects them, but
no instance row exists yet to edit or match — while events with a
`transaction_id` are instances you can enter, skip, override or mark paid.
REST events (`GET /forecast` and the balance chart read) also name each
occurrence the way **Bills & income** and **Needs attention** do: the
`schedule_id` and the rule slot it fills (`occurrence_date`; both null on a
one-off expected row), with the `payee` (null on a transfer, which `label`
names).
Once an occurrence enters, its pending row counts in the opening balance
on each account it touches. A late planned bill stays in Needs attention.
The uncleared rows of a
[file import](../../how-to/import-qif-csv/) are `expected` too, so an outstanding
check lands on day 0 the same way until the matcher pairs it with the bank's
posted row. A slot you skipped never appears,
projected or not. The series stays daily, and the full daily series is always
available behind a `purser://` resource.

For a future instance with a proposed match, the bank's row is already in
the opening balance. The forecast leaves out the future instance while the
proposal stands. Once an instance is entered, its pending row contributes to
the opening balance. Confirming its match leaves one contribution.

## Where each amount comes from

Every event carries a `basis`: what produced its amount. A schedule's own
amount is `fixed`, or the estimate it follows — `last`, `rolling_avg_3`,
`rolling_avg_12`, or `counterparty_balance`, which for a card payment is the
card's current balance. An amount someone supplied is `override` (you pinned
the instance with a different amount or date) or `statement` (a recorded
[card statement balance](../../how-to/schedules-and-bills/#card-statement-balances)).
A card payment sized from its
[statement cycle](../../how-to/schedules-and-bills/#card-payments-from-the-statement-cycle)
is `statement_close` (the statement has closed), `cycle_projection` (the next
statement, projected to its close), `cycle_to_date` (posted charges and fees
less credits since the last close, floored at zero, with no projection), or `statement_average` /
`same_cycle_last_year` (a later month).
The REST forecast and the full daily series carry `basis` on every event;
`forecast_balance` names it only for `statement`, `override`,
`statement_close`, `cycle_projection` and `cycle_to_date`, the amounts an agent should be
able to explain, and leaves it off the rest to stay inside its budget.

## Estimate range

An estimated amount is a point taken from history, and history varies. So an
event whose amount a schedule estimates — a rolling average, the last
amount, or a card payment's current balance — also carries a `range`: the
lowest and highest of the schedule's six newest settled amounts together
with the event's own amount, so the point always sits inside. A card
payment's range is its past payments together with the card's current
balance (not the balance's swing from zero to its peak over a cycle). A
later month of a card payment sized from its statement cycle ranges over the
past statements it averages. It
needs at least two settled amounts that differ; a fixed amount, an amount
you overrode, and a recorded card statement have no range, because nothing
about them is uncertain.

When any event has a range, the forecast also walks the horizon twice more:
once with every ranged event at its worst (outflows at their high, inflows
at their low) and once at its best. Each day then carries `low` and `high`
beside its balance, and the forecast reports the lowest point of each pass.
`forecast_balance` puts that under `low.range` — `low` and `low_date` for
the pessimistic pass, `high` for the optimistic one — and when only the
pessimistic pass dips below the floor, the headline says which event would
cause it: "It could dip to -125.00 on 2026-10-26 if Example Card payment
comes in high." The `forecast.shortfall` event stays on the expected amounts,
so a wide range never raises an alert on its own. The forecast widget and the
account page's Balance card shade the band behind the forecast. The widget's
event tooltip names its basis and range; on the page, the card under a hovered
day says the range of that day's balance ("Could be ... to ...") and, under
each estimated event, where its amount comes from.

## What the event list shows

`forecast_balance` keeps its answer inside a token budget, so its `events`
list holds the movements that fit, not necessarily all of them. The movement
that produces the projected low is always listed, then the largest by
amount; pass `materiality` (a decimal string such as `"100.00"`) to list
only movements at least that large. Whatever is not listed is accounted for
in `omitted` — how many movements and their net — and `end_balance` is the
balance on the last day, so `start_balance` plus the listed amounts plus
`omitted.net` is always `end_balance`. `truncated` is true only when the
budget, rather than your `materiality`, left a movement out, and the
headline then says how many. Every day is in the series the payload's
`daily_uri` names: read it with `resources/read`, or with the `read_series`
tool when your client or gateway forwards tools but not resources. The
horizon (`days`) is 1 to 365, and every horizon the tool accepts is one the
series serves.

## Coverage: what the line is made of

Every forecast carries `coverage`: how many active schedules touch the
account, how many instances and projected occurrences went into the line, how
many open [suggestions](../../how-to/suggestions/) name the account, and
`matches_pending` — how many instances were left out as paid pending a match
confirmation, with their net in `matches_pending_net` (a decimal string,
present only when it is not zero). The headline names them too, so a caller
knows confirmations are outstanding: `list_unmatched` shows each one with
`proposed_posted_id`, the bank row it was paired with, and `match` on that
pair confirms it. A flat
line with `schedules_active: 0` is not a calm month — it is an account with
nothing modeled, and the headline says so instead of reporting that the
balance "stays above its floor".

Looking backward is the mirror image. One account's history is
[`balance_history(account, period)`](../../explanation/balances/), which reads the
same kind of recorded running balance in the other direction — and has the same
"the series IS the chart" property, except the numbers were stored rather than
projected. Net worth over time is the whole-portfolio counterpart — see design
section 8.

## Where you see it in the Purser UI

The forecast is drawn on each account's page, in its **Balance** card, as
the continuation of the balance history: the history is the solid line up
to a **Today** divider, and the forecast carries on from the same point as
a dashed line that steps on the days money moves. Today's point is the
starting balance the account header shows, so the line is continuous; the
events due today or overdue are the step at Today.

Each day with scheduled transactions has a mark in a row under the dates
and, unless the window is too long for the days to stand apart (under 2 px
a day, as with a year of forecast), a ring on the forecast line. A vertical
guide line follows the pointer, and the pointer snaps to a scheduled day
when it comes within about 12 px of one, so you need not land on the exact
day. The day's card lists its scheduled transactions by payee, with the
description under the payee when it says something else, the amount signed
as the register shows it, and the balance after them. Click a day that has
a card (or press Enter on it) to keep the card open while you move away;
Esc or a click anywhere else closes it. On a touch screen the card stays
after you lift your finger, and dragging moves it along the line. With the
chart focused, the arrow keys move a day at a time and `[` and `]` jump to
the previous or next scheduled day; a screen reader hears the card's text.

A legend under the chart names what it draws, and each key explains itself
when you hover or focus it: **Balance** (or **Amount owed**), **Forecast**
with how many scheduled transactions it follows (**No scheduled
transactions** when there are none and the line is flat), **Estimate
range** when estimated amounts shade a band, and, when a bill's match waits
for you, **1 match to confirm**, which opens Needs attention. When estimates
at the edge of their range could take the balance under its minimum (or
zero), a warning line says **Could dip to ... on ...**.

Two ranges are chosen separately: **History** (1M, 3M, 6M, YTD, 1Y, 5Y,
10Y, All; only the windows the account's history covers) is how far back to
look and **Forecast** (Off, 30d, 90d, 1Y) how far ahead. Checking, savings, cash and credit-card accounts open at 3M and 30d;
every other account opens at 1Y with the forecast off, and a closed account
has no forecast. Both ranges are in the page's address (`?history=6m&forecast=90`),
so a link can open an account with its forecast on: **View forecast** beside
each account on the **Bills & income** page opens it at 30 days.

The figures above the chart show the change over the history, the lowest
balance or most owed across the whole chart, and the ending balance when the
forecast changes. They stack on a phone. Hover or focus the change for the
opening and current balances behind it. Selecting a day opens
its transactions or expected rows in the register. While Purser matches new
bank rows after a sync or refetch, the chart retains the last completed
forecast and requests an update. REST signals this interval with 503 and
`detail.code` set to `forecast_updating`. Under the chart,
**Upcoming and estimate details** lists each upcoming occurrence with how
its amount is calculated and its certainty.

The authoritative spec is
[`DESIGN.md`](https://github.com/mlamoure/purser/blob/main/DESIGN.md)
section 6 (schedules and forecasting). The tool contract is in the
[MCP tool catalog](../../reference/mcp-tools/) under `forecast_balance`.


## Independent amount and date uncertainty

Forecast events carry the same per-occurrence certainty the **Bills & income**
page shows for a schedule's occurrences, including rule-only projected events. The Estimate badge explains whether amount,
date or both remain estimated. Confirmed upcoming events remain scheduled until
matched; confirmation itself does not post money. A confirmed amount has no
historical amount range even if its date is still uncertain.

The full REST forecast and daily MCP resource include the evidence and original
snapshot. Compact `forecast_balance` events keep the uncertainty status and
true-only `amount_estimated` / `date_estimated` flags (omitted means false). Supplied amounts also name their statement or override
basis; `get_schedule_occurrence` reads detailed provenance for a materialized
transaction id. All structured amounts and variances use the forecast account's
perspective, including a transfer's opposite leg. Proposed matches remain
pending review while retaining the existing forecast suppression rules above.


A fixed calculated value can still be an estimate. Projected events expose
`certainty.slot` (schedule and recurrence date), so evidence does not require a
materialized transaction. Annotating that slot changes certainty only; the event
amount, date, calculation basis and daily balances stay the same. Evidence and
the first retained projection follow the occurrence when it materializes. See
[projected-slot evidence](../../how-to/schedules-and-bills/#evidence-on-projected-slots)
for the metadata-only migration path.
