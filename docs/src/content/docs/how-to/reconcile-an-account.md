---
title: Reconcile an account
description: Match an account to its statement balance on any date, see the one transaction Purser posts, and undo it by voiding that transaction.
---

Reconciling tells Purser "the statement says this account held X at the end
of this date". Purser compares X with its own balance for that date and posts
one transaction for the difference, so the balance on that date matches the
bank. That is all a reconciliation is: you can do it as of any date, as often
as you like, and to take one back you void its transaction.

A newly mapped bank account is a different case: it lacks only the balance
from before its first transaction, which Purser sets by itself from the bank's
reported balance. See
[Start an account from the bank's balance](../starting-balance/). Reconcile
when you have a statement to check against.

## Which accounts

Checking, savings, cash and credit-card accounts. These are the accounts whose
balance is the sum of their transactions.

Manual brokerage accounts can reconcile **cash only** with explicit
`component: "cash"`. Enter the broker's cash balance, excluding securities
and unvested awards; never enter total account value. Feed brokerage accounts
must first be switched to manual holdings by an administrator. Other eligible
accounts use `component: "balance"` (the default).

For example, cash of -100.00 in the ledger and a reported cash balance of
25.00 produce a 125.00 adjustment. Holdings worth 1000.00 remain unchanged,
so total owned value becomes 1025.00. Unvested awards remain outside net worth.

A hand-valued asset (type `property`: a house, a car) reconciles to its
value on the date: the difference posts against the system account
`equity.revaluation` as a change in value, not to the adjustments category
(see [Track a house or other asset](../hand-valued-assets/)).

A loan reconciles to the balance its lender states, entered as the statement
prints it (the amount owed, positive). Like an asset's, the difference posts
against `equity.revaluation`, not to the adjustments category, and needs no
review (see [Loans](../../explanation/balances/#loans)). On a loan's page in the
Purser UI, **Record balance** does the same.

Reconciling a credit card checks what the card owed on the statement date;
it does not change what you plan to pay. To make the upcoming card payment
the statement balance, record it on the payment instead (see
[Card statement balances](../../how-to/schedules-and-bills/#card-statement-balances)).

## Enter the balance as the statement shows it

Pass `statement_balance` exactly as it is printed, and Purser converts it:

| Account | The statement shows | You enter | Purser's ledger balance |
| --- | --- | --- | --- |
| Checking, savings, cash | 1250.00 in the account | `"1250.00"` | `1250.0000` |
| Credit card | 425.00 owed | `"425.00"` | `-425.0000` |
| Credit card | a 10.00 credit balance | `"-10.00"` | `10.0000` |

Purser keeps a card's balance negative when you owe money, so a statement's
positive amount owed is negated on the way in. Every amount in the answer is in
the ledger's sign, except `statement_balance`, which echoes what you entered.

## Pick the basis

Banks report one of two balances, so say which one the statement shows:

- `posted` (the default) counts cleared transactions only. This is the usual
  statement balance.
- `pending_inclusive` also counts pending transactions. It matches the
  "current balance" many banking sites show.

A pending hold dated before the statement date counts in `pending_inclusive`
and not in `posted`.

## Preview, then reconcile

On a synced account the Purser UI compares today's register with the latest
online balance. The **Not cleared** shortcut opens the rows waiting to clear,
with their count and total. Use the **All activity** tab to return to the
full register. When the two balances differ by an amount other than the
not-cleared total, **Difference** shows the full amount between them.
The date under **Online balance** is the bank's balance date. The account
header names the provider and shows when it last synced.
On a credit card with a saved limit, **Credit remaining** uses that limit
and today’s Purser balance. If the bank sends available credit, focus or hover
**Online balance** to see the bank’s figure.
Use the statement date and amount for an actual reconciliation.

For a read-only check first, use MCP `account_balance` or
`GET /accounts/{id}/balance`. Their `bank_snapshot` exposes the bank-reported
and available balances with ordinary read access. It is the **latest** feed
snapshot, not a statement balance at your requested `as_of` date, and its
comparison uses all live posting dates. Do not reconcile an old statement from
that live difference. Available balance is a separate bank quantity, not the
reconciliation target. See [Bank balance reads](../simplefin/#read-bank-balances-without-administration).

`POST /accounts/{id}/reconcile` needs write scope. Start with a dry run. It
runs the same computation and writes nothing:

```json
{
  "as_of": "2026-09-30",
  "statement_balance": "1250.00",
  "basis": "posted",
  "dry_run": true
}
```

```json
{
  "reconciliation_id": null,
  "account_id": "3f6c1e52-1b1e-4c55-9a7e-0b8f5d2a7c41",
  "as_of": "2026-09-30",
  "basis": "posted",
  "component": "balance",
  "statement_balance": "1250.0000",
  "target_balance": "1250.0000",
  "ledger_balance": "1225.0000",
  "adjustment": "25.0000",
  "adjustment_tx_id": null,
  "category": "expenses.reconciliation_adjustments",
  "balance_today": "1310.0000",
  "last_reconciled_on": "2026-09-30",
  "rows_cleared": 2,
  "dry_run": true
}
```

`ledger_balance` is Purser's balance on that date before the adjustment, and
`adjustment` is what it will post. `balance_today` is the account's balance
today with the adjustment, in the same basis. If the adjustment is not what
you expect, look for a missing or duplicated transaction before you commit.
Then send the same body without `dry_run`. The answer is the same, with the
new ids.

`as_of` is the statement date, today (in the household time zone, UTC by
default) or earlier. A future date is rejected, and so is a closed account;
nothing else is.

## What Purser records

- **One adjustment, when needed.** A difference becomes one ordinary posted
  transaction dated on the statement date, in the category
  `expenses.reconciliation_adjustments`, with the payee "Balance
  reconciliation". Its description names the bank's figure and the date, as
  the statement shows it ("Reconciled to 425.00 on 2026-09-30" for a card
  owing 425.00), with your note beside it. It
  [needs review](../../how-to/review-new-transactions/#reconciliation-adjustments),
  so you see every adjustment, including one an agent made: if you find what
  it was, recategorize or split it like any other transaction; if it is right
  as it is, accept it (`POST /transactions/{id}/accept-adjustment`, MCP
  `accept_reconciliation_adjustment`). Either way the account balance does
  not change. A hand-valued asset's change in value never needs review.
  The category is the one for every balance correction, and it is **never
  spending or income**: no spending total or budget counts it, and reports
  show it on its own line (see
  [Categories](../../explanation/categories/#balance-adjustments)).
- **A reconcile that already matches too.** When the register already matches,
  nothing is posted, and the reconciliation is still recorded with an
  adjustment of 0.
- **Last reconciled.** The account's `last_reconciled_on` (on
  `GET /accounts/{id}`, the accounts list and the agent tool `list_accounts`)
  is the newest date among its reconciliations that still stand. Voiding a
  reconciliation's adjustment takes it out, so that date moves back. It is
  information only: nothing is refused or checked because of it.
- **The rows the statement covered are cleared.** On an account with a bank
  feed, every posted transaction dated on or before the statement date that
  no bank row backs is marked cleared, as you would tick it off in Quicken:
  it leaves **Not cleared** and shows a check. `rows_cleared` counts them (a
  dry run counts what it would mark). Pending transactions and manual
  transactions still waiting for their bank row stay as they are; so does a
  split's account line waiting for its bank row. Voiding the adjustment
  leaves the marks: click a row's check to take its mark away (see
  [Register views](../../explanation/matching/#register-views)).
- **An audit row and an event.** Every reconciliation writes an audit row and
  emits [`account.reconciled`](../../reference/events-webhooks/). The audit
  row lists the rows it marked cleared.

## Reconcile oldest first

An adjustment dated on the statement date moves the balance of every later
day too. Reconciling statements in date order therefore posts each difference
once. Reconciling an earlier date after a later one moves the later date off
by the earlier adjustment.

For example, you reconcile December 31 to 1260.00, which posts 10.00, and then
November 30 to 760.00, which posts another 10.00. December 31 now reads
1270.00, and so does today. The answer's `balance_today` shows this at once.
Reconciling December 31 again posts -10.00 and puts it right, but the cleaner
order is November first, then December.

The same holds for a house's values or a loan's balances: enter a history of
them oldest first.

## When history changes later

A transaction dated on or before a reconciled date can still arrive or change
after you reconcile: a late import, an edit or correction, or a pending hold
that disappears. Purser does not re-check or rewrite the reconciliation when
that happens: the register is what it is told, and a bank-fed account's
[balance check](../simplefin/) shows today's difference from the bank.

For example, you reconcile September 30 to 1250.00, which posts 25.00 for a
deposit the register lacked, and then that 25.00 deposit, dated September 29,
imports late. September 30 now reads 1275.00. The adjustment was standing in
for the deposit: void it like any entry (`POST /transactions/{id}/void`, MCP
`void_transaction`), and September 30 reads 1250.00 again. Or reconcile
September 30 again: it posts -25.00, and the two adjustments net to nothing.
Voiding keeps the history cleaner.

### Undo a reconciliation

To take a reconciliation back, void its adjustment (reason `other`, with a
note). The balance on its date moves back by the adjustment, and the
reconciliation no longer counts for `last_reconciled_on`. Restore undoes the
void. Reconciling the same date again afterwards posts whatever difference
remains. A reconciliation that posted nothing has nothing to undo.

A house's or a loan's adjustment is a change in its value: undo it with
**Undo** (`reverse_value_change`) instead; void refuses it.

### Undo an adjustment you made for a duplicate

If you reconciled while a duplicate bank row was in the ledger, the
adjustment absorbed it. Void the duplicate itself (see
[Void a duplicate or information-only row](../../how-to/review-new-transactions/#void-a-duplicate-or-information-only-row)).
The balance on the statement date then moves by the duplicate's amount: void
the adjustment too, and both are gone.

## Reconcile the same date again

Nothing stops a second reconcile of a date. It posts whatever difference
remains between the figure and the register on that date:

- **A retry of the same figure** (an agent's retry after a timeout, say)
  posts nothing: `adjustment` is 0 and `adjustment_tx_id` is null. The first
  call's adjustment stands.
- **A different figure** (you mistyped the first one) posts the difference
  from the first. Both adjustments then need review. Voiding the wrong one
  and reconciling again leaves one adjustment for the true difference.
- **The other basis** on the same date posts the pending rows' amount, as you
  told it to.

A reconcile dated before a bank-fed account's
[starting balance](../starting-balance/) is absorbed by the starting balance
at the next sync: the starting balance gives way to rows older than the
account's first feed transaction, and an adjustment there is one of them, so
the date reads as before. The adjustment stays, and stays in review until you
void it.

## For agents

The MCP tool `reconcile_account` takes the same inputs and needs write scope.
`account` is a UUID or a path:

```json
{
  "account": "liabilities.card",
  "as_of": "2026-09-30",
  "statement_balance": "425.00",
  "dry_run": true
}
```

Do a dry run first, read `adjustment` back to the user, and commit only when
they agree. Never flip a card statement's sign yourself. Purser does that.
When backfilling several statements, go oldest first.

A loan statement reconciles the same way, its amount owed entered as printed
(positive); Purser posts the difference against `equity.revaluation`:

```json
{
  "account": "liabilities.mortgage",
  "as_of": "2026-09-30",
  "statement_balance": "250000.00"
}
```

The loan's register then reads `-250000.0000` on that date, the ledger sign
of an amount owed. Here too, never flip the sign yourself.

The design and its trade-offs are in
[`DESIGN.md`](https://github.com/mlamoure/purser/blob/main/DESIGN.md)
section 3.7 and decisions 61, 215 and 393.
