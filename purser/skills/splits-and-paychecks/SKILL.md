---
name: splits-and-paychecks
description: >-
  Split one bank transaction across several categories and accounts in
  Purser, Quicken style: a paycheck's gross pay, taxes, benefits and 401(k)
  deferral, or a store run that was half groceries and half household. Covers
  backing an account line with that account's own bank row so nothing counts
  twice, undoing a split, "split like last time" suggestions, and the income
  categories for an employer's match and for gifts. Use when the user asks to
  split a transaction, record a paycheck stub, or decide a split suggestion.
license: AGPL-3.0-only
---

# Purser: splits and paychecks

A split keeps the bank's row and its amount, and spreads that amount over
lines. Amounts are decimal strings in the row's sign (negative is money out).
Splitting needs the `write` scope. A split is never a transfer.

## Split a row

1. Find the row (`search_transactions`, or the id the user gave you).
2. Build the lines: `{category, amount, memo?, backing_ids?}`. `category` is a
   category path (`expenses.taxes.federal`) or an account in brackets
   (`[assets.retirement_401k]`) for money that went to another account. The
   amounts are in the row's sign and must add up to the row's amount exactly.
3. Run `split_transaction(transaction_id, lines, dry_run=true)` first. For each
   unbacked `[account]` line the result lists exact-amount rows on that
   account. When the account's feed already has the contribution, pass that
   row's id as the line's `backing_ids` so it is not counted twice (several
   rows may back one line; their total is the line's amount with the sign
   flipped).
4. Show the human the lines, then call `split_transaction(transaction_id,
   lines)` without `dry_run`. A posted row's split gets a new id
   (`transaction_id` in the result).

`get_transaction(transaction_id)` shows a split's lines in the same shape;
`unsplit_transaction(transaction_id)` removes it and restores every backing
row. The bank's own pending row is split only after it posts.

## When the contribution arrives later

An `[account]` line can stay unbacked (`get_transaction` marks it
`unbacked: true`). When that account's row arrives, Purser offers it as a
`kind='split_backing'` suggestion (`list_suggestions(kind="split_backing")`):
`decide_suggestion(suggestion_id, decision="accept")` attaches it,
`decision="reject"` remembers it is not the line's row. Show the human the
row and the line before accepting. Only if the household turned automatic
attach on (Settings, `split_backing_auto_attach`) does the sync attach a
certain row by itself; `whats_new` then reports those as `splits_backed`, and
`splits_unattached` the ones taken back because the row turned out to be one
side of a transfer: tell the human either way. To attach or detach a row yourself, call `split_transaction` with
the same lines and the changed `backing_ids`: no correction is written and the
split keeps its id. A row you detach is never attached to that line again
automatically, so only detach when the human says the attach was wrong.

## A paycheck

A deposit of `2500.00` from a gross of `4000.00` is split into
`income.salary` `4000.00`, the taxes and benefits as negative expense lines,
and the 401(k) deferral as an `[account]` line to the plan (`-600.00`; the
plan account then shows `+600.00`). The employee's own deferral is that
`[account]` line. The employer's match shows up on the plan account itself
and is categorized `income.employer_contributions` there (with
`update_transaction(transaction_id, category="income.employer_contributions")`
when the feed brings it uncategorized).

Employer plan money (a 401(k) or 403(b) match, profit sharing, HSA
contributions) is `income.employer_contributions`; a gift received (a
relative's deposit into a child's education account, for instance) is
`income.gifts`.

## "Split like last time"

When a new bank row arrives from a payee whose last split a person or agent
made, Purser offers a `kind='split'` suggestion (`list_suggestions(kind="split")`).
Decide it with `decide_suggestion(suggestion_id, decision="accept")`, or
`decision="edit_then_accept"` with `edits={"lines": [...]}` (the same line
shape as `split_transaction`) when the amounts changed. Never apply one the
user did not ask for. `decision="reject"` with `reject_scope="counterparty"`
means never suggest it for this payee on this account again.

## Not a split

A brokerage account's buy or sell row is not split: it is marked a securities
trade (the brokerage-holdings skill).
