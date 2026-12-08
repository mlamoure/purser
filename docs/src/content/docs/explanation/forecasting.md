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

## No statistical models, by design

There is no regression, no seasonality model, no machine-learned trend. That is a
choice, not a gap. A deterministic forecast is **explainable**: every projected
movement traces to a schedule you can inspect and edit, so when the number
surprises you, you can see precisely which expectation caused it. A statistical
forecast that is confidently wrong about your rent is worse than useless for
planning cash.

## Shortfalls

`forecast_balance(account, days)` (horizon defaults to 30 days) returns the daily
series, the projected minimum (`low`), and the account floor (`min_balance`, null
when unset; the headline then measures against zero). Calling it only reads: it
never emits an event.

The warning comes from a nightly scan instead. At 07:15 UTC Purser forecasts the
next 30 days of every open account that has a floor, and when a projection
crosses that floor it emits a `forecast.shortfall` event, once per account and
first shortfall date. The warning reaches you through the event stream, a
webhook, or the `whats_new` digest before the account actually runs dry, not
after. An account without a floor is never scanned, so set one on every account
you want watched.

The floor is the account's `min_balance`, a decimal string in ledger sign. Set
it when you create the account (`POST /accounts`) or at any time after:
**Account options -> Set minimum balance…** on the account's register page
(**Change minimum balance…** once one is set), `PATCH /accounts/{id}`
with `{"min_balance": "500.00"}`, or the MCP tool
`update_account(account, min_balance="500.00")`, so an agent can act on "warn
me if checking goes under $500". Changing it needs the `write` scope, like a
rename, and is audited as an `account.update` with the old and new floor. The
next nightly scan uses the new floor. Clearing it (`null` over REST, `""` in
`update_account`, **Clear** in the app) takes the account out of the scan, so
its warnings stop. A credit card is negative when owed, so "warn me past
4,500.00 owed" is a floor of `-4500.00`; zero warns before an overdraft.
Floors apply to checking, savings, cash and credit-card accounts. A brokerage
forecast starts from a market value, and property and loan balances move by
stated figures rather than cash flow, so a floor there is refused (422).

## Horizon semantics

The horizon is a count of days forward from today, up to 365. Schedules
materialize their instances on a rolling 60-day window; for slots past that the
forecaster expands the rules on the fly, so a 180-day call still shows every
occurrence. Those events are flagged `projected` — the rule expects them, but
no instance row exists yet to edit or match — while events with a
`transaction_id` are instances you can skip, override or mark paid. An
instance dated before today that has not been matched is flagged `overdue`:
it lands on day 0, because it is still due. The uncleared rows of a
[file import](../../how-to/import-qif-csv/) are `expected` too, so an outstanding
check lands on day 0 the same way until the matcher pairs it with the bank's
posted row. A slot you skipped never appears,
projected or not. The series stays daily, and the full daily series is always
available behind a `purser://` resource.

An instance the matcher has already **proposed** a bank row for is treated as
paid, pending your confirmation. That row — pending or posted — is already in
the starting balance, so landing the instance as well would subtract the money
twice. The forecast leaves it out, whether it is overdue or due within the
five-day match window, and the line is exactly what confirming the match would
give: the bank's amount, never a leftover difference. Reject the proposal and
the instance is back on the next forecast; confirm it (in the register, or
with `match` on the same pair) and it is settled for good.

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
statement, projected to its close), or `statement_average` /
`same_cycle_last_year` (a later month).
The REST forecast and the full daily series carry `basis` on every event;
`forecast_balance` names it only for `statement`, `override`,
`statement_close` and `cycle_projection`, the amounts an agent should be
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

Two ranges are chosen separately: **History** (1M, 3M, 6M, YTD, 1Y, 5Y,
10Y, All; only the windows the account's history covers) is how far back to
look and **Forecast** (Off, 30d, 90d, 1Y) how far ahead. Checking, savings, cash and credit-card accounts open at 3M and 30d;
every other account opens at 1Y with the forecast off, and a closed account
has no forecast. Both ranges are in the page's address (`?history=6m&forecast=90`),
so a link can open an account with its forecast on: **View forecast** beside
each account on the **Bills & income** page opens it at 30 days.

The line above the chart reads in two halves, each led by its period: the
change over the history window, then what lies ahead, for example
"Past 3 months +$788.12 (+18.72%) · Next 30 days: lowest $3,540.11 on
Dec 19, 2026, then $5,940.11 by Jan 4, 2027". When the forecast drops below
the account's minimum balance, the second half names the day it does and how
low it goes ("Next 90 days: Below your $2,000.00 minimum from Jan 19, 2027,
lowest $1,045.68"); with the forecast off, the first half stands alone. The
change is the history's own, to today's balance: the forecast is not counted.
Hover or focus it for its figures: the balance on the window's first day,
today's balance and the change. A credit card or a loan charts what is owed
on both sides of Today, so its line reads "most owed". On a phone or in a
narrow window the line keeps only the forecast half, shortened, when the
forecast is on. Selecting a day opens it in
the register: a past day as its transactions, a day ahead as that day's
expected rows. Under the chart,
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
