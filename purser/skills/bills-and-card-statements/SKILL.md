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
license: AGPL-3.0-only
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
  editing its payee or memo (`update_schedule`).
- `create_transaction` with `status="expected"` for a one-off bill you expect
  to see at the bank.

Write directly when the user asked you to record the bill. When you noticed a
pattern on your own, pass `propose=true` to `create_schedule` so it lands as a
suggestion card for the human to decide.

## A bill that varies on purpose

Utilities, paychecks, interest and card payments differ a little every time,
so each match waits for review. When the user says "always accept X" or
"accept it within 5%", call:

- `update_schedule(schedule_id, auto_confirm="within", auto_confirm_percent="5")`
- or `auto_confirm_amount="10.00"` for an amount tolerance, or
  `auto_confirm="any"` for any amount;
- `auto_confirm_days` (0 to 5, default 3) is how far the date may move.

It confirms the schedule's matching bank rows from then on, and the waiting
ones at once (`auto_confirmed` counts them). A bank row whose payee differs, or
one with an equally likely rival, still waits for review. Set a rule only when
the user asks; `auto_confirm="ask"` turns it off.

## A fixed bill at a new price

A schedule with a fixed amount (a subscription, say) is matched whatever its
bank row's amount. When its latest charges agree on a new price ("15.99 to
17.99"), a `kind='price_change'` suggestion appears
(`list_suggestions(kind="price_change")`). Tell the user;
`decide_suggestion(suggestion_id, decision="accept")` sets the schedule's
amount to the new price, and `decision="reject"` dismisses that price.
`update_schedule(schedule_id, on_price_change="ask")` (or `"ignore"`, or
`"alert"`, the default) changes what a new price does for that schedule, only
when the user asks. A bill whose amount really varies should be `estimated`
instead (`amount_type`).

## A card statement email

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
`whats_new` reports it. `min_balance=""` clears it. A card is negative when
owed, so "past $4,500 owed" is `"-4500.00"`.

## Bills that did not arrive

`list_unmatched(direction="expected")` lists the expected rows with no bank
row; the late ones carry `late=true`. A one-off bill you recorded ahead is late
from the day after its date. A purchase entered after the fact (dated on or
before the day it was entered) is late only once its date is more than 7 days
back, since its bank row can still arrive; go by `late`, not by `aging_days`.
A row with `proposed_posted_id` already has a proposed bank
row: confirm it with `match(expected_id, posted_id)` (or decide its `match`
card with `decide_suggestion`). `skip_instance(transaction_id)` is "not this
month": the occurrence is voided and does not come back.
