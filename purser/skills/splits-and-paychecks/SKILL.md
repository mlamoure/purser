---
name: splits-and-paychecks
description: >-
  Split one bank transaction across several categories and accounts in
  Purser, Quicken style: a paycheck's gross pay, taxes, benefits and 401(k)
  deferral, or a store run that was half groceries and half household. Covers
  matching an account line to that account's own bank transaction so nothing counts
  twice, matching one contribution with several paychecks' lines, undoing
  a split, "split like last time" suggestions, and the income categories for
  an employer's match and for gifts. Use when the user asks to split a
  transaction, record a paycheck stub, decide a split suggestion, or match
  split entries.
license: PolyForm-Noncommercial-1.0.0
---

# Purser: splits and paychecks

A split keeps the bank's transaction and its amount, and spreads that amount over
lines. Amounts are decimal strings in the row's sign (negative is money out).
Splitting needs the `write` scope. A split is never a transfer.

## Split a row

1. Find the row (`search_transactions`, or the id the user gave you).
2. Build the lines: `{category, amount, memo?, tags?, backing_ids?}`. `category` is a
   category path (`expenses.taxes.federal`) or an account in brackets
   (`[assets.retirement_401k]`) for money that went to another account. The
   amounts are in the row's sign and must add up to the row's amount exactly.
   `tags` (names from `list_tags`) are for that line alone, such as the one
   reimbursable item on a receipt; a tag for the whole transaction goes on with
   `set_tags`. When you replace lines and leave `tags` out, each line keeps
   those of the line it replaces; `[]` removes them.
3. Run `split_transaction(transaction_id, lines, dry_run=true)` first. For each
   waiting `[account]` line the result lists exact-amount bank transactions on that
   account. When the account's feed already has the contribution, pass its
   id as the line's `backing_ids`: the line and the bank transaction are matched, so
   it is not counted twice (several may match one line, a feed that
   sends one per fund; their total is the line's amount with the sign
   flipped).
4. Show the human the lines, then call `split_transaction(transaction_id,
   lines)` without `dry_run`. A posted row's split gets a new id
   (`transaction_id` in the result).

`get_transaction(transaction_id)` shows a split's lines in the same shape;
`unsplit_transaction(transaction_id)` removes it (refused while a match
covers one of its lines: `unmerge` first). A manual transaction can have
account lines while it waits for its bank transaction. A pending split carries when
Purser links its posted row. Set `takes_difference: true` on one category
line to give it any amount difference, or leave it unset to use the largest
category line in the transaction's direction. Account lines retain their
amounts and clearing state.

## Split entries: when the contribution arrives later

An `[account]` line is a **split entry**: the account counts it at once, and
`get_transaction` marks it `unbacked: true` until that account's own bank transaction
matches it. Then the bank transaction is the record in that account's register, on the
bank's date, listing the entries it covers (`merge` on it), and the
entry has a `merge_id`.

- **One bank transaction for one entry.** Purser matches it on its own when it is certain
  (exactly one of exactly the line's amount, within 7 days before to 14
  days after the split; among identical paychecks from one payer the oldest
  entry first); `whats_new` reports those as `splits_backed`, and
  `splits_unattached` the ones taken back because the bank transaction turned out to be
  one side of a transfer. Anything less certain is a `kind='split_backing'`
  suggestion: `decide_suggestion(suggestion_id, decision="accept")` matches
  them, `decision="reject"` remembers it is not the line's. Show the human
  the bank transaction and the line before accepting.
- **One bank transaction for several entries** (a regular paycheck and a bonus check paid
  the same day, and the plan sends one contribution for both). Purser
  never matches this itself. `needs_attention` lists, per account (type
  `split_entries`), the `combinations` the evidence supports: one bank transaction
  and two or more waiting entries, each dated so the bank transaction is within 7
  days before to 14 days after it, that sum exactly to it. Each shows the bank
  transaction (`row`), the `entries` (with `days_from_row`), their `total`, the
  `difference` (0) and `same_payee`. Show the human that evidence, then
  `merge_split_entries(entries=[{transaction_id, line}, ...],
  row_ids=[<the row's transaction_id>], dry_run=true)`, show the result,
  and call it again without `dry_run`. An account whose entries and bank transactions
  add up to no combination is not listed: the human can still name the
  entries a bank transaction covers, and the same call matches them. The
  entries and the bank transactions must total exactly the same; a rounding difference
  stays an explicit line on the split.
- **Undo.** `unmerge(merge_id)` gives the bank transaction its category back and the
  entries wait again. An automatic match undone is never made again on its
  own, so only undo when the human says it was wrong.
- **The bank transaction will never come.** When the human says the account's feed does
  not send these contributions, or the entry is history from before the
  feed, `keep_split_entries(entries)` stops the entries waiting. Such an
  entry is never in `needs_attention`: `get_transaction` marks its line
  `no_counterpart: true` (more than 14 days old, and no bank transaction fits it
  alone or in a combination), and the Purser UI lists it under the
  account's reconciliation with Keep. Nothing changes in the balances.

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

## A paycheck every month: lines on its schedule

A schedule can carry the lines, so each paycheck it matches is split on its
own. In one call: `update_schedule(schedule_id, lines=[...])` (the same line
shape, no `backing_ids`), or `update_schedule(schedule_id,
lines_from=<transaction id>)` to copy a paycheck the human already split. When
the deposit differs from the lines' total, `on_difference` decides:
`uncategorized` (default: an extra line with no category, so the paycheck asks
for review until someone gives it one), `line` (onto the line
`difference_target` names, else the largest line in the deposit's direction,
usually gross pay), `category` (an extra line to the category
`difference_target` names) or `ask` (a `kind='split'` card with the lines and
the difference, to decide as below). Do not choose for the human: leave it
unset unless they said where the difference goes. A line marked
`takes_difference`, a named target or a loan payment makes the default `line`.
`lines=[]` removes them.
Undoing the match removes the split again.

## "Split like last time"

When a new bank transaction arrives from a payee a person or agent split before, for
a similar amount (the closest split, within 25%), Purser offers a `kind='split'` suggestion (`list_suggestions(kind="split")`).
Decide it with `decide_suggestion(suggestion_id, decision="accept")`, or
`decision="edit_then_accept"` with `edits={"lines": [...]}` (the same line
shape as `split_transaction`) when the amounts changed. Never apply one the
user did not ask for. `decision="reject"` with `reject_scope="counterparty"`
means never suggest it for this payee on this account again.

## Not a split

A brokerage account's buy or sell row is not split: it is marked a securities
trade (the brokerage-holdings skill).
