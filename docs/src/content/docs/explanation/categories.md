---
title: Categories
description: Why categories are hierarchical virtual accounts rather than tags, how the curated default set works, and how imports arrive already categorized.
---

In Purser a category is not a label you stick on a transaction. It is an
**account** — a virtual one — and categorizing is a real posting to it. That one
decision is why spending rollups, transfers, and double-entry all compose cleanly
instead of fighting each other.

## Categories are virtual accounts

There is no categories table. A category is an `accounts` row with
`is_virtual = true`, an income or expense type, and its place in a hierarchy
given by an `ltree` path like `expenses.dining.coffee`. Because the hierarchy is
an ltree, a spending rollup is a single indexed subtree query — everything under
`expenses.dining` is `path <@ 'expenses.dining'`, one query, no recursion in
application code.

Four virtual accounts are not categories. They are Purser's own system
accounts under `equity`:

- `equity.securities`, the other side of a securities trade's cash (see
  [Enter holdings in Purser](../../how-to/manual-holdings/));
- `equity.revaluation`, the other side of a change in a hand-valued asset's
  value (see [Track a house or other asset](../../how-to/hand-valued-assets/));
- `equity.capital`, the other side of money put into an asset that no tracked
  account paid;
- `equity.opening_balances`, the other side of an account's
  [starting balance](../../how-to/starting-balance/).

Like a category each is virtual, so it stays out of net worth; unlike one it is
never offered as a category, never counted as income or spending, and no
schedule or classifier can book to it. On a brokerage account whose holdings
come from the feed you can mark a buy or sell row as a **Securities trade**, and
a rule scoped to such accounts can do the same (see
[Mark brokerage buys and sells](../../how-to/brokerage-trades/)); that is an
explicit choice, never a category in a picker. The `equity` subtree belongs to them:
no category or account can be created at `equity` or under it (a 422 says
so), and a rollup or spending summary of that subtree counts nothing.

A path is labels joined by single dots, each label made of letters, digits,
`_` and `-`. A malformed path such as `expenses..dining` or
`expenses.eating out` is rejected with a 422 whose message names the
offending segment, so a typo never reaches the database.

## Why this beats tags

A tag is metadata bolted onto a row; nothing balances, and a subtotal means
scanning and summing. Making the category an account means the
[flat write](../../explanation/ledger/) `{ "category": "expenses.dining" }` expands to
a balanced posting pair, subtree totals fall out of the ledger itself, and a
transfer is just a transaction whose "category" happens to be another **real**
account. Categorization becomes a first-class ledger operation with an audit
trail, not an editable sticky note.

## A curated, described default set

Purser ships 102 categories whose structure is adapted from the Plaid
Personal Finance Categories taxonomy, with the transfer and loan-payment groups
deliberately removed — those are structural transfers here, not spending. The
set is seeded once and merges additively on upgrade, so your deletions stick;
a category added to the shipped set in a later release (such as **Gifts
received** and **Employer contributions** under Income) is added once by that
release's upgrade.
Every category carries a one-line **description**, in Purser's own words,
written for the AI classifier and surfaced in **Settings -> Categories**.

The set is **finite by design**. You may rename, re-describe, and add categories,
and delete any that are unused, but re-parenting and path renames are not
supported in v1. The AI classifier picks from a closed list — the existing tree
plus your own accounts in brackets (see below) — and can never invent a
category. Agents have no tool that creates a category: a person adds one in
the Purser UI (**Settings -> Categories**) or over REST (`POST /categories`),
so the taxonomy stays curated rather than sprawling into a thousand
near-duplicates.

Category paths stay put — schedule templates store them — but a **real**
account can move. `PATCH /accounts/{id}` with a new `path` moves it and every
account beneath it, keeping their relative paths: a card created at
`card` becomes `liabilities.card`. History and balances follow,
because transactions point at accounts by id. A destination that another
account already occupies is a 409. A destination under a category root such
as `expenses` is refused, because subtree totals there would count the
account's own postings as spending.

Renaming a real account, in the app or with the MCP `update_account` tool,
changes only its display name and keeps its path, so tools, rules and
outside integrations that refer to it by path keep working. The name still
matters to matching: a bank row that mentions an account's name is one of
the signals that links a transfer to it.

## Born categorized

Imports are not dumped in as uncategorized. Payee memory runs **at import
time**: a new row arrives with the category you last chose for its payee on
the same account, for money going the same way, so no correction is needed.
Money in and money out are remembered apart: a store's refund learns from its
earlier refunds, never from your purchases there. An account with no such row
yet takes your last choice on another account of the same type, so a new
credit card learns from your other cards, and a checking row never learns from
a brokerage account. One row is enough, and when you change a posted row's
category, the next row follows the change. A category you or the AI set on
a pending row carries to the posted row when the bank posts the charge for
the same amount, so memory learns it then; a charge posted for a different
amount is a new row. Only rows with one category teach it: a split
row's lines describe the parts of that one row, not the payee. The optional
[AI classifier](../../reference/configuration/) handles only the misses. See
design section 11 for that pipeline.

## Balance adjustments

One category is not spending: **Reconciliation Adjustments**,
`expenses.reconciliation_adjustments`. It holds every correction of a
balance: the difference a [reconciliation](../../how-to/reconcile-an-account/)
posts, and the lines an import names balance-only (a loan's first balance or
its payoff, a reconcile plug from Quicken, see
[Balance adjustments](../../how-to/import-qif-csv/#balance-adjustments)).
Each one is a real transaction on its date, so every account's balance is
right on every date, but none of them is money spent or received.

So no spending total, month, payee group, category total, budget actual or
income-against-spending figure counts it, on the Spending page, the Overview,
budgets, the agent's tools or the Grafana spending view. Where it would have
appeared, it is shown on its own line instead: `balance_adjustments` beside the
spending summary, a category rollup and a budget's report, and a line under the
Spending page's tiles and the budget table. Ask for the category itself
(`category=expenses.reconciliation_adjustments`) to list it like any other.
You can still give one of its transactions another category when you find
what it really was; a budget line on it is refused. Purser never files a new
row there on its own: payee memory does not learn it and the AI categorizer is
not offered it, so a lender whose adjustments you imported does not send its
next fee there.

This changed in 2026.12.0: before it, reconciliation
adjustments counted as spending. A ledger that has reconciled with a
difference shows lower spending (or higher, for an adjustment that added
money) in the periods those adjustments fall in.

## The bracket duality

Because a category *is* an account, the "category" slot is polymorphic. Normally
it holds a virtual category account. On a transfer it holds the **other real
account**, shown in Quicken-style brackets like `[assets.savings]`. Same slot,
same flat shape — a categorized expense and a transfer differ only in whether
that slot points at a virtual or a real account. See
[Manage transfers](../../how-to/transfers/) for the write-side sugar.

The optional AI classifier can use that slot too: your own accounts are offered
to it as bracket options, so a transfer has a correct answer available instead
of forcing a wrong category. A bracket answer is **one-sided** — it names the
other account and leaves that side unbacked until the counterparty row arrives —
and it must clear a higher confidence bar than an ordinary category, because it
restructures the row and moves a second account's balance. Below that bar the
row simply stays uncategorized. Collapsing two rows that describe the same
movement stays deterministic and is never something the model decides.

The authoritative spec is
[`DESIGN.md`](https://github.com/mlamoure/purser/blob/main/DESIGN.md)
sections 3.2 (categories as virtual accounts), 3.3 (bracket transfers), and 11
(AI categorization).
