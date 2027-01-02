---
title: Categories
description: Why categories are hierarchical virtual accounts rather than labels, what tags add on top of them, how the curated default set works, and how imports arrive already categorized.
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

Purser uses five virtual accounts under `equity` to balance transactions.

- `equity.securities`, the other side of a securities trade's cash (see
  [Enter holdings in Purser](../../how-to/manual-holdings/));
- `equity.revaluation`, the other side of a change in a hand-valued asset's
  value (see [Track a house or other asset](../../how-to/hand-valued-assets/));
- `equity.capital`, the other side of money put into an asset that no tracked
  account paid;
- `equity.opening_balances`, the other side of an account's
  [starting balance](../../how-to/starting-balance/);
- `equity.split_clearing`, which tracks money between the date of a split
  entry and the date of the bank transaction that matches it.

Only `equity.split_clearing` counts toward net worth. Its balance goes back
to zero for that entry once both dates have passed. None of these accounts
appear as categories or count as income or spending. On a brokerage account whose holdings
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

## Categories and tags

Purser has both, and they do different work.

- **A category is the accounting.** Every posted transaction has one, or one on
  each line of a split, and your totals and budgets come from it.
- **A tag is a label on top.** A transaction can have several, or none. Use one
  for what crosses categories: a trip that is part hotels, part restaurants and
  part fuel, or what your employer pays back. A tag never changes a balance, a
  category's total or a budget. See
  [Tag your transactions](../../how-to/search-transactions/#tag-your-transactions).
  The Spending page also
  [adds up each tag](../../how-to/review-spending/#compare-your-tags).

Making the category an account means the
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
and delete any that are unused (no transactions, subcategories, schedules,
budget lines or rules; the refusal says what uses it, and a deleted rule does
not count), but re-parenting and path renames are not
supported in v1. The AI classifier picks a category from the existing tree
or answers `transfer`, which leaves the category as it was. Agents have no tool that creates a category: a person adds one in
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
matters to matching: a bank transaction that mentions an account's name is one of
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
[Balance adjustments](../../how-to/import-qif-csv/#balance-adjustments)),
and the rows a loan's feed sends that pay the loan down, which repeat a
payment your paying account records (see
[Loans](../../explanation/balances/#loans)). On a loan with a feed those
lender payment rows make up most of this line.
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
what it really was; a budget line on it is refused. Apart from those loan
payment rows, Purser never files a new row there on its own: payee memory does not learn it and the AI categorizer is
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

You can use the bracket form in a direct edit or a categorization rule.
The optional AI classifier receives the category tree. If it identifies a
possible transfer, Purser records that answer and keeps the row available for
its own transfer matching.
