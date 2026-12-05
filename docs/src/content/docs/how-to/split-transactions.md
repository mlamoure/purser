---
title: Split a transaction
description: Spread one bank row over categories and accounts the way Quicken does — a paycheck's gross pay, taxes, benefits and 401(k) contributions — settle account lines with their own downloaded rows, merge one contribution with several paychecks, and remove a split.
---

A **split** spreads one bank row over several **lines**. Each line is a
category or another account, and the lines add up to the row's amount. The
commonest case is a paycheck: the bank shows one net deposit, but it is gross
pay minus taxes and benefits, minus the 401(k) contributions that went to the
401(k) account, and sometimes minus the part that landed in a second bank.

The row keeps the bank's exact amount. Each category line counts under its
category in spending reports; each account line is money that went to (or
came from) that account, so it shows in that account's register and is never
spending. A split is never a transfer. For the ledger model behind it see
[Split transactions](../../explanation/ledger/#split-transactions) and
[DESIGN.md §3.3](https://github.com/mlamoure/purser/blob/main/DESIGN.md).

## The lines

A line is `{category, amount, memo, backing_ids}`:

- `category` is a category path (`expenses.taxes.federal`) or an account in
  brackets (`[assets.retirement_401k]`). It can be any category, the
  uncategorized placeholders included, or any other open account — never the
  row's own account.
- `amount` is the line's share of the row's amount, **in the row's sign**:
  negative is money out of the row's account. The lines must add up to the
  row's amount exactly; there must be at least two and at most 50, and none
  may be zero.
- `memo` is optional text for the line, up to 500 characters.
- `backing_ids` (account lines only, at most 50 across the split) — see
  [Settle an account line](#settle-an-account-line).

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
its amount and an optional memo, and add or remove lines. **Left to assign**
shows how much of the row is not on a line yet; **Save split** stays switched off until
it reaches zero (hovering it, or moving to it with Tab, says why), and **Put the rest on Uncategorized** adds what is left as a
line on the uncategorized placeholder, so you can finish it later. A split
row reads as its main line and the number of other lines in the category
column, for example **Salary & wages +2** or **To Example Savings +1**: the
main line is the largest line running the row's way (the largest positive
line on a deposit, the largest negative one on a payment). Hovering it (or
moving to it with Tab) shows a card with every line, grouped as **Income**,
**Expenses** and **Transfers** with each group's subtotal (a split whose lines
are all of one kind shows each line's share instead), and the total, which is
the bank amount: **Deposited to** or **Paid from** the account. An account line
whose own bank row has not arrived yet says **Waiting for its bank row**. In
the register of an account one of its lines books to, the row reads **Split
from** the account it splits, and its card marks that account's line. Clicking it opens the editor
again, where **Remove split** turns it back into an ordinary row after you
confirm (**Keep split** or Escape leaves it as it is).

## Split over the API or MCP

| Surface | Call |
| --- | --- |
| REST | `PUT /transactions/{id}/split` with `{"lines": [...], "dry_run": false}` |
| REST | `DELETE /transactions/{id}/split?category=...` removes it |
| REST | `GET /transactions/{id}/split/candidates?account=...&amount=...` lists rows that could settle an account line |
| REST | `POST /merges`, `DELETE /merges/{id}`, `POST /merges/keep`, `GET /merges` (split entries and the rows that settle them) |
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
re-importing the same rows adds nothing. A pending row you entered yourself
changes in place. The bank's own pending row cannot be split until it posts —
the bank's posted row replaces it. Expected rows, transfers and the cash of a
securities trade cannot be split.

MCP `get_transaction` lists a split's lines in the shape `split_transaction`
takes, so an agent can start an edit from it; `search_transactions` rows
carry `split` (the line count) instead of `category`.

## Settle an account line

Your 401(k) feed sends its own row for the contribution. Until it arrives,
the split's `[401k]` line is a **split entry**: the 401(k) account counts it
from the paycheck's date, like any transaction you enter. When the feed's
row arrives it **settles** the entry: the row becomes the record in the
401(k) register, on the bank's date and for the bank's amount, listing what
it covers ("covers: Payroll 05-29 600.00"), and the entry leaves that
register. The money counts once, the paycheck's split, its income and its
taxes do not change, and net worth stays smooth between the paycheck's date
and the bank's (Purser counts the money in transit).

- **One row for one entry** (every paycheck) is matched by Purser on its
  own when it is certain: the row is posted, exactly the line's amount,
  dated from 7 days before to 14 days after the paycheck, no other
  paycheck's line could take it (for identical paychecks from one payer the
  oldest waiting line takes the earliest row), it could not be one side of
  a transfer, and you never said "not this one". It is listed under
  **Done for you** with **Undo** for 7 days. Anything less certain — two
  rows that fit, a pending row, a row another payer's line could take, a
  possible transfer — is a **split_backing** card in
  [Needs attention](../../how-to/suggestions/), under Possible transfers:
  **Match to the split entry** settles it, **Not this one** is remembered
  (also after the account's rows are purged and synced again, and for the
  posted row that replaces a pending one). A feed that sends one row per
  fund: a day's rows from one sync that together add up to the line exactly
  are one card.
- **One row for several entries** — a regular paycheck and a bonus check
  paid the same day, and the plan sends one contribution for both — is
  never guessed: regular contributions repeat the same figure, so amount
  guessing would pair the wrong checks. Needs attention's **Split entries to
  merge** lists, per account, the waiting entries and the rows side by side;
  tick the entries the row covers and the row, **Preview**, then **Merge**
  (also **Merge…** in the account's register, `POST /merges` with
  `dry_run`, or MCP `merge_split_entries`). The entries and the rows must
  add up to exactly the same amount; a rounding difference stays an explicit
  line on the split. Several rows (one per fund) may settle several entries
  together; the record shows on the latest row's date.
- **Naming the rows yourself.** A line's `backing_ids` in a split write
  settle it with those rows (their amounts must add up to the line's amount
  with the sign flipped: a `-600.00` line takes rows totalling `+600.00`).
  A settling row is a single downloaded or imported row on that account —
  not a transfer, not a split, not one that pays a scheduled bill or
  settles a transaction you entered by hand (unmatch it first). The
  candidates endpoint and the editor list the eligible rows near the split,
  nearest amount first; `split_transaction` lists exact-amount candidates
  for each waiting line in its result.
- **Undo.** **Unmerge** on the record (`DELETE /merges/{id}`, MCP
  `unmerge`) gives the row its category back and the entries wait again,
  exactly as before. An automatic match you undo is never made again on its
  own. While a merge stands, its split keeps its lines (unmerge to change
  or remove them). The record keeps the bank’s text. Purser moves its category
  posting to split clearing and restores the previous category on Unmerge.
  Unmerge first to void either row. You can reconcile the destination on any date,
  including between the paycheck and the bank deposit.
- **A row that never comes.** Some plans never report the contribution. An
  entry still waiting after 21 days shows in Needs attention with **Keep**
  ("the feed won't send this row", `POST /merges/keep`, MCP
  `keep_split_entries`): it stops waiting and nothing changes in the
  balances. An account with no feed (an FSA you track yourself) never waits: the
  entry is simply its transaction.
- **Pending rows.** A pending row may settle an entry. When the bank posts
  it, the posted row takes its place; if it posts for another amount, or
  disappears, the merge is undone, the entry waits again, and Needs
  attention says so.
- **Brokerage balance check.** On a brokerage whose cash Purser keeps in
  step with the broker's balance, waiting entries are held back from that
  check until their row settles them (or you keep them), so a plan feed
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
give, else the uncategorized placeholder. A split whose account line a row
settles is unmerged first. A row that comes back with no category
[needs review](../../how-to/review-new-transactions/) again, as any bank row
with no category does.

## Split like last time

When a new bank row arrives from a payee you (or your agent) split on that
account before, for a similar amount, Purser puts a **split** card in the
[suggestions inbox](../../how-to/suggestions/). It copies the split whose
amount is closest to the new row's (the newest on a tie), and only when the
two amounts are within a quarter of each other: a paycheck that moves a
little gets the card, a bonus or a reimbursement from the same employer does
not. The card has the same lines, with the
amount difference on the largest category line, and an account line settled
by the one row on that account that exactly matches it, when there is
exactly one. **Split like this** applies it; **Edit…** opens the editor prefilled and
saves through the card; reject remembers your answer for that row, or for
the payee on that account. The row itself carries a **Split like last
time?** tag in its register, which opens the same card in place. A payee includes every name a
[rename rule](../../how-to/rules/#renaming-consolidates-history-not-just-new-rows) merged into it, so a payroll your bank
words several ways counts as one payee, for the card and for a rejection. A
card is never applied on its own, and a split a QIF import brought in never
starts one.

For a paycheck that comes every month, give its
[schedule split lines](../../how-to/schedules-and-bills/#split-lines)
instead: each bank row the schedule settles is then split on its own, and a
row whose schedule asks gets this same card with the schedule's lines.
