---
name: bills-and-card-statements
description: >-
  Record bills and card statements in Purser and keep them in step with the
  bank: turn a bill email into a scheduled or expected transaction, let a bill
  that varies on purpose (a utility, a paycheck, interest, a card payment)
  confirm itself within a tolerance, update a fixed bill whose price changed,
  set a card payment to a statement balance, and warn when an account will
  run low. Use when the user forwards a bill or card statement email, says "always accept X" or "accept it within 5%", asks
  about a subscription's new price, or asks to be warned before an account
  goes under an amount.
license: PolyForm-Noncommercial-1.0.0
---

# Purser: bills and card statements

Purser's schedules are the recurring bills, paychecks and transfers behind the
forecast. Each occurrence is an expected transaction that the matcher pairs
with the bank's row when it arrives. Amounts are decimal strings; negative is
money out. Every tool below that changes something needs the `write` scope;
without it, tell the human the figures instead of changing anything.

## A bill email

Purser never parses email server-side. Read the email yourself and call:

- `create_schedule` for a bill that recurs: it takes `payee` (who is paid) and
  an optional `memo`. Its `name` is derived from them, so rename a bill by
  editing its payee or memo (`update_schedule`). A bill with a last payment
  takes `ends_on` (a date, inclusive); one that happens once on a known day
  takes `once=true` and `dtstart` instead of `rrule`. Never write `UNTIL` or
  `COUNT` into the rule yourself.
- `create_transaction` with `status="expected"` for a one-off bill you expect
  to see at the bank. It matches the bank's row of exactly that
  amount on that account, dated within the household's entry match window (5
  days either way unless changed), whatever either payee says, so record the
  amount the bank will post; `payee` is optional. A bank row of another amount
  is never matched to it on its own (`match` pairs the two by hand).

Write directly when the user asked you to record the bill. When you noticed a
pattern on your own, pass `propose=true` to `create_schedule` so it lands as a
suggestion card for the human to decide.

## A bill that varies on purpose

Utilities, paychecks, interest and card payments differ a little every time.
A schedule matches only the exact amount by default, so each such match waits
for review. When the user says "always accept X" or "accept it within 5%",
call:

- `update_schedule(schedule_id, amount_match="within", within_percent="5")`
- or `within_amount="10.00"` for an amount tolerance, or
  `amount_match="any"` for any amount;
- `match_days` (0 to 5, default 3) is how far the date may move.

A bank row matches on its own when it meets all three of the schedule's
criteria (the bank's text, the amount, the date) and nothing else does. The
waiting ones that now do are confirmed at once (`auto_confirmed` counts them),
unless the household's matching option is Recommend (then every match waits).
With `any`, another charge from the same payee near the date can match, so
prefer `within` for a payee that sends other amounts. Set a tolerance only when
the user asks; `amount_match="exact"` goes back.

A bank row whose text does not have the schedule's payee as whole words waits
with `draft.reason` = `payee`. When the user confirms it, the answer offers the
bank's text; `update_schedule(schedule_id, add_payee_match_text=...)` adds it,
and the next one matches on its own.

## A fixed bill at a new price

A schedule with a fixed amount (a subscription, say) matches on its own only
at that amount (`amount_match="exact"`, its default). A charge at another
amount waits as a `kind='match'` suggestion with `draft.reason` =
`price_changed`. Tell the user; when they confirm it,
`decide_suggestion(suggestion_id, decision="accept")` confirms the match, and
if the price really changed, `update_schedule(schedule_id, amount=...)` makes
the new amount the schedule's. A bill whose amount really varies should be
`estimated` instead (`amount_type`), which matches any amount by default.

## A card statement email

Record the statement against a planned payment. Schedules enter their
occurrences on the due date by default. Once the payment has entered the
register, use the transaction's Edit or Void action to correct it.

For "statement balance $8,347.00, payment due Oct 19", call
`record_statement_balance(statement_balance, account, due_date)` with the
figure as printed and the card's account (`minimum_due` too when the statement
shows it). It sets that card payment to the statement balance (card-payment
schedules otherwise estimate from the card's current balance) and keeps the
statement on it.

## Low-balance warnings

For "warn me if checking goes under $500", call
`update_account(account, min_balance="500.00")`. Purser's nightly scan then
emits `forecast.shortfall` when the next 30 days project below that floor, and
`whats_new` reports it. `min_balance=""` clears it. To set a card's limit, call
`update_account(account, credit_limit="10000.00")` with a positive amount in
the account's currency. The same event reports a projected over-limit card
with `threshold_kind="credit_limit"`. Use `credit_limit=""` to clear the limit.

## Bills that did not arrive

`list_unmatched(direction="expected")` lists the expected rows with no bank
row; the late ones carry `late=true`. A one-off bill you recorded ahead is late
from the day after its date. A purchase entered after the fact (dated on or
before the day it was entered) is late only once its date is more than 7 days
back (the entry match window plus 2 days), since its bank row can still
arrive; go by `late`, not by `aging_days`.
A row with `proposed_posted_id` already has a proposed bank
row: confirm it with `match(expected_id, posted_id)` (or decide its `match`
card with `decide_suggestion`). `skip_instance(transaction_id)` is "not this
month": the occurrence is voided and does not come back.

A late row's `attention` says how `needs_attention` lists it: `late_bill`,
or `unmatched_entry` for a purchase recorded after the fact. For either,
`payment_candidates(transaction_id)` lists the bank rows that could match
it, best first (`days` = its `wider_days` searches more dates); compare
payee, date and amount with the user, then `match`. On an account with no
bank feed no row will come: `settle_expected(transaction_id, amount, date)`
records what was actually paid. `reschedule_expected(transaction_id, date)`
moves one payment's expected date and leaves its series, and
`remind_tomorrow(transaction_id)` takes it off the attention list until the
next day without changing anything else.
