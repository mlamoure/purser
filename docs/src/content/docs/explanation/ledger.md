---
title: The ledger
description: Balanced postings, correction history, source records and reconciliation.
---

Purser checks that transaction postings balance, preserves the history of
corrections and archives imported source data. Reconciliation compares ledger
balances with statements. These checks detect inconsistencies; they do not
guarantee that source data or categorization is correct.

## Flat outside, double-entry inside

Clients — human or agent — submit the flat form a person thinks in:

```json
{ "account": "card", "date": "2026-07-01", "amount": "-14.00",
  "payee": "Chipotle", "category": "expenses.dining" }
```

The server expands every write into a balanced posting pair (`card`
-14.00, `expenses.dining` +14.00). Postings per transaction sum to zero per
currency — enforced in the application layer with a database trigger as
backstop. Reads return the flat view by default; full postings are available
on request.

Categories are themselves accounts — hierarchical virtual accounts with
ltree paths like `expenses.dining.coffee` — which is what makes
categorization a first-class ledger operation instead of a label on a row. A transfer
is one transaction with two real-account postings; in the flat view its
"category" appears as the other account in Quicken-style brackets, like
`[assets.savings]`. A split loan payment keeps both bank legs exact and adds
one interest/fee posting for the difference, so it still sums to zero — see
[Confirm a split loan payment](../../how-to/transfers/#confirm-a-split-loan-payment).

### Split transactions

One bank amount spread over several categories and accounts is a **split
transaction**, as in Quicken: the bank's leg keeps its exact amount, and each
line is a category or another account (`[assets.retirement]`) whose amounts
add up to it. A category line books its share to the category; an account
line books it as a leg on that account. The row still sums to zero, and it is
never a transfer, whatever its legs look like. An account line is a **split
entry**: it counts on that account at once, until the account's own
bank transaction matches it. Then the row is the record there, on the bank's
date, and the line's leg moves to a system clearing account that holds the
money only between the two dates (net worth counts it, so history never
dips), so the money is counted once. One row may match several lines (a
paycheck and a bonus check paid the same day) when you match them. The flat view shows a split with no single
`category_path`, a `split_lines` count and `split_account_path`; the detail
lists its lines. See [Split a transaction](../../how-to/split-transactions/).

## Lifecycle and immutability

Every transaction moves through `expected -> pending -> posted -> void`:

- **expected** — future entries you made or a schedule materialized, plus
  the rows a [QIF or CSV file](../../how-to/import-qif-csv/) marks uncleared.
  The matcher and forecaster can see them.
- **pending** — due [manual transactions](../../explanation/matching/#manual-transactions),
  due scheduled occurrences (bills, paychecks, transfers and split schedules,
  when the schedule enters on its due date) and transactions a bank reports as pending. These entries
  have balanced postings and count in the register and reports. A
  manual pending transaction can be posted (**Post**) or voided (**Void…**)
  from its **More actions** menu in the register, whoever entered it (on a
  loan or property with a bank feed it stays pending and is not posted by
  hand); a bank's pending transaction posts when the bank posts it.
- **posted** — **immutable**. Any change, including recategorization,
  executes as an atomic reversal + replacement pair linked via
  `reverses_id`. The flat view collapses the chain; the ledger keeps the
  forensic history. The database allows exactly one mutation of a posted
  row: voiding it with a lineage link in the same statement.
- **void** — dead rows kept for lineage: superseded expecteds, linked
  transfer halves, vanished pendings, and pendings you voided.

The last arrow is not where a posted row normally ends. A posted row is
corrected by a reversal and a replacement and stays posted; it becomes void
only when a match, a link or an unlink puts another row in its place.

A posted row that should not count at all (a duplicate the bank delivered
twice, an information-only row) is never deleted or bare-voided. Voiding it is
a **correction to zero**: the standard reversal plus a replacement whose legs
are both zero, so the original stays in the ledger with its bank identity and
the pair nets to zero in every balance. The void is recorded beside the row,
so an archive repair keeps it, and restoring it is one more correction
back to the original amount.

Corrections to posted transactions are recorded as ledger events with an
audit trail. A transaction's history (who or what created it, and every
change across its correction chain) is one read: see
[A transaction's history](../../explanation/security/#a-transactions-history).

In the Purser UI's register, changing a posted row's category is just that:
there is no confirmation step. The corrected row shows **Changed from** the
previous category and **Undo**, and Undo puts the previous category back the only way a posted row allows, as
one more reversal + replacement. Both corrections stay in the ledger and the
audit log.

## Closed and reopened accounts

Closing an account (**Account options → Close…** on its page) ends new
transactions on it: its balance is brought to zero, its bank feed is
disconnected, and its history stays. From then on a new transaction, or another
change that needs the account open, is refused:

> account assets.old_savings is closed, so it cannot take this change. Reopen
> it first: Account options in the app, the reopen_account tool over MCP, or
> POST /accounts/{id}/reopen over REST.

You can still correct a posted transaction on a closed account without
reopening it. For anything else, reopen the account:

- in the app, choose **Account options → Reopen** on its page;
- ask your agent, which calls `reopen_account(account)` with a `write` token
  (`list_accounts` marks closed accounts with `closed: true`);
- over REST, call `POST /accounts/{id}/reopen`.

All three do the same thing, and each is recorded in the audit log and sends an
`account.reopened` event. Reopening adds no transaction: the entry that brought
the balance to zero stays, the account's holdings count in net worth again from
the day it was closed, and its bank feed stays disconnected until you
[map it again](../../how-to/simplefin/). To close it again,
use the app or `POST /accounts/{id}/close`. No MCP tool does that, with one
exception: `dispose_asset` closes a
[hand-valued asset](../../how-to/hand-valued-assets/) when it is sold or written off.

## The raw feed underneath

Every payload a bank connection returns is archived verbatim, append-only,
**before** anything touches the ledger. Feed syncs and manual imports are
content-hash idempotent — re-running any import produces zero new rows. A row's
identity is what the bank sent (account, date, amount, description) plus, for
identical rows in one payload, which occurrence it is — so two same-day coffees
at the same price stay two rows, and re-fetching or re-importing them adds
none. Imported rows retain links to their source records. Manual entries and
later corrections have their own audit history; bank payloads alone do not
contain those decisions.

## Where the invariants live

These rules are enforced structurally — app-layer checks with database
triggers as backstop, and property-based tests over the invariants
(zero-sum postings, immutability, idempotent import).
