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
materialize their instances on a rolling window, 60 days unless you
[change it](../../how-to/schedules-and-bills/#rules-and-instances); for slots past that the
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
posted transaction. A slot you skipped never appears,
projected or not. The series stays daily, and the full daily series is always
available behind a `purser://` resource.

For a future instance with a proposed match, the bank's transaction is already in
the opening balance. The forecast leaves out the future instance while the
proposal stands. Once an instance is entered, its pending row contributes to
the opening balance. Confirming its match leaves one contribution.

If your card reports a scheduled payment first and Purser matches it before
entry, checking still shows the money going out in the forecast. The forecast
uses the amount the card received. It stops counting that debit when checking
shows the same amount going out, even as pending, or when the transfer window
ends. The register's later planned balances include the payment without
asking you to enter it again.

## Where each amount comes from

Every event carries a `basis`: what produced its amount. A schedule's own
amount is `fixed`, or the estimate it follows: `last`, `rolling_avg` (of the
number of payments chosen; `rolling_avg_3` and `rolling_avg_12` are the same for
3 and 12), `same_time_last_year`, `typed`, or `counterparty_balance`,
everything the card or the loan owes now. An amount someone supplied is `override` (you pinned
the instance with a different amount or date) or `statement` (a recorded
[card statement balance](../../how-to/schedules-and-bills/#card-statement-balances)).
A card payment sized from its
[statement cycle](../../how-to/schedules-and-bills/#card-payments-from-the-statement-cycle)
is `statement_close` (the statement has closed), `cycle_to_date` (what is owed
so far, with nothing projected), `cycle_projection` (the next
statement, projected to its close), or `statement_average` /
`same_cycle_last_year` (a later month).
The REST forecast and the full daily series carry `basis` on every event;
`forecast_balance` names it only for `statement`, `override`,
`statement_close`, `cycle_to_date` and `cycle_projection`, the amounts an agent should be
able to explain, and leaves it off the rest to stay inside its budget.

## Estimated amounts

An estimated amount counts in the forecast at its own figure (an average, the
last amount, or what a card owes), so the forecast is one line. Pick what the
estimate is made from on the schedule. On the account page, the card under a
hovered day puts **≈** before an estimated amount and says below it where the
amount comes from. The `forecast.shortfall` event reads the same line.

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
present only when it is not zero). A transfer is left out of each account that already
has its own bank transaction for the payment. The headline names them too, so a caller
knows confirmations are outstanding: `list_unmatched` shows each one with
`proposed_posted_id`, the bank transaction it was paired with, and `match` on that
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

Each day with scheduled transactions has a tick directly under the line. A
vertical guide line follows the pointer, and the pointer snaps to a
scheduled day when it comes within about 12 px of one, so you need not land
on the exact day. The day's card lists its scheduled transactions by payee,
with the description under the payee when it says something else, the amount
signed as the register shows it, and the balance after them. Click a day
that has a card (or press Enter on it) to keep the card open while you move
away; Esc or a click anywhere else closes it. On a touch screen the card
stays after you lift your finger, and dragging sideways moves it along the
line. With the chart focused, the arrow keys move a day at a time, Page Up and
Page Down a week, and `[` and `]` jump to the previous or next scheduled day;
a screen reader hears the card's text.

Days you choose on the chart are the register's dates:

- Click a day, tap it or press Enter on it to see just that day.
- Drag across the chart to see a range, or hold Shift and press the arrow
  keys. The register changes when you let go. On a touch screen, dragging
  scrolls the page, so set a range with the dates above the register.
- The chosen days are shaded on the chart and shown in the dates above the
  register. Change them in either place.
- To clear them, click the chosen day again, press Esc, or use the button
  beside the dates.

**History** and **Forecast** set what the chart shows. They do not filter the
register by date.

A legend under the chart names what it draws, and each key explains itself
when you hover or focus it: **Balance** (or **Amount owed**), **Forecast**
with how many scheduled transactions it follows (**No scheduled
transactions** when there are none and the line is flat).

When a scheduled transaction has its last occurrence inside the period shown,
a line under the legend names it: **Ends in this period: Example Payroll,
Mar 14, 2027**. Up to three are named, then how many more. Several that share a name are one
entry, with the latest date: **Example Corp (3 schedules)**. A forecast that
falls because income stops then says which income. One-time transactions are
not listed. The balance chart read and `GET /forecast` give the whole list as
`schedules_ending`, each with its `schedule_id`, `name` and `last_date`; an entry for several
schedules carries the `schedule_id` of the one that ends last. An
agent's `forecast_balance` answer has it too, when at least one ends.

Two ranges are chosen separately: **History** (1M, 3M, 6M, YTD, 1Y, 5Y,
10Y, All; only the windows the account's history covers) is how far back to
look and **Forecast** (Off, 30d, 90d, 1Y) sets how far ahead the chart and All
activity look. Every open account starts at 30d. Checking, savings, cash and
credit-card accounts start at 3M of history and other accounts at 1Y. A closed
account has no forecast. A forecast range you pick is remembered on this device, Off
included: one choice for checking, savings, cash and credit-card accounts, one
for all others. Both ranges are in the page's address (`?history=6m&forecast=90`),
so a link can open an account with its forecast on: **View forecast** beside
each account on the **Bills & income** page opens it at 30 days.

In All activity, the Balance column starts at the balance on the
**Today** line and steps through the rows ahead. The final forecast step of a
day matches that day's chart point on the register's signed cash basis.
The brokerage chart also includes holdings. Plans are shaded and their balances
are labelled **Projected**. Beyond the rows the schedule has made, the
register shows how many more scheduled transactions the forecast includes.
Off hides the planned rows from All activity. The Upcoming tab continues to
list plans at any range. During matching, the register shows the rows ahead
with the forecast marked as updating.

The figures above the chart show the change over the history, the lowest
balance or most owed across the whole chart, and the ending balance when the
forecast changes. They stack on a phone. Hover or focus the change for the
opening and current balances behind it. While Purser matches new
bank transactions after a sync or refetch, the chart retains the last completed
forecast and requests an update. REST signals this interval with 503 and
`detail.code` set to `forecast_updating`.

The tool contract is in the
[MCP tool catalog](../../reference/mcp-tools/) under `forecast_balance`.


## Which amounts and dates are estimates

The schedule says whether a payment's amount is an estimate, until the
payment has an amount of its own: one you or your agent set, one a bill, a
paystub or a card statement confirms, or one the bank has reported. A fixed
amount is known. An estimate has one mark, `≈` before the amount, in the
register, on **Coming up**, on **Bills & income**, in the chart's day card and
in **Needs attention**. A payment entered in the register keeps the mark while
it waits for the bank.

A date is an estimate only when the schedule's
[timing varies](../../how-to/schedules-and-bills/) and nobody set or confirmed
that payment's date. **Bills & income** and **Needs attention** then say
"around Jan 20, 2027".

A mark never changes a figure: the forecast is the same with and without it.

The full REST forecast and daily MCP resource include the evidence and original
snapshot. Compact `forecast_balance` events keep the status and
true-only `amount_estimated` / `date_estimated` flags (omitted means false). Supplied amounts also name their statement or override
basis; `get_schedule_occurrence` reads detailed provenance for a materialized
transaction id. All structured amounts and variances use the forecast account's
perspective, including a transfer's opposite leg. Proposed matches remain
pending review while retaining the existing forecast suppression rules above.

Projected events expose `certainty.slot` (schedule and recurrence date), so a
bill can be recorded for a payment that has no transaction yet. That changes
the mark only; the event amount, date, calculation basis and daily balances stay
the same. Evidence and the first retained projection follow the occurrence when
it materializes. See
[projected-slot evidence](../../how-to/schedules-and-bills/#evidence-on-projected-slots).
