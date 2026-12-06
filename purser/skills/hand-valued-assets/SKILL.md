---
name: hand-valued-assets
description: >-
  Keep the value of a house, a car or another asset Purser cannot price
  itself (an account of type property): record a change in value, set the
  value from an appraisal or estimate, record money put in (the purchase price,
  an improvement), link the mortgage or car loan, flag a value that goes stale,
  and record a sale or write-off. Use when the user gives a new value for an
  asset, asks what their house or car is worth in Purser, or sells one.
license: PolyForm-Noncommercial-1.0.0
---

# Purser: hand-valued assets

A hand-valued asset (an account of type `property`: a house, a car) is a
ledger. Its value is the sum of its entries, and a change in value is one
entry. Amounts are decimal strings. Every write below needs the `write`
scope; `list_accounts` shows each asset's value, `gain` and `money_put_in`.

## A change in value

`record_value_change(account, as_of, amount, note=...)` with a signed amount:
`"25000.00"` gained, `"-4000.00"` lost. Backdating is allowed.

## A value instead of a change

When you have a figure ("the appraisal says 612,500"), call
`reconcile_account(account, as_of, statement_balance=<the value>,
note=<where it came from>)`. It posts the difference between the figure and
the value on that date, on any date. A value moves every later day, so enter a
history of values oldest first: entered newest first, today's value ends up
off by the earlier differences (`balance_today` in the answer shows it).

A scheduled update (a monthly estimate, say) passes `reference` to
`record_value_change` (for example `valuation-2026-12`) or relies on the
same-date reconcile, so a retry posts nothing.

## Corrections

A wrong change is undone with `reverse_value_change(transaction_id)`, never
`update_transaction`.

## Loans work the same way

A loan is a ledger too. `record_value_change` moves its balance in ledger sign
(`"300.00"` owed less, `"-120.00"` interest added), and `reconcile_account`
sets it to the balance the lender states, owed as a positive figure. A loan with
a lender feed follows the lender: each sync posts a "Balance the lender
reported" row for any difference, so an entry made there is kept but brought
back to the lender's figure by the next sync on or after its date.

## Money put in is not a gain

What was paid is money put in: `record_value_change(account, as_of, amount,
kind="capital")` for the purchase price or an improvement paid in cash. One
paid from a tracked account is a transfer to the asset instead.

## Describe and link the asset

- `update_account(account=<the asset>, asset_kind="car")` says what an asset
  is.
- `update_account(account=<the loan>, secured_by=<asset path>)` links a
  mortgage or car loan; `list_accounts` then shows the asset's `equity`.
- `update_account(account=<the asset>, revalue_after_days=35)` asks Purser to
  flag an asset whose value goes 35 days without an update:
  `whats_new` (`stale_assets`) and `list_accounts` (`value_stale`) name it
  until a value is recorded.

## Selling or writing off

1. Convert the bank's proceeds deposit (and any loan payoff) into transfers
   from the asset first (`update_transaction(transaction_id,
   category="[<asset path>]")`).
2. `dispose_asset(account, as_of, note, dry_run=true)`. Read `value_before` and
   `gain` back to the user. A `value_before` equal to the whole value means no
   proceeds were recorded: a write-off.
3. On their OK, call it again without `dry_run`.

## When Purser asks first

`dispose_asset`, and a `reconcile_account` that would post an adjustment, are
writes the person can ask Purser to confirm with them first. With "Ask me
before" on, Purser shows them the question in your app. A declined write
answers `{"declined": true, "answer": "decline" | "cancel", "message"}` with
nothing written: tell the person, and do not retry. A dry run never asks.
