---
title: Scheduled transactions and recurring bills
description: Create schedules, let Purser materialize and match expected instances, and surface late bills and price changes.
---

A scheduled transaction (a *schedule* in the API and MCP tools) is a recurring expectation — the $60.00 gym membership on the 1st,
the paycheck every other Friday. By default Purser enters each occurrence on
its due date at the fixed or estimated amount. It counts as pending in the
register. Before entry an occurrence is planned. A late planned bill stays
in Needs attention.

## Create a schedule

**Starts from** defaults to today in your household's time zone. Purser also
uses that day and month to fill in monthly and yearly repeats.

Recurrence is an RFC 5545 `RRULE` (the same syntax calendars use). Create a
schedule on the Purser UI's **Bills & income** page (its cadence picker writes the
rule for you), over REST (`POST /schedules`) or MCP with `create_schedule` — an
agent that parses a statement email calls this tool directly (Purser never
parses email server-side). The schedule is created active. An agent acting on
its own initiative passes `propose=true` instead, and the schedule lands as a
[suggestion](../../how-to/suggestions/) that your decision turns into the schedule
(`decide_suggestion`). A proposal can carry a `note` (up to 200 characters, such as the statement
line the agent read) for whoever decides it, and is refused when the account
already has a schedule for that payee or counterparty.

```json
{ "payee": "Acme Gym", "memo": "Family membership",
  "account": "assets.checking",
  "rrule": "FREQ=MONTHLY;BYMONTHDAY=1", "dtstart": "2026-09-01",
  "amount": "-60.00", "category": "expenses.personal.fitness" }
```

A schedule has a **payee** (who you pay or who pays you;
[completed as you type](../search-transactions/#enter-a-payee)) and an optional
**memo**. A flat schedule needs a payee unless it has a memo; a transfer needs
neither, since the other account says who it is with. The schedule's `name`
is derived, not entered: the memo, else the payee, else the transfer's other
account. It is the description its expected transactions carry. Editing the
payee or memo relabels the live instances whose label you have not changed
yourself; send `""` to clear either one. Clients written before payee and memo
existed may still send `name`: without a memo it becomes a transfer's memo, a
flat schedule's payee when no payee is sent, and otherwise its memo.

The Bills & income page lists each schedule once, under its account, in a
column headed **Payee or account**: a transfer reads "Transfer to" and the
account it pays, anything else its payee, and a schedule with no payee its
category, or its account when it has no category either. A transfer is listed
under the account it is paid from, whichever of its two accounts it was set up
on, and not again under the account that receives it; that account's own page
and forecast still show the payment. The memo
is not shown in the list; it is edited in the schedule's form, which the
schedule's name opens.

The accounts are in the order the sidebar lists them: bank accounts first,
then credit cards, investments, property and loans, with your favorites first
in each group. Inside an account, schedules run by next due date. An account
with no schedules of its own is not listed.

Amounts are decimal strings; negative is money out. How much a schedule plans
is one or two choices: see [How much it is](#how-much-it-is).
The forecast counts an estimated occurrence at that amount (see
[Estimated amounts](../../explanation/forecasting/#estimated-amounts)).
Purser marks an estimated amount `≈ −$95.00` everywhere it shows the payment,
the account's register included, and a screen reader hears "estimated −$95.00".
A fixed amount carries no mark. See
[Known and estimated payments](#known-and-estimated-payments).

`dtstart` is the rule's **anchor** — the date the recurrence counts from. Rules
that name their day (`BYMONTHDAY=6,20`, `BYDAY=FR`) barely need it; rules that
do not (`FREQ=WEEKLY;INTERVAL=2` — every other week) take their phase from it,
so pass the last real occurrence. `FREQ` must be `DAILY` or coarser.

### How much it is

**Amount** says how much. A bill, an income or a transfer offers these; a
payment to a credit card has [its own](#card-payments-from-the-statement-cycle).

| Amount | `amount_from` | Each payment is |
| --- | --- | --- |
| **Fixed amount** | `fixed` | the amount you typed |
| **Estimate** | `estimate` | what **Estimate from** says |
| **Current balance** | `current_balance` | everything the account owes; only on a transfer to a loan or a line of credit |

| Estimate from | `estimate_from` | The estimate is |
| --- | --- | --- |
| **The last payment** | `last` | what you paid last time |
| **Average of the last … payments** | `average`, with `estimate_count` | the average of that many past payments, 1 to 24; 3 to start with |
| **Same time last year** | `last_year` | the payment nearest the same day a year ago, for a bill that follows the seasons; the average when there is none |
| **An amount I type** | `typed` | the amount you typed, still marked as an estimate |

Past payments are the bank transactions matched to the schedule. While it has
none, an estimate plans the schedule's `amount`, which the form then asks for
as the first amount.

```json
{ "payee": "Example Electric", "account": "assets.checking",
  "rrule": "FREQ=MONTHLY;BYMONTHDAY=12", "category": "expenses.utilities",
  "amount_from": "estimate", "estimate_from": "average", "estimate_count": 6,
  "amount": "-90.00" }
```

The form shows the next three payments as you choose, each with where its amount
comes from, before you save anything. `POST /schedules/next-payments` and MCP
`preview_schedule_payments` answer the same. `GET /schedules/amount-form` gives a
client the choices themselves, with their labels and fields.

Reads also carry the older names of these settings (`amount_type`,
`estimate_basis`, `payment_amount`, `later_estimate`, `later_window`), and REST
still accepts them for one more release, and saves the choice they mean. Send one
kind or the other in a call; both together are refused.

### When timing varies

Choose **Timing varies** under **When it happens** for a recurring purchase
that comes earlier or later depending on when you need it. A four-week
schedule can match a bank transaction up to **14 days early** or **13 days
late**. Shorter intervals have shorter windows. The form and the schedule
show the window for its next due date. The date, bank text and amount still
need to agree for a match to happen on its own. Purser asks when more than one
bank transaction or occurrence fits, and always asks under **Recommend**.

Purser waits for the bank transaction instead of entering the occurrence on
its due date. It becomes late the day after the matching window ends. If you
miss a payment, the occurrence stays open until you match it or skip it. The
forecast continues to plan for each open occurrence once.

Future dates count from the closest earlier occurrence you paid or gave a
date. For example, when you move a four-week purchase to February 5, its next
date is March 5. Reset the moved occurrence to count from the earlier payment
again. The repeat rule still decides how many occurrences there are, including
its end date and any exceptions. A payment for its final occurrence can fall
after the end date.

For REST create or edit and MCP `create_schedule` and `update_schedule`,
send `timing_varies: true` when you want this behavior. Agents set it when
asked. The default is off. Turning it off restores the original repeat rule,
matching days and automatic entry choice. If that would move a coming
payment before today, it keeps its date. While timing varies, the next due
date reads "around Jan 20, 2027" until someone sets or confirms it.

### An end date, or once

A schedule can **end on a date**: a loan's last payment, a subscription you
cancelled, a seasonal bill. Send `ends_on` (`"2027-06-30"`) on create or edit
(MCP `create_schedule` / `update_schedule`), or choose **Ends: On a date** in
the form; you never write `UNTIL` yourself. The date is inclusive. An
occurrence on it still happens. With **Timing varies** the end applies to the
repeat rule and the last due date can move past it. Setting or moving the end drops
the expected instances after it, except one you edited or whose amount or date
you confirmed (as with any rule change), and keeps the ones on or before it,
including a late one still waiting for its bank transaction; `ends_on: null` (MCP `""`)
removes it. Purser keeps the end in the rule as its `UNTIL` (replacing a `COUNT`), so a
rule that already carries `UNTIL` shows its end, and any `EXDATE` or `RDATE`
lines in the rule are kept as written. The table reads "monthly on the 2,
until Dec 31, 2026".

A payment that happens **once** (a lump-sum contribution, an estimated tax
payment, a tuition bill) is `once: true` with `dtstart` the day it happens and
no `rrule` (the form's **Once** cadence; `dtstart` is required on an edit
too). It makes one expected instance on that day, even a day already past, where
it waits as a late bill like any other, and the forecast counts it once; matching, the amount option and
split lines work as for any schedule. A rule with `COUNT=1` reads as once, and
the table shows "once on Jan 2, 2027".

When a schedule has nothing left to come (its end passed, its one occurrence
was matched, paid or skipped) and no instance is still waiting for its bank transaction, it
is **finished**: it takes the status `ended`, keeps its history, stops
materializing and leaves the active list. Like an ended schedule it cannot be
edited or resumed; create a new one to start again.

```json
{ "payee": "Example Tuition", "account": "assets.checking",
  "once": true, "dtstart": "2027-01-02",
  "amount": "-2500.00", "category": "expenses.education" }
```

## Recurring transfers

A card payment, a loan payment, a 529 or IRA contribution is a transfer
between two of your accounts, not a bill against a category. Give the schedule
a `counterparty_account` instead of a `category`:

```json
{ "name": "Example Card payment", "account": "assets.checking",
  "counterparty_account": "liabilities.card",
  "rrule": "FREQ=MONTHLY;BYMONTHDAY=5", "dtstart": "2026-09-05",
  "amount_from": "statement_balance", "estimate_from": "average" }
```

Its instances are two-leg expected transfers — the schedule account's leg is
`amount` (negative = money leaves it), the counterparty's leg the opposite —
so they show up in both accounts' forecasts, and when the bank transactions on both
sides arrive and link into one transfer, the [matcher](../../explanation/matching/)
matches the expectation to that transfer (no double count). The
schedule is itself what links the two when their descriptors say nothing
about a transfer, and the two sides may post on different days — see
[Scheduled transfers](../../how-to/transfers/#scheduled-transfers). An
entered occurrence can still match that bank transfer. Undo reopens its
pending transaction. A payment to a credit card takes its amount from the card:
see [Card payments from the statement cycle](#card-payments-from-the-statement-cycle).
The `whats_new` week of upcoming
bills reads an instance from the schedule account's leg, the side that pays:
a card or loan payment due this week is listed with its (negative) amount and
counts toward the total, while a transfer *into* the schedule's account (a
sweep from savings, say) is money arriving, not a bill.

## Card statement balances

You pay the **statement balance** from the last close, and the card has new
charges since. Purser works the statement out from the card's transactions once
it knows the closing day (next section), but it cannot read the statement itself
(SimpleFIN carries no statement figure). To use the printed figure, you or your
agent record it against the payment it is due on —
on the Bills & income page (**Statement…** in a card payment's occurrence **⋯** menu), over
REST, or with MCP `record_statement_balance`. An agent reading a statement
email ("statement balance 8,347.00, payment due October 19") makes one call
(add `"minimum_due"` when the statement prints one and the schedule pays the
minimum):

```json
{ "account": "liabilities.card", "statement_balance": "8347.00",
  "due_date": "2026-10-19", "statement_date": "2026-09-22" }
```

`statement_balance` is the figure as printed: the amount owed, positive.
Purser finds the card's live payment instance due nearest `due_date` (within
14 days), sets it to the statement balance on both legs (`-8347.00` from
checking), and pins it, so no estimate moves it any more;
the next cycle's payment keeps following the card. Over REST (`POST
/schedules/statement-balance`) you can name the instance by `transaction_id`
instead of `account` and `due_date`. The statement, its closing date and
who recorded it stay on the instance, the instance and the
[forecast](../../explanation/forecasting/) report `basis: statement`, and
recording again replaces the figure. When `statement_date` disagrees with
the card's closing day, the response's `close_day_hint` says what to set;
nothing changes on its own. Reset the instance to go back to the rule's
estimate. Recording needs write scope and works on credit card
payments only; a loan payment, or any other bill, is an ordinary override
(below). Paying the exact statement amount also lets the schedule link the
payment's bank transactions, whatever its
[amount match](#how-much-the-amount-may-differ) is.


### Notes and payment history

When your agent changes a planned payment because an order or bill email
arrived, it can leave a note of up to 200 characters. It can also leave a
note confirming the existing plan. Bills & income shows the note beside the
payment's date, and the transaction's History shows who added it. Changing
the plan again without a note clears the old one, as does Reset. The bank
transaction still confirms what actually happened.

An agent can read one schedule's payment history with
`get_schedule_history` or `GET /schedules/{schedule_id}`. The answer counts
posted payments Purser already matched to the schedule. It gives the shortest,
middle and longest gap between payments and the range of actual amounts.
For schedules with fixed timing, it also shows how early or late payments
came relative to the original planned dates. With **Timing varies**, the
planned dates follow the payments and the early or late figures are blank.

To offer a change to the repeating rule, including **Timing varies**, the
agent can use `update_schedule` with `propose=true`. Open **Proposed schedule
changes** in Needs attention to compare the current and proposed values and
read the reason. **Apply changes**
updates the schedule. **Snooze 30d** hides the proposal for 30 days, and
**Reject** dismisses that exact change.

## Card payments from the statement cycle

A card issuer bills on a cycle: the statement closes on a day of the month,
and a full-pay autopay pays what that statement showed, less any refunds,
credits or payments since it closed. Purser sizes each card
payment that way once it knows the card's **closing day**. Without one, a
payment by statement is estimated from past payments.

1. **Set the card's closing day.** In the payment's own form (**Statement closes
   on day**; it is saved on the card), on the card's register page, **Account
   options -> Statement closing day…** (both offer the day the card's history suggests), or
   `PATCH /accounts/{id}` with `statement_close_day`, or MCP
   `update_account(statement_close_day=…)`. Days run 1 to 31; a month
   shorter than the day closes on its last day. `GET
   /accounts/{id}/statement-cycle` and MCP `card_statement_cycle` suggest a
   day: the day of the latest recorded statement date, or the day whose
   closing balance equals most of the card's full payments (at least three).
   The suggestion is never applied for you.
2. **Choose how the schedule pays.** On the payment schedule (a transfer to
   the card), set **Amount** (`amount_from`) and **Estimate from**
   (`estimate_from`). A new payment to a card starts at **Statement balance**
   and the average of the last 6 statements.

| Amount | `amount_from` | The payment is |
| --- | --- | --- |
| **Statement balance** | `statement_balance` | what the statement showed, less credits since; while the next statement is still open, what is charged so far plus your usual daily spending until it closes |
| **Current balance** | `current_balance` | what the card owes now, on the next payment only; it needs no closing day |
| **Minimum due** | `minimum_due` | the minimum a recorded statement printed; else the amount you typed; else an estimate of 40.00, or 1% of the statement when that is more |
| **Fixed amount** | `fixed` | the amount you typed, even when the statement is smaller |

**Estimate from** sizes the payments after those:

| Estimate from | `estimate_from` | Each one is |
| --- | --- | --- |
| **The last statement** | `last` | the latest statement that closed |
| **Average of the last … statements** | `average`, with `estimate_count` | the average of that many statements, 1 to 24 (a month with nothing owed counts as 0) |
| **Same time last year** | `last_year` | the statement a year earlier, once the card's history reaches back that far (the average until then) |
| **An amount I type** | `typed` | the amount you typed |
| **No estimate** | `none` | not planned until the card says something. Under **Statement balance** the next payment is then only what is charged so far, with no spending projected |

Type an amount as a positive figure in the form. Over MCP, and over REST beside
`amount_from`, `estimate_from` or `estimate_count`, either sign is a payment to
the card. An `amount` sent over REST without them is stored with the sign it
has, and a positive one is money coming in from the card. The estimated minimum leaves out interest and fees,
which your bank adds. A minimum payment leaves the rest of the statement on
the card, so the statement after it includes what you left.

Each payment then shows where its amount comes from:

- `statement_close`: the statement has closed, so the figure is known (what
  remains of it after credits since);
- `cycle_to_date`: what the card owes so far on the next statement;
- `cycle_projection`: the next statement, projected to its close from what
  the card owes now plus its usual daily spending;
- `last_statement`, `statement_average` or `same_cycle_last_year`: a later month;
- `minimum_due`: the estimated minimum.

Beside the amount, `amount_source` says the same in words: "Statement closed
Mar 5", "50.00 charged so far, plus 12.55 a day until Apr 5".

A [recorded statement](#card-statement-balances) still wins over all of these, and a
payment you override keeps your amount. The nightly refresh moves a payment
exactly once its statement has closed. Before that it moves only when the
projection changes by more than 5%, so a few new charges do not rewrite the
forecast every night. With **No estimate** it follows every change exactly, after
each bank sync. Changing the card's closing day resizes its payments at
once. A payment you have entered, matched or skipped, or one with a bank transaction
proposed for it, takes nothing off the next one.

Credits since include payments and refunds that are still pending, and ones
dated ahead, up to the day before the next payment. If you pay a 300.00
statement early and have charged 200.00 since, the next payment is based on the
200.00 while the 300.00 is still pending, not only once it posts. The planned
300.00 itself goes only with **No estimate**; with any
other choice it keeps its amount until you match or skip it.

When a schedule stops planning an amount for a planned payment, the payment is
removed, unless you or your assistant added something to it, such as a memo, a tag
or a reminder. Then it stays at 0.00 and says why, until you type an amount or the
schedule has one again.

If you pay
100.00 of the 300.00, the planned payment becomes 200.00. A bank
transaction proposed as the match for a payment does not change that payment's
amount. The statements on the card's own page leave pending transactions out, as
the bank's do.

The bank often shows a payment on the paying account before it shows on the
card. Purser counts it as paid on the card meanwhile, so the next payment does
not include the statement again. While the match is only proposed, that lasts
until you answer it. Once the match is confirmed, it lasts for your
[transfer window](../transfers/), 5 days unless you
changed it, counted from the date of the paying account's transaction.

If the next payment suddenly grows by about the size of the statement, that
window has passed and the card's side has still not arrived. Sync the card. If
it does not come, check that the card's bank connection is working. The payment
goes back to the right figure when the card's transaction arrives.

If you pay a card in full and want only real charges in the forecast, choose
**Statement balance** with **No estimate**. While nothing is owed there is no
payment, in the register or the forecast, and none is entered on the due date.

Example: a card that closes on the 15th and is paid on the 10th. On the
25th, the payment on the 10th is the 15th's statement (1,000.00 owed) less a
200.00 refund posted on the 20th, so 800.00 (`statement_close`). Next month's
payment is what the card owes now, less that 800.00, plus the usual spending
until the next close (`cycle_projection`). Every later month is the average
of the last six statements (`statement_average`).

### If you upgraded from 2027.1.0

The upgrade saves every schedule as one of the choices above. Most plan the same
amounts as before. These read or plan differently:

| It was | It is now | What changes |
| --- | --- | --- |
| The card's whole balance, every month | **Current balance**, average of the last 6 | The next payment is the same. Later ones are an average. With no closing day and no past payments they take the schedule's amount, and without one they are not planned |
| Only what is charged so far, with an estimate for later months | **Statement balance** with that estimate | The second payment adds your usual daily spending. Choose **No estimate** to leave it out |
| **Statement balance**, later months not estimated | **Statement balance**, **No estimate** | The second payment is only what is charged so far |
| A fixed amount or a minimum due, later months not estimated | **Fixed amount** or **Minimum due** | It is planned every month |
| A minimum due you typed, on a card with a closing day, with any estimate for later months but the average of 6 | **Minimum due** | Each one after the next statement is the amount you typed, or the average of the last 6 statements when that is less. Where that average is zero, only the next payment is planned |
| **Statement balance** or **Current balance** with a number of statements other than 6 kept behind last year's statement or a typed amount | The same choice, which has no number of its own | The daily spending in the payment after the closed statement, and the average used when there is no statement a year back, come from the last 6 |
| **Statement balance** or **Current balance** with a typed amount and an average for later months, on a card with no statement yet | The same choice | Payments in later months are the average of past payments, not the amount you typed |
| A fixed amount, on a card with a closing day | **Fixed amount** | It is the amount you typed, also when the statement is smaller |
| A fixed amount or a minimum due, on a card with no closing day | **Fixed amount** or **Minimum due** | It is the amount you typed, not an average or the balance |
| The whole balance of a savings or checking account | **Estimate**, average of the last 3 payments | It plans that average, or the schedule's amount while there are none |

A payment whose amount or date you changed, and one with a recorded statement,
keep their amounts. Fixed amounts change during the upgrade, and the other
planned payments at the next nightly run. To see a schedule's next three payments, open it under
**Bills & income** and choose **Edit**.

The upgrade cannot be undone by installing the older version again. Restore a
[backup](../backup-restore/) from before it to get the old settings back.

## Rules and instances

The schedule is the durable **rule**. What you actually see in a register and
in the forecast are its **instances**: `expected` transactions materialized on
a rolling horizon, nightly and whenever a schedule is activated or
edited. The horizon is 60 days; change it (30 to 365) under **Settings → General →
Scheduled transactions**. A shorter one removes the instances past it that you
have not touched, and the forecast looks a year ahead either way. Each instance fills one **slot** of the rule (its `occurrence_date`),
and materialization never creates a second instance for a slot that already
has one — matched, skipped, or edited.

A schedule can have **tags**: use the **Tags** field in its form (`tags` on `POST /schedules` and `PATCH
/schedules/{id}`, MCP `create_schedule` and `update_schedule`). Every transaction
it enters or is matched to gets them, beside the tags that transaction has. A
tag you take off one transaction stays off it. Changing the schedule's tags
changes its upcoming instances, not the transactions already entered. **Bills &
income** shows a schedule's tags under its category, and its menu's **Show
occurrences** shows the ones on each upcoming payment.

Instances are yours to edit; the rule never overrides what you touched:

- **Override** an occurrence — a different amount ("this month's card payment
  is 8,067.37") or date ("it lands on the 3rd") — with the ordinary transaction
  edit (`PATCH /transactions/{id}`, MCP `override_instance`). The instance
  becomes **pinned**: estimate refreshes and rule edits leave it alone. An
  amount you set is known, so it loses the `≈`. On a
  transfer schedule both legs move: the amount is the schedule account's leg
  in the schedule's sign (`-8067.37` for a card payment from checking), or the
  leg of the account a PATCH names in `account` (`{"amount": "8067.37",
  "account": "liabilities.card"}` from the card's side). An amount whose
  sign would reverse the transfer is refused. A card's statement balance has
  its own path, which keeps the statement on the instance (see
  [Card statement balances](#card-statement-balances)).
- **Relabel** an occurrence with a different payee. A label is not
  an override: the instance stays un-pinned and keeps following the estimate.
- **Reset** an overridden occurrence (`POST /transactions/{id}/reset-instance`,
  MCP `reset_instance`, write scope; **Reset** in a pinned occurrence's **⋯** menu on
  the Bills & income page). The pin is cleared and the instance takes the rule's
  date (its slot), name, payee and current estimate again, and a recorded
  card statement is removed. If the rule no longer has that slot, or
  estimates nothing, the instance is dropped instead.
- **Skip** an occurrence (`POST /expected/{transaction_id}/skip`, MCP `skip_instance`).
  The slot stays filled, so the occurrence does not come back.
- **Mark paid** by matching the instance to a posted row (`POST
  /matching/match`, MCP `match`). When the matcher already proposed that very
  pair, this confirms the proposal — the unmatched report (`GET
  /matching/unmatched`, MCP `list_unmatched`) names the proposed bank transaction as
  `proposed_posted_id` — and a row proposed for a different bill is refused,
  with the error naming that bill. On an account with no bank feed there is no
  bank transaction to match, so **Mark paid** posts the occurrence itself (`POST
  /expected/{transaction_id}/settle`, MCP `settle_expected`, with the amount
  and date actually paid when they differ). On a loan or property with a bank
  feed a bank transaction need not come, and the same call enters the occurrence as
  pending: it counts, and the lender's own transaction can still match it.

The rule side: an `estimated` schedule refreshes its live, un-pinned instances
whenever a new confirmed match moves the estimate (audited as
`schedule.refresh`). Editing the rule (`PATCH /schedules/{id}`, MCP
`update_schedule`) resyncs: slots the new rule no longer produces are voided
and released, survivors are re-estimated, missing slots materialize — and
editing back re-fills the released slots. **Renaming** a schedule (or changing
its payee) relabels its live instances, pinned ones too: every instance whose
description is still the old name takes the new one, and so does a payee that
is still the old one — a schedule without a payee uses its name as its
instances' payee. A payee you set yourself is kept. **Pause** stops expecting (live
un-pinned instances are dropped and come back on **resume**); **end** is
terminal and keeps history (`POST /schedules/{id}/pause`, `/resume`, `/end`;
MCP `end_schedule` with `action` set to `pause`, `resume` or `end`). `GET /schedules/{id}` lists the live instances with
their slot, pinned and overdue flags; `next_due` is always the earliest live
instance — an overdue one counts, because it is still due. In the Purser UI the
same actions live on the Bills & income page, in each row's **⋯** menu (a schedule's
**Show occurrences**, **Edit…**, **Pause** or **Resume** and **End…**; an occurrence's Enter,
Override…, Statement… on a card payment, Reset when pinned, Update evidence…, and Skip) and on the
account register, where a calendar icon before the payee marks an occurrence and the bank transaction that
paid one. Its tooltip says "Expected from" or "Paid" and the schedule's name, with how often it
repeats, and "You edited this occurrence" on a pinned one; clicking it opens the schedule. An
occurrence's more-actions menu (**⋯**) offers **Enter**, **Override**, **Mark paid** and **Skip**.

## See an account's forecast

The **Bills & income** page lists the rules; what they do to a balance is
drawn on each account's page. **View forecast** beside an account's group
opens that account with its forecast on for the next 30 days: in its
**Balance** card the history is the solid line up to Today and the forecast
the dashed line after it, one step for each day a scheduled transaction
lands. Choose how far back (**History**) and how far ahead (**Forecast**: Off,
30d, 90d, 1Y) separately; selecting a day ahead opens that day's expected
rows in the register, where each can be overridden, marked paid or skipped.
[Forecasting](../../explanation/forecasting/#where-you-see-it-in-the-purser-ui)
explains the ranges and their defaults.

## Expected instances and matching

**Enter automatically on the due date** is on by default. Turn it off to
keep the occurrence in **Upcoming** until it matches a bank transaction or you
choose **Enter** in **Upcoming** or **Bills & income**. Use
`autopost_policy: wait_for_match` over REST or MCP to turn it off, and
`auto_post` to turn it on. Over REST, call
`POST /expected/{transaction_id}/enter`. Over MCP, call `enter_instance`.

Enter keeps the same transaction and records it as pending. If a match
proposal is already open, the occurrence stays planned and the proposal
stays open. The Purser UI shows that the proposed match is waiting for
review. REST and MCP return `expected` in that case. The scheduled
matching job and `POST /matching/run` match arrived bank transactions before
booking due occurrences. Use Edit or Void once the transaction counts.
Skip, Reset, Override and Mark paid apply while it is planned.
A scheduled transfer counts on both accounts. Each bank transaction clears its own
side, and the first one that fits sets the amount on both sides. A side on
an account without a feed stays entered.

The [matcher](../../explanation/matching/) reconciles each instance against the real
posted or pending row when it arrives. **The posted amount always wins** — the
expectation is replaced by reality, and the difference is recorded as a
variance. Variance feeds future estimates, and a breach beyond the threshold
emits a `variance.threshold` event.

**The bank transaction takes the schedule's category.** Once a match is confirmed (on
its own or by you or an agent), the bank transaction gets the occurrence's category,
replacing what a rule, the payee's history or the AI model gave it at import; a
category you or an agent chose on the bank transaction stays. The row's history
says it came from the schedule, and rules and the AI leave it alone from then on. A transfer
schedule changes no category. Matching runs after each scheduled bank sync (and
once a day), before the AI is asked to categorize what is left, so a bill that
is matched on its own never reaches it. **Undoing the match** (`POST
/matching/{match_id}/unmatch`) gives the bank transaction back the category and the
payee it had before, except one you or your agent chose, and opens the
instance again.

A match to a **pending** row follows that row. When the bank posts it, the
match moves to the posted row and the bill stays paid (a proposed match is
decided again against the posted row). If the bank drops the
pending instead, the match is released and the instance reopens in the same
slot with any override you made. An entered bill reopens as pending and can
match the charge the bank really posts. Voiding the pending yourself
(`POST /transactions/{id}/void`) does the same: a confirmed match is released
the same way, and a proposed match is withdrawn so the bill can be matched
again.

While a match is **proposed**, the bank transaction is already in the balance. The
[forecast](../../explanation/forecasting/) counts a due pending occurrence as
well until you confirm the match. For a still-expected occurrence, the forecast
omits its event and counts the proposal in `matches_pending`. A transfer is two bank
transactions, and the proposal names one of them. On the other account the forecast
omits the event once that account's own transaction has arrived: a bank transaction of
exactly the opposite amount, within the transfer window. Until then the planned amount
still counts there. If one transaction could belong to two payments, both stay planned
until you confirm a match. A manual transaction, or one that you, your agent or a rule
gave a category, is never taken for the payment. An unrelated uncategorized transaction
of exactly that amount is. To correct that, give the transaction its category: the
planned amount then counts again. If the register offers the pair as a transfer, on the
transaction itself or under **Find transfer…** in its menu, **Not a transfer** does the
same. Estimates only learn from posted
amounts: a pending amount can still change, so it moves the estimate (and
raises a `recurring.price_changed` event) only once the posted row lands —
whether the bank posts it, you post the pending yourself
(`POST /transactions/{id}/post`), or the bank's posted transaction for the other side
of a pending transfer arrives and posts the whole transfer.

## Split lines

A paycheck or a loan payment arrives as one bank transaction but is several things:
gross pay, taxes, insurance and a transfer to savings. Give its schedule
**lines**, and each occurrence is that split: entered, it is split into them
as if you had split it yourself, and its bank transaction takes the split when it
matches. Lines are written as a
[split](../../how-to/split-transactions/)'s are: a category or an `[Account]`, an
amount in the schedule's sign, an optional memo and optional tags. When only one
category line is left, there is no split, and the transaction gets that line's
tags. In the schedule's form open
**Split…**, where each line has its own **Tags** field; there, **Use a transaction's split…** copies one of the payee's
recent splits. Over the API it is `lines` on `POST /schedules` and
`PATCH /schedules/{id}` (`lines_from` copies a split transaction, `[]`
removes the lines); an agent does it in one `update_schedule` call.

```json
{ "lines": [
    { "category": "income.salary", "amount": "4000.00", "memo": "Gross pay" },
    { "category": "expenses.taxes", "amount": "-900.00" },
    { "category": "[assets.savings]", "amount": "-600.00" } ] }
```

While an occurrence is planned, its account's forecast shows the whole amount
and every account an `[Account]` line names shows that line on the same day:
the savings account above forecasts +600.00 on each payday. A match the
bank transaction on the schedule's account is waiting for does not take the line out
of the other account's forecast. When the occurrence enters (on its due
date, with **Enter**, or with **Mark paid**), it becomes the split: the
savings account's register gets a pending +600.00 that counts in its
balance, and the savings account's own bank transaction matches it as it does any
split line. If an account a line names was closed since, entry leaves that
line out and puts its amount on an uncategorized line, which flags the bank
transaction for review once it matches.

On a fixed schedule sent lines and no amount, the amount becomes their
total. A planned occurrence matched before entry splits the bank transaction it
matches, pending or posted. A row you or an agent already categorized or
split is left as it is. Undoing the match puts an entered occurrence back as
it was, its account lines and their matches included; for a planned
occurrence it removes the split, first undoing any match of one of
its account lines. A split you made from the schedule's card is yours and
stays.

**When the amount differs** from the lines' total (`on_difference`):

| Choice | What happens |
| --- | --- |
| Leave it uncategorized (`uncategorized`, the default for a new split) | The lines stay as written and one more line carries the difference with no category. The bank transaction is flagged for review until you choose one, while **Flag bank-sync transactions with no category for review** (**Settings -> Categories**) is on. |
| Add it to a line (`line`) | The category line marked **Takes any difference** receives it. With no line marked, it goes to the largest category line in the row's direction. |
| Put it in its own category (`category`) | The lines stay as written and one more line carries the difference to the category `difference_target` names. |
| Ask me (`ask`) | An entered occurrence: the difference goes on one more uncategorized line, and the row is flagged for review while **Flag bank-sync transactions with no category for review** (**Settings -> Categories**) is on; edit the split to put it where it belongs. A planned occurrence's bank transaction is not split on its own: it gets a split card with the lines and the difference, to accept or edit. With the exact amount it is split. |

A new split starts with **Leave it uncategorized**. Marking a line, naming a
target, or a line that pays a loan makes it **Add it to a line** instead: the
difference on a loan payment made from the loan's terms goes to its interest line. A schedule that already
has lines keeps the choice it has. With no difference, no line is added.

Account lines keep their amounts and their matches. When an entered
occurrence's split has no category line to take a difference (a loan's zero
interest line is not written, for example), the schedule's lines still
decide: it goes on one more line to the category the line rule would pick
from them. Under those two choices, only a schedule with no category line at all
puts it on one more uncategorized line, flagged for review the same way; a planned
occurrence with only account lines gets a split card instead. A difference applied on its own shows in the row's history ("3.12 added to
Salary"). A line whose category or account was deleted, closed or changed
currency since, also gives the split card instead.

### Preview a match

Under [Needs attention](../../how-to/suggestions/#confirm-matches) the card says
what confirming records. In the register, point at **Recommended match**, or reach it
with Tab, and select it to open the same thing with its controls.

It starts with the difference and where it goes. For a deposit $6.40 under a
$3,200.00 paycheck: "$6.40 less than scheduled. Goes to: Salary". Then:

- The line that takes the difference, with its new amount and the scheduled
  one. A line added for it says **Added**.
- The other lines, behind their number: select **6 unchanged lines** to see them.
- The total, which is the bank's amount.

**Asks you where it goes** means the match writes no lines yet: a split card proposes
them afterwards. **Left to place** means no category line can take the difference.

To put this difference somewhere else, select **Change** and choose a category
before you confirm. It applies to this match only. Tick **Use this category from
now on** to make it the schedule's choice too.

An occurrence can be entered with a difference of its own, when its planned
amount is not the sum of its lines. If the bank's amount differs again, both go
on one line, and the card compares with the lines: "$480.00 more than the lines".
If you edited the entered split, your lines stay as they are.

A match with one category shows the category and the difference, without lines. If you
already chose a category for the bank transaction, it stays.

Over REST, `GET /matching/proposed` returns this as `difference_placement`,
`recorded_lines` and `recorded_category`. `GET /matching/{match_id}/preview` with
`difference_category` shows another choice, and
`POST /matching/{match_id}/confirm` takes `difference_category` and
`keep_for_schedule`. The MCP tools `match` and `decide_suggestion` take the same two.

### Loan payment lines from terms

For a [loan with terms](../../how-to/track-a-loan/), mark **From the loan's
terms** on the loan account line and its designated interest category line.
Enter amounts for both lines that together equal the payment toward the
loan. Keep escrow, insurance and other charges on their own lines.

When the occurrence enters, Purser uses the loan's balance dated that day
and its terms to divide the combined payment into principal and interest.
The bank transaction takes those saved amounts when it matches, with any difference
added to the interest line unless you chose otherwise. A planned occurrence matched before
entry uses the amounts in the schedule. **Mark paid** enters the occurrence
first, so it captures the same allocation. If a loan's terms are removed or
its interest category changes, entry uses the configured line amounts.

Over REST or in `create_schedule` and `update_schedule`, send
`"from_loan_terms": true` on the two lines.

## How much the amount may differ

When a bank transaction arrives for an occurrence, Purser matches it on its own when
the match is **certain**: the bank's text agrees ([Name the bank's
text](#name-the-banks-text)), the date is within `match_days` (0 to 5, default
3), the amount passes the schedule's **Amount may differ** option
(`amount_match`), and nothing else meets the same criteria:

| `amount_match` | The bank transaction's amount may differ by |
| --- | --- |
| `exact` | Nothing: the bank transaction has the occurrence's amount. The default for a **fixed** amount (a subscription, a rent payment). |
| `within` | At most `within_amount` (money) or `within_percent` of the scheduled amount; either one passing is enough. |
| `any` | Any amount. The default for an **estimated** amount (a utility, a paycheck, interest) and for a card payment sized from its statement. |

The form shows the option for both kinds, and switching a schedule between
fixed and estimated (or turning statement sizing on or off) moves it to the new
kind's default unless you choose another. A bank transaction whose text agrees but
whose amount the option does not allow waits as a card in **Needs
attention** with the badge **Amount differs**, or **Price changed** for a fixed bill (a manual transaction
has no such option or card: it matches a bank transaction of exactly its amount, see
[How a manual transaction finds its bank transaction](../../explanation/matching/#how-a-manual-transaction-finds-its-bank-transaction)).
With **Any amount**, a different charge from the same
payee that arrives inside the date window before the real one can match the
bill: for a payee that also sends other amounts (an employer that pays a bonus,
a shop you also buy from), choose **The amount above, give or take**.

Whether a certain match is confirmed on its own or waits for you is the
household's choice, not the schedule's: **Settings → General → When a bank transaction
arrives for something Purser already recorded** (`auto_match`), "Match on its
own when certain" (the default) or "Recommend (needs approval)". Under
Recommend every match waits as a card in **Needs attention**, whatever the
schedule's setting; a card the matcher would have confirmed says "A certain
match. Waiting for your approval because matching is set to Recommend.", and
switching back confirms those at the next matching pass. A match that is not
certain always waits.

Changing the setting decides the waiting cards of the schedule's planned
occurrences again at once: one that
now meets all three criteria is confirmed, and one they no longer support is
withdrawn. An occurrence already entered keeps the setting it was entered with. After you confirm a card of an `exact` schedule with two confirmed
matches, the card offers a tolerance: the smallest of 1, 2, 5, 10 or 25 % its
last differences fit, or, for an estimated amount, any amount. Over REST it is `amount_match`,
`within_amount`, `within_percent` and `match_days` on `POST /schedules` and
`PATCH /schedules/{id}` (a field the API does not know is refused);
agents pass the same arguments to `create_schedule` and `update_schedule`
(whose answer counts the cards it confirmed, `auto_confirmed`). A schedule an
agent proposes starts at its kind's default.

Every match made on its own in the last 7 days at another amount than the
scheduled one is listed under **Confirmed automatically** in Needs attention
(`GET /matching/auto-confirmed`), with the difference. **Send to review** (`POST
/matching/{match_id}/review`) undoes one: the bill is open again with the same
bank transaction proposed, and the matcher does not confirm it again; it is yours to
decide. It stays
yours when the bank replaces the row: a pending charge that posts, or a row
linked into a transfer, moves the card to the posted row or the transfer.

## Name the bank's text

Purser finds a scheduled transaction's bank transaction with three criteria:
the bank's text, the amount and the date. They are the last part of the
schedule's form, **How Purser matches it to a transaction**. The amount is
[How much the amount may differ](#how-much-the-amount-may-differ), and the date
is how many days it may be from the due date. This section is about the first.

A bank that prints "ACH DEBIT 0042 XSTRM MEDIA" for the subscription you called
"Example Streaming" never looks alike, so that bill comes back as a card every
month. **Bank text** says what to look for instead. The payee stays what the
transaction is called once it is matched.

| Bank text | `payee_match` | The bank's text agrees when |
| --- | --- | --- |
| **Looks like the payee** | `automatic` | It contains the schedule's payee as whole words ("ACME CLEANING SERVICE BILL PMT 0042" for "Acme Cleaning"). The default. |
| **Contains any of** | `contains` | Any text on your list is in it as whole words: `xstrm media` is in "ACH DEBIT 0042 XSTRM MEDIA", and `ridge` is not in "BRIDGE TOLL". |
| **Is exactly** | `equals` | Your one text is the bank's whole payee, or its whole description. |

A list holds up to 10 texts of up to 200 characters, so a biller that writes its
name three ways needs one schedule, not three. **Also inside a longer word**
(`anywhere`) finds a text the bank ran together with others: `wtrutil` in
"CTYWTRUTIL 8841". It needs at least four letters or digits, because a shorter
text is inside almost anything.

Upper and lower case, accents and punctuation are ignored on both sides. Once
you name a text it **replaces the payee**: a bank transaction without it never
matches on its own, even one that carries the schedule's exact payee, so write
the text the bank really prints. One at the scheduled amount and date is still
suggested, in case the bank changed its wording.

What a person calls one scheduled date does not change what is looked for: it is
always the schedule's payee or its texts.

A transfer usually has no payee. Purser then looks for the other account's name
in the bank's text. On the account the money reaches, a word such as "payment"
or "transfer" is enough too. You can name texts for a transfer the same way; for
a transfer that is already linked, Purser reads the original bank transactions.
A transfer without matching text leaves the payment open.

A one-word payee agrees with every bank transaction that contains that word:
"Uber" agrees with "UBER EATS". The amount still has to agree for the match to
be made on its own, but with **any** amount every charge does, so another charge
from that payee near the due date can match the bill. To narrow it, use **Is
exactly**, a longer text under **Contains any of**, or a limit on the amount.

A bank transaction with neither the bank's text nor the scheduled amount is not
suggested. You can still pick it yourself.

### Check it on recent transactions

**Recent bank transactions on this account** holds what you typed against the
last 180 days, before you save. Each line is marked as a match or says which of
the three differ, with a count of how many match. Each bank transaction is
compared with the due date nearest to it, as if the schedule had always
repeated, and an estimated amount with the estimate as it is now. A transaction
that has the right text, amount and date can still wait for you, when another
one has them too.

Over REST it is `POST /schedules/match-preview`, which takes the schedule's
fields and stores nothing:

```json
{
  "account": "assets.checking",
  "rrule": "FREQ=MONTHLY;BYMONTHDAY=15",
  "payee": "City Water",
  "amount": "-86.00",
  "amount_match": "within",
  "within_percent": "25",
  "payee_match": "contains",
  "payee_match_texts": [
    {"text": "city water"},
    {"text": "wtrutil", "anywhere": true}
  ]
}
```

It answers `rows` (each with `bank_text_agrees`, `amount_agrees`, `date_agrees`
and `matches`), `matched` of `scanned`, the `expected_amount` it compared with
and the `amount_low` and `amount_high` your tolerance accepts.

### Add a text after a match

When you match a bank transaction by hand, or confirm a suggested match, and the
schedule did not recognize the bank's text, Purser offers **Also match this bank
text next time**. The text offered is the first stretch of the bank's text with
no digits in it, since reference and store numbers change from one payment to
the next. It is a starting point: change it to the words that name the payee, then
choose **Add**. From "ACH DEBIT 0042 XSTRM MEDIA" the text offered is "ACH DEBIT",
which is in every direct debit, so you would write "XSTRM MEDIA". Adding it puts it
on the schedule's list. A schedule on **Looks like
the payee** moves to **Contains any of** with its payee as the first text (a
transfer without a payee, the other account's name).

Over REST the answer to the match carries `bank_text` (`schedule_id`, `accepted`
and `offer`), and `PATCH /schedules/{id}` with `add_payee_match_text` adds it.
Agents get the same from `match` and `decide_suggestion`, and add it with
`update_schedule`.

Saving a new payee or new texts decides the waiting cards of this schedule's
planned occurrences again at once, and withdraws those the criteria no longer
support; a card you sent back to review stays, and an occurrence already entered
keeps the texts it was entered with. `payee_match` and `payee_match_texts` are on
`POST /schedules` and `PATCH /schedules/{id}` (`"payee_match": "automatic"`
clears the list). Agents pass them to `create_schedule` and `update_schedule`,
and `list_schedules` shows them when they are set.

## Late bills

When an expected instance passes its date unmatched, Purser emits a
`bill.late` event. A purchase you (or an agent) entered in a register after
the fact, dated on or before the day it was entered, is the exception: the
bank usually posts it a day or more later, so it is late only once its date
is more than 7 days back (the entry match window, 5 days unless you changed it,
plus 2 days for the bank transaction to reach the feed) and its bank transaction has still not
matched it. An
entry dated ahead of the day it was entered, such as a one-off bill recorded
in advance, and a manual import's uncleared rows are late from the day after
their date, like a schedule's instance. Late bills surface three ways: the event stream (and any
webhook), the `whats_new` MCP digest, and **Late bills** at the top of the
[Needs attention](../../how-to/suggestions/#what-needs-your-attention) page
(and its preview on the Overview), where they count as problems. A late bill
the matcher has proposed a bank transaction for shows as that proposal's match card
under **Confirm matches** instead: accept it to mark the bill paid, or reject it
so that bank transaction is never proposed for the bill again. A purchase you entered
after the fact that has waited out those days is not a bill: it is listed
under **Unmatched entries**, with **Find transaction** and **Edit entry**.
So is a scheduled transaction entered on its due date (automatic entry)
that no bank transaction has confirmed after the same wait, on an account a
bank feeds: it is already in the register, and its bank transaction is what is
missing. A transfer you recorded as pending is listed there too, from the day
after its date.

What you entered yourself on an account with no bank feed, or on a loan or
property, is never late and is listed in neither place: no bank transaction has
to come for it, so your entry is the record. The same goes for a transfer you recorded between two such
accounts. A schedule's instance that nobody has entered or paid is a late bill
on any account.

### Act on a late bill

Each late bill's name opens it in its account's register, and the bill
carries its actions where it is listed:

- **Find payment** (**Find deposit** for income, **Find transfer** for a
  transfer), on an account with a bank feed. It lists that account's posted
  bank transactions that nothing else has matched, in the same direction, best
  first. Exact amounts come first, with agreeing payees ahead of the other
  rows. Then come other amounts with an agreeing payee, then the rest.
  Within each group the closest amount comes first, then the nearest date.
  Purser starts with the schedule's match window and looks within 30 days
  of the expected date if it finds no exact amount or bank transaction that
  meets the schedule's bank text rule.
  **Search more dates** takes the next step through 30, 90 and 365 days.
  When the two payee names start with the same word of five or more letters,
  the transaction can move up the list and the search can still widen.
  **Find transaction** uses the same search for an unmatched entry. Pick one
  to compare payee, date and amount with the bill, then
  **Link this payment**: your own link matches the bill however late the
  transaction is or however different its amount, and records the
  difference. What Purser matches on its own does not change.
- **Mark paid** (**Mark received**, **Record transfer**), on an account with
  no bank feed, where no bank transaction will come. Confirm the amount and
  the date it was actually paid; the planned occurrence becomes that posted
  transaction, both sides of a transfer together. The date is today or
  earlier. An account with a bank feed does not take it: the bank's own
  transaction would count the payment twice, so there you find and link it.
  On a loan or property with a bank feed that transaction need not come. If
  Find payment lists none, open the bill in the register and choose **Mark
  paid** there: it enters the bill as pending, which counts in the balance and
  leaves it open to a transaction the lender sends later.
  A planned occurrence with a proposed match does not take it either:
  confirm or reject the match first (422 `match_proposed`, with `match_id` and
  `posted_id`). Posting a planned transaction
  (`POST /transactions/{id}/post`) follows the same two rules, and is always
  refused on a loan or property with a bank feed.
- **Change expected date**: Today, Tomorrow, In one week or a date you
  choose, counted from the ledger day. It changes this payment only: the
  rest of the series keeps its dates, and the forecast and the dates Purser
  checks for a matching bank transaction follow the new one.
- **More**: **Skip this payment** (a repeating schedule; the confirmation
  names the next date in the series), **Cancel planned payment** (a
  one-time payment), **Edit schedule**, and **Remind me tomorrow**, which
  takes the bill off the list for the rest of the day and changes nothing
  else: its date, the forecast and matching are as before, and it is listed
  again tomorrow if it is still open.

If the bill closed while the page was open (a sync matched it, or
someone else acted first), the action changes nothing and the page says what
happened to it.

Over REST these are `GET /expected/{transaction_id}` (the row, the next
date in its series, and what happened to it once it is no longer open), `GET
/expected/{transaction_id}/candidates` (`days` sets the search window; the
answer's `wider_days` is the next value) and `POST
/expected/{transaction_id}/link`, `/settle`, `/reschedule`, `/skip` and
`/remind`. A request for a row that is no longer open answers `409` with
`detail.code` `expected_settled` and a `resolution`. An agent uses
`payment_candidates` and `match`, `settle_expected`, `reschedule_expected`,
`skip_instance` and `remind_tomorrow`; `needs_attention` names the call for
each item.

## Low-balance warnings

In the Purser UI, open **Account options** and choose **Set minimum balance…**
for a checking, savings or cash account, or **Set credit limit…** for a card.
The balance chart draws the threshold as a dotted line. The lowest balance
or most owed shows how far it goes below the minimum or above the limit.
Each night Purser checks the point forecast and sends `forecast.shortfall`
for the first breach in the next 30 days. Use **Clear** in the same settings
panel to stop the warning. See [Shortfalls](../../explanation/forecasting/#shortfalls)
for REST and MCP settings.

## Detected schedules

Purser also proposes schedules it finds for you. Every night (and on `POST
/schedules/detect` / MCP `detect_schedules`) it scans your history per account
and counterparty — a payee for ordinary bills, the other account for transfers
such as card payments, loan payments and contributions — and each recurring
pattern becomes a **suggestion** in the [suggestions inbox](../../how-to/suggestions/)
with the evidence attached: the occurrences, the cadence it found (weekly,
every two or four weeks, semi-monthly, monthly, every two/three/six months, yearly), how
regular the gaps were, and how steady the amount was. A varying amount is not a
veto — card payments that swing threefold are still monthly; they come through
as `estimated` (paying the card's balance when the counterparty is a card). A
single skipped month is tolerated; a pattern that stopped is not proposed.
The draft is an amount and a day the bill had: a steady amount is the latest
charge, a varying one the average of the last three, and a month-end bill the
last day of the month. Lapsed detector cards are hidden and withdrawn on the next scan. A changed
latest amount after a stable history is shown explicitly for verification;
opposite-sign histories do not form a single schedule. See the
[safeguards](../../how-to/suggestions/#detection-safeguards) for the evidence rules.

Adding a **credit card or loan** account triggers the same scan for payments to
it right away (`source = account_added`). Detected patterns **never
auto-activate** — accepting the suggestion is the only path to
an active schedule, and rejecting one is remembered.

## Price changes

`list_recurring` is the subscription radar: every active outflow schedule with
an honest monthly-equivalent total (annual and semi-annual bills normalized),
its next due date, and its last price change, all computed server-side — never
sum the rows yourself. A schedule you accepted from a suggestion is as active
as one you created: its `source` (`manual`, `detected` or `agent`) only records
where it came from. Patterns still waiting for your decision are not listed;
`suggestions_open` counts them, and they live in the
[suggestions inbox](../../how-to/suggestions/). In MCP Apps hosts the recurring
widget shows that count as a footer. A confirmed charge at a new amount lands
in that price history, so "what am I paying, and what changed?" is one tool
call. Purser emits a `recurring.price_changed` event when a recurring amount
changes: an estimated schedule's estimate moves after a confirmed match, or a
fixed schedule's amount is updated to a new price.

### A fixed amount at a new price

A schedule with a **fixed** amount matches on its own only at that amount
(`exact`, unless you chose another option). A charge at a new price waits as a
card under **Confirm matches** with the badge **Price changed**: confirming it
matches the bill and offers to make the new price the schedule's amount
(**Update the schedule**). Updating a fixed amount, there or in the form, emits
`recurring.price_changed` (`fixed: true`). Agents confirm the card with
`decide_suggestion` and set the amount with `update_schedule(amount=...)`. A
schedule whose amount really varies should be `estimated` instead; see
[How much the amount may differ](#how-much-the-amount-may-differ).

The same holds for a scheduled **transfer** (a loan or card payment, a
contribution), whether it waits for the bank or was already posted on its
date: a bank payment of a different amount ("482.55" against "482.04") is a
card under **Confirm matches**, and so, for a payment to an account with
no bank feed or to a loan or property, is one at the scheduled amount whose
payee or date keeps it from joining on its own (or any such payment while
matching is set to **Recommend**). Confirming it records
the payment at the bank's amount, once on each account; with a feed on both
accounts the other account shows it when its own bank transaction arrives. A loan or
property follows the balance its feed reports, so it never waits for a transaction
of its own: like an account with no bank feed, it shows the payment at once,
and the lender's transactions never take the payment's place (one of exactly that
amount joins it). To such an account the card shows at once; with a feed on
another kind of account it waits a few days for that account's own bank transaction.

With a feed on both accounts, the **first bank transaction that fits** a scheduled
transfer matches it, from either account, whether it arrives before or
after the payment's date: an autopay the card issuer reports before the
paying bank is matched at the issuer's amount, and the paying
bank's transaction joins it when it arrives, so the payment counts once. "Fits"
means the schedule's own settings: the amount match, the payee, and
`match_days`. When the schedule has no payee, the bank text must say it is
this transfer: on the account the money goes to (the card), a payment or
transfer word ("AUTOPAY PAYMENT - THANK YOU") or the other account's name;
on the account the money comes from, the other account's name, because a
checking account carries "PAYMENT" debits for every bill. Name the card
account the way your bank does, or set the schedule's bank text rule, to
let the paying bank's transaction match it first too. A bank transaction outside the
amount match or the days is a card under **Confirm matches**; one still pending at the
bank, or one whose category you chose yourself, is a card too. Under
**Recommend** every first row is a card.

See the
[MCP tool catalog](../../reference/mcp-tools/) for `list_recurring`, `create_schedule`,
`update_schedule`, `end_schedule`, `skip_instance`, `override_instance`,
`reset_instance` and `record_statement_balance`.

Recurrence detection counts each correction chain once, using its latest
replacement. Editing a posted bank transaction does not double its amount in
the history, whether the correction was made by a person, an agent or a rule.


## Known and estimated payments

`≈` before an amount means it is an estimate. The schedule decides that until
one payment has an amount of its own:

| This payment's amount | Marked |
| --- | --- |
| is the schedule's fixed amount | no |
| is worked out by the schedule (the last amount, an average, a card's balance or its open statement) | `≈` |
| is what a card's [closed statement](#card-payments-from-the-statement-cycle) still asks for | no |
| is a card's minimum due that you typed | no |
| was set by you or your agent | no |
| was confirmed from a bill or a paystub, and has not changed since | no |
| came from a [card statement](#card-statement-balances) recorded for it | no |

Point at an amount with `≈`, or tap it on a touch screen, to see where it comes
from: "Average of the last 6 statements", or "25.00 charged so far, plus 80.00 a
day until Jan 20". Tab reaches it too. The words leave their figures out when the
figures have moved on since the amount was last worked out. The API sends them
as `amount_source` beside `amount_estimated`.

The **Bills & income** list shows the next payment's amount, marked the same way.
A payment you entered keeps the mark it had until its bank transaction arrives
or you set its amount.

Moving a payment's date or changing its category leaves the amount's mark as it
was. A date is an estimate, and reads "around Jan 20, 2027", only when the
schedule's timing varies and nobody set or confirmed that date. A schedule's
`date_type` (MCP `date_mode`) is still accepted and has no effect.

On **Bills & income**, **Match awaiting review** on an occurrence is a proposal, while **Matched actual** identifies
a linked posted transaction. A link to a pending bank entry is labelled
separately. **Evidence** opens the note someone left on the occurrence, with its
source and the original estimate.

A pattern Purser detected is only a
guess while it waits as a suggestion; once you accept it, its schedule's fixed
amount is known, exactly like a schedule you created, and an exact
match is confirmed on its own.

Use **Update evidence…** in an occurrence's **⋯** menu on Bills & income to change one dimension. The REST
operation is `PATCH /schedules/instances/{transaction_id}/certainty`; the MCP
tool is `update_occurrence_certainty`. For example, a paystub can confirm this
paycheck's amount without changing the date or confirming next month's pay:

```json
{
  "amount": {
    "state": "confirmed",
    "value": "2150.00",
    "source": "payroll",
    "as_of": "2026-11-15",
    "note": "Net amount on this occurrence's paystub"
  }
}
```

In the app, **Known** is `confirmed` and **As the schedule says** is
`estimated`: it keeps your note and leaves the mark to the schedule.

Omit `value` to keep the current amount or date. Omit the other dimension
entirely to leave it alone. Every change needs a source, as-of date and evidence
note. `history` can support an estimate but cannot confirm an obligation.
Confirmation never creates a posted transaction. Set one payment's amount only
when it is known. For a guess, change how the schedule estimates its amounts.

Confirmed dimensions survive automatic estimate refresh. Reset returns the
occurrence to its rule but retains the original and superseded evidence. The
original snapshot stays available after edits (an edit to a posted payment too,
which also stays on its schedule), refreshes, matching and unmatching;
older occurrences migrated into this feature are labelled **First retained
snapshot**, because their earlier estimates were not recorded.

Read full details with `GET /schedules/instances/{transaction_id}/certainty` or
MCP `get_schedule_occurrence`. Schedule detail also returns its most recent 50
matched occurrences. Actual amount and timing differences are computed against
the original; positive timing variance means later. For a card payment, recording
a statement confirms only its amount. Unmatching preserves that evidence; reset
explicitly hands it back to the rule.

An ambiguous candidate never resolves automatically. Neither does an
estimate when the bank's text, amount or date does not meet the schedule's
criteria. Accept or reject the match proposal, or explicitly match the occurrence to the correct
posted transaction. The posted movement replaces its forecast contribution, so
it is counted once. Pending-review proposals retain the existing per-account
forecast treatment; rejecting them restores the expected contribution.


## Evidence on projected slots

A projection beyond the materialization window (60 days unless changed) has no
row on Bills & income yet. When its bill is already in hand, an agent or a
script records that through the API below, which keeps the amount and date
unchanged. In the app, wait until the occurrence appears.

REST: `GET` or `PATCH /schedules/{schedule_id}/occurrences/{occurrence_date}/certainty`.
MCP: pass `schedule_id` and `occurrence_date` to `get_schedule_occurrence` or
`update_occurrence_certainty`, instead of `transaction_id`. Forecast detail
includes that address in `certainty.slot`. For example:

```json
{
  "schedule_id": "00000000-0000-4000-8000-000000000001",
  "occurrence_date": "2027-02-01",
  "amount": {
    "state": "confirmed",
    "source": "invoice",
    "as_of": "2026-11-15",
    "note": "February invoice received"
  }
}
```

Omit `value`. A slot address rejects a different amount or date even after the
slot materializes; use the existing transaction endpoint for an intentional
value edit. One slot's confirmation never confirms the following slot.

The first annotation saves a **First retained snapshot** with its real capture
time. Evidence, attribution and history follow the slot into materialization and
rematerialization. If a rule changes the calculated value, the earlier evidence
stays visible, with its previous value, and the schedule says again whether the
current amount is an estimate.
`{"clear": ["amount"]}` removes the evidence without
changing the amount; superseded evidence remains in the REST detail's history.
