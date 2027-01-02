---
title: Split a transaction
description: Spread one bank transaction over categories and accounts the way Quicken does — a paycheck's gross pay, taxes, benefits and 401(k) contributions — match account lines to their own bank transactions, match one contribution with several paychecks, and remove a split.
---

A **split** spreads one bank transaction over several **lines**. Each line is a
category or another account, and the lines add up to the row's amount. The
commonest case is a paycheck: the bank shows one net deposit, but it is gross
pay minus taxes and benefits, minus the 401(k) contributions that went to the
401(k) account, and sometimes minus the part that landed in a second bank.

The row keeps the bank's exact amount. Each category line counts under its
category in spending reports; each account line is money that went to (or
came from) that account, so it shows in that account's register and is never
spending. A split is never a transfer. For the ledger model behind it see
[Split transactions](../../explanation/ledger/#split-transactions).

## The lines

A line is `{category, amount, memo, tags, backing_ids}`:

- `category` is a category path (`expenses.taxes.federal`) or an account in
  brackets (`[assets.retirement_401k]`). It can be any category, the
  uncategorized placeholders included, or any other open account — never the
  row's own account.
- `amount` is the line's share of the row's amount, **in the row's sign**:
  negative is money out of the row's account. The lines must add up to the
  row's amount exactly; there must be at least two and at most 50, and none
  may be zero.
- `memo` is optional text for the line, up to 500 characters.
- `tags` are the line's own [tags](../../how-to/search-transactions/#tag-your-transactions),
  by name or id, for a tag that belongs to part of the transaction. Each must
  exist already. Leave `tags` out to keep the ones the line has; `[]` takes
  them off. The agent's `split_transaction` takes `tags` in the same way, by name.
- `backing_ids` (account lines only, at most 50 across the split) — see
  [Match an account line](#match-an-account-line).

A paycheck that deposited `2500.00` into checking:

| Line | Amount |
| --- | --- |
| `income.salary` (gross) | `4000.00` |
| `expenses.taxes` | `-900.00` |
| `[assets.retirement_401k]` | `-600.00` |
| **Total** (the deposit) | `2500.00` |

Checking keeps `+2500.00`; the 401(k) account shows `+600.00` at once (the
line is a **split entry** there); spending reports count `900.00` of taxes
and `4000.00` of salary.

## Split in the app

In an account register, choose **Split…** from a row's more-actions menu
(**⋯**); a row that is already split opens from its **Split** button. Pick a category or an
account for each line (accounts are in the picker's Transfers group), type
its amount, an optional memo and any tags, and add or remove lines. **Left to assign**
shows how much of the row is not on a line yet; **Save split** stays switched off until
it reaches zero (hovering it, or moving to it with Tab, says why), and **Put the rest on Uncategorized** adds what is left as a
line on the uncategorized placeholder, so you can finish it later. A split
row reads as its main line and the number of other lines in the category
column, for example **Salary & wages +2** or **To Example Savings +1**: the
main line is the largest line running the row's way (the largest positive
line on a deposit, the largest negative one on a payment). Hovering it (or
moving to it with Tab) shows a card with every line, grouped as **Income**,
**Expenses** and **Transfers**, each line with its tags, with each group's subtotal (a split whose lines
are all of one kind shows each line's share instead), and the total, which is
the bank amount: **Deposited to** or **Paid from** the account. An account line
whose own bank transaction has not arrived yet says **Waiting for its bank transaction**. In
the register of an account one of its lines books to, the row reads **Split
from** the account it splits, and its card marks that account's line. Clicking it opens the editor
again, where **Remove split** turns it back into an ordinary row after you
confirm (**Keep split** or Escape leaves it as it is). On a posted
transaction, a change of tags alone is saved at once; any other change is
reviewed first.

## Split over the API or MCP

| Surface | Call |
| --- | --- |
| REST | `PUT /transactions/{id}/split` with `{"lines": [...], "dry_run": false}` |
| REST | `DELETE /transactions/{id}/split?category=...` removes it |
| REST | `GET /transactions/{id}/split/candidates?account=...&amount=...` lists rows that could match an account line |
| REST | `POST /merges`, `DELETE /merges/{id}`, `POST /merges/keep`, `GET /merges` (split entries and the bank transactions that match them) |
| MCP | `merge_split_entries`, `unmerge`, `keep_split_entries` |
| MCP | `split_transaction(transaction_id, lines, dry_run)` and `unsplit_transaction(transaction_id, category, dry_run)` |

Both need the `write` scope, and both are recorded in the audit log and
emitted as `transaction.split` / `transaction.unsplit` events (see
[Events and webhooks](../../reference/events-webhooks/)). `dry_run` checks
everything and writes nothing. The same call replaces the lines of a split
that already exists, including one a QIF import brought in.

```json
{
  "lines": [
    {"category": "income.salary", "amount": "4000.00"},
    {"category": "expenses.taxes", "amount": "-900.00", "memo": "withholding"},
    {"category": "[assets.retirement_401k]", "amount": "-600.00"}
  ]
}
```

A **posted** row is never edited in place: the split is written as a reversal
of the row plus a replacement, and the response's `transaction_id` is the
replacement. The bank's identity stays with the original, so syncing or
re-importing the same rows adds nothing. A pending row changes in place.
A split on a pending row carries only when Purser links the posted row to it.
A manual transaction's split carries when it matches its bank transaction. Account
lines count while they wait and clear on their own accounts.

In the Purser UI, select **Takes any difference** on one category line to
give that line any change in the bank amount. REST and MCP take
`"takes_difference": true` on that line. The default uses the largest
category line in the transaction's direction. Account lines keep their
amounts and clearing state. When a split with no category line meets a bank
amount that differs, the bank transaction takes the split with one more line on the
uncategorized category for the difference, and is flagged for review while
**Flag bank-sync transactions with no category for review** (**Settings ->
Categories**) is on: edit the split to put the difference where it
belongs. A scheduled occurrence's split does the same under **Ask me**. Expected rows, transfers and the cash of
a securities trade cannot be split.

MCP `get_transaction` lists a split's lines in the shape `split_transaction`
takes, so an agent can start an edit from it; `search_transactions` rows
carry `split` (the line count) instead of `category`. A line can have `tags`,
the names of tags you have: left out, a line keeps those of the line it
replaces, and `[]` removes them.

## Correct a posted deposit or combine imported fragments

Use `POST /transactions/{id}/edit-preview` with write access. The path names
the deposit to keep. For a fragmented import also send the additional posted
`source_ids`, the intended signed `amount`, and the complete `lines`. Each
line uses `category`, `amount`, an optional `memo`, and optional explicit
`backing_ids` on an account line. Select each source from its history. Two
checks from one payer on the same day are separate unless you select both.
A zero-net deposit takes offsetting nonzero lines.

Review the change to each account balance (`deltas`) and every match the edit
would remove (`remove_matches`). `affected` is wider than what changes: it
lists every transaction the edit reads and protects against a concurrent
change, including others that share a match with the edited one.
Omitting backing IDs preserves compatible matches. If a shared
contribution no longer fits, `remove_matches` names its match, with every
paycheck it covered and the original bank entry. Send the same edit
to `POST /transactions/{id}/edit-apply` with its `preview_token` and a fresh
UUID `retry_key`. Include `remove_matches: true` only after reviewing the
listed removals. Reuse the same key to retry an interrupted request. A retry returns the
original result's transaction ID, even if it was later edited or undone. A stale
preview requires a fresh review.

The receipt's `edit_id` identifies the whole operation for
`POST /transactions/edits/{edit_id}/undo`. Undo preserves subsequent work by
refusing if an affected entry has changed. The originals, including archived
import data and bank dates, remain available in history. Historical edits
also work on hidden or closed accounts. New bookings still require open
accounts.

## Match an account line

Your 401(k) feed sends its own transaction for the contribution. Until it arrives,
the split's `[401k]` line is a **split entry**: the 401(k) account counts it
from the paycheck's date, like any transaction you enter. When the feed's
transaction arrives it **matches** the entry: the bank transaction becomes the record in the
401(k) register, on the bank's date and for the bank's amount, listing what
it covers ("covers: Payroll 05-29 600.00"), and the entry leaves that
register. The money counts once, the paycheck's split, its income and its
taxes do not change, and net worth stays smooth between the paycheck's date
and the bank's (Purser counts the money in transit).

- **One bank transaction for one entry** (every paycheck) is matched by Purser on its
  own when it is certain: the bank transaction is posted, exactly the line's amount,
  dated from 7 days before to 14 days after the paycheck, no other
  paycheck's line could take it (for identical paychecks from one payer the
  oldest waiting line takes the earliest one), it could not be one side of
  a transfer, neither you nor your agent chose its category, and you never
  said "not this one". It is listed under
  **Done for you** with **Undo** for 7 days. Anything less certain — two
  that fit, a pending one, one another payer's line could take, a
  possible transfer — is a **split_backing** card in
  [Needs attention](../../how-to/suggestions/), under Possible transfers:
  **Match to the split entry** confirms it, **Not this one** is remembered
  (also after the account's bank transactions are purged and synced again, and for
  the posted one that replaces a pending one). A feed that sends one transaction per
  fund: a day's transactions from one sync that together add up to the line exactly
  are one card. Matching one bank transaction to one entry offers **Link these
  automatically from now on**: a transfer rule for the paycheck's account and the 401(k),
  scoped to the paycheck's payee, that from then on matches such an entry on
  its own when it covers it and the bank transaction is the only fit inside its window
  (see [Split entries a pair rule covers](../../how-to/rules/#split-entries-a-pair-rule-covers)).
- **One bank transaction for several entries** — a regular paycheck and a bonus check
  paid the same day, and the plan sends one contribution for both — is
  never matched by Purser: regular contributions repeat the same figure, so
  only you can say which checks a bank transaction covers. Needs attention's **Split
  entries to match** lists an account only when the evidence supports a
  match: one bank transaction not yet matched to anything, and two or more waiting
  entries, each dated so the bank transaction falls from 7 days before to 14 days after
  it, that add up to it exactly. It shows the bank transaction, each entry with its date,
  payee, amount and how many days before or after the bank transaction it is dated, the
  entries' total, its difference from the bank transaction (0.00) and "same payee"
  when every entry comes from the same payee. **Review** opens the match
  with those entries and that bank transaction ticked; the match shows the difference
  between the ticked bank transactions and the ticked entries as you change the ticks
  (when the bank transaction covers other entries), then **Preview**, then **Match**.
  Nothing is matched before you choose Match. When several sets of entries fit one bank transaction, Purser shows the set
  from the fewest paychecks, then the one nearest the bank transaction's date. An
  account whose entries and bank transactions add up to no such combination is not in
  Needs attention; **Match…** in the account's register still lists every
  waiting entry and bank transaction for a match you choose yourself (also
  `POST /merges` with `dry_run`, or MCP `merge_split_entries`;
  `GET /merges` returns the entries, the bank transactions and the `combinations`). The
  entries and the bank transactions must
  add up to exactly the same amount; a rounding difference stays an explicit
  line on the split. Several bank transactions (one per fund) may match several entries
  together; the record shows on the latest one's date. A preview returns
  the current split and bank transaction IDs before the match, even if you supplied
  an earlier ID in a correction chain. After the match, use the returned
  `entries[].transaction_id` and `rows[].transaction_id` to read the current
  transactions. A later correction can replace those IDs again; reading
  `GET /merges/{id}` resolves them from the saved lineage.
- **Naming the bank transactions yourself.** A line's `backing_ids` in a split write
  match it to those bank transactions (their amounts must add up to the line's amount
  with the sign flipped: a `-600.00` line takes bank transactions totalling `+600.00`).
  Each is a single downloaded or imported transaction on that account —
  not a transfer, not a split, not one with a match to a scheduled bill
  or a transaction you entered by hand (unmatch it first). The
  candidates endpoint and the editor list the eligible ones near the split,
  nearest amount first; `split_transaction` lists exact-amount candidates
  for each waiting line in its result.
- **Undo.** **Undo match** on the record (`DELETE /merges/{id}`, MCP
  `unmerge`) gives the bank transaction its category back and the entries wait again,
  exactly as before. An automatic match you undo is never made again on its
  own. While a match stands, its split keeps its lines (undo the match to change
  or remove them). The record keeps the bank’s text. Purser moves its category
  posting to split clearing and restores the previous category when you undo the
  match. Undo the match first to void either side. You can reconcile the destination on any date,
  including between the paycheck and the bank deposit.
- **A bank transaction that never comes.** Some plans never report the contribution,
  and an entry dated before the account's feed reaches has none to wait
  for. An entry more than 14 days old that no unmatched bank transaction fits,
  alone (its exact amount, from 7 days before to 14 days after it) or in a
  combination, is history with no counterpart. It is never in Needs
  attention: the account's register lists it in its **Not cleared** view
  under **Account reconciliation**, each entry with its date, payee and
  amount and its own **Keep** ("the feed won't send this one",
  `POST /merges/keep`, MCP `keep_split_entries`; `GET /merges?account=`
  marks it `no_counterpart` and counts such entries in `reconcile_count`).
  When a split has lines on several accounts (a paycheck with lines to a
  retirement plan and a savings account, say), name the account whose line
  you keep with `account`.
  A split you make by editing a file-imported transaction can also wait
  for the destination's bank transaction. Its waiting lines appear in **Match…**
  and qualify for **Account reconciliation** by the same timing and receipt
  rules.
  A kept entry stops waiting and nothing changes in the
  balances; **Undo Keep** in the split editor takes a Keep back. An account with no feed (an FSA you track yourself) never waits: the
  entry is simply its transaction.
- **Pending bank transactions.** A pending bank transaction may match an entry. When the bank posts
  it, the posted one takes its place; if it posts for another amount, or
  disappears, the match is undone, the entry waits again, and Needs
  attention says so.
- **Brokerage balance check.** On a brokerage whose cash Purser keeps in
  step with the broker's balance, waiting entries are held back from that
  check until their bank transaction matches them (or you keep them), so a plan feed
  that posts a week or more after the paycheck no longer books an
  adjustment and then takes it back. The checking and savings balance check
  names waiting entries instead of reporting drift.
- **Before the account's starting figure.** A paycheck split written after
  the fact can put an entry on a date before the account's
  [starting balance](../../how-to/starting-balance/) starts: that money is already in it, so the starting figure
  gives way at once and the register shows the entry **covered by the
  starting balance**.

## Remove a split

**Remove split** in the editor, `DELETE /transactions/{id}/split` or MCP
`unsplit_transaction` turns the row back into one category — the one you
give, else the uncategorized placeholder. The lines' tags go with the lines;
the transaction keeps its own. If a bank transaction has matched an
account line, choose **Undo match** before removing the split. A row that comes back with no category
[needs review](../../how-to/review-new-transactions/) again, as any bank transaction
with no category does.

## Recommended split

When a new bank transaction arrives from a payee you (or your agent) split on that
account before, for a similar amount, Purser puts a **split** card in the
[suggestions inbox](../../how-to/suggestions/). It copies the split whose
amount is closest to the new row's (the newest on a tie), and only when the
two amounts are within a quarter of each other: a paycheck that moves a
little gets the card, a bonus or a reimbursement from the same employer does
not. The card has the same lines, with the
amount difference on the largest category line, and an account line matched
to the one bank transaction on that account that fits it exactly, when there is
exactly one. **Split like this** applies it; **Edit…** opens the editor prefilled and
saves through the card; reject remembers your answer for that row, or for
the payee on that account. The row itself shows **Recommended split** in its
Category cell in the register: pointing at it or tabbing to it previews the
lines, their total (the row's amount) and the split they were copied from,
and clicking it opens the same card in place. While a match is proposed for
the row (**Recommended match**) the split is not offered, in the register or
in the inbox: the match decides what the row becomes, and its preview shows
the row [as it will be recorded](../../how-to/schedules-and-bills/#preview-a-match). **Not this one** brings
the split back; **Match** withdraws it, and undoing the match brings it
back. A payee includes every name a
[rename rule](../../how-to/rules/#renaming-consolidates-history-not-just-new-rows) merged into it, so a payroll your bank
words several ways counts as one payee, for the card and for a rejection. A
card is never applied on its own, and a split a QIF import brought in never
starts one.

For a paycheck that comes every month, give its
[schedule split lines](../../how-to/schedules-and-bills/#split-lines)
instead: each occurrence is entered as that split, its `[Account]` lines
count on their accounts from entry, and the bank transaction takes the split when it
matches. A planned occurrence's bank transaction whose schedule asks gets this same
card with the schedule's lines.
