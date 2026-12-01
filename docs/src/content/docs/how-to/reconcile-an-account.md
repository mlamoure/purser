---
title: Reconcile an account
description: Match an account to its statement balance, see what Purser posts and records, and how a reconciliation stays honest when history changes afterwards.
---

Reconciling tells Purser "the statement says this account held X at the end
of this date". Purser compares X with its own balance for that date, posts one
adjustment for any difference, and records the claim. From then on, every read
of the account re-checks the claim, so a reconciled balance never goes stale
silently.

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

A loan balance is a valuation. Record a valuation for a loan instead, with
`POST /accounts/{id}/valuations` or the MCP tool `record_valuation` (see
[Recording a valuation](../../explanation/balances/#recording-a-valuation)).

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

For a read-only check first, use MCP `account_balance` or
`GET /accounts/{id}/balance`. Their `bank_snapshot` exposes the bank-reported
and available balances with ordinary read access. It is the **latest** feed
snapshot, not a statement balance at your requested `as_of` date, and its
comparison uses all live posting dates. Do not reconcile an old statement from
that live difference. Available balance is a separate bank quantity, not the
reconciliation target. See [Bank balance reads](../simplefin/#read-bank-balances-without-administration).

`POST /accounts/{id}/reconcile` needs write scope. Start with a dry run. It
runs the same computation, conflicts included, and writes nothing:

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
  "reconciled_through": "2026-09-30",
  "created": false,
  "dry_run": true
}
```

`ledger_balance` is Purser's balance on that date before any adjustment, and
`adjustment` is what it will post. If the adjustment is not what you expect,
look for a missing or duplicated transaction before you commit. Then send the
same body without `dry_run`. The answer is the same, with `created: true` and
the new ids.

`as_of` is the statement date, today (in the household time zone, UTC by default) or earlier. A future date is
rejected.

## What Purser records

- **One adjustment, when needed.** A difference becomes one ordinary posted
  transaction dated on the statement date, in the category
  `expenses.reconciliation_adjustments`, with the payee "Balance
  reconciliation". It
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
- **A clean reconcile too.** When the ledger already matches, nothing is
  posted, and the reconciliation is still recorded with an adjustment of 0.
- **The marker.** The account's `reconciled_through` moves to the statement
  date.
- **An audit row and an event.** Every reconciliation writes an audit row and
  emits [`account.reconciled`](../../reference/events-webhooks/).

## When history changes later

A transaction dated on or before a reconciled date can still arrive or change
after you reconcile: a late import, an edit or correction, or a pending hold
that disappears. Purser does not rewrite the reconciliation when that happens.
It re-checks the claim every time you read it:

- `GET /accounts/{id}` (and the accounts list) carries `reconciliation`, the
  latest reconciliation with `ledger_balance` (the balance on that date now),
  `difference` (ledger balance minus target) and `in_balance`. The `component`
  identifies cash-only brokerage claims. A changing share price cannot move a
  cash reconciliation; a backdated cash transaction can.
- `GET /accounts/{id}/reconciliations` lists every reconciliation, newest
  first, each re-checked the same way.
- The agent tool `list_accounts` carries the same check for each reconciled
  account.

For example, you reconcile September 30 to 1250.00, and then a 10.00 deposit
dated September 29 imports late. The reconciliation now reads
`"in_balance": false`, `"difference": "10.0000"`.

To resolve it, find the change. If it was entered by mistake, correct it, and
the reconciliation reads `in_balance` again. If it is real, the adjustment
posted at the time was probably standing in for it. Reconcile the next
statement: its adjustment nets the difference out, and the older
reconciliation stays visible as out of balance.

### Undo an adjustment you made for a duplicate

If you reconciled while a duplicate bank row was in the ledger, the
adjustment absorbed it. Void the duplicate itself (see
[Void a duplicate or information-only row](../../how-to/review-new-transactions/#void-a-duplicate-or-information-only-row)).
The void answers `reconciliation_affected: true` when the row is dated in the
reconciled period, and the reconciliation then reads out of balance by the
duplicate's amount. Reconcile again to the same statement: the new
adjustment takes the old one back, and the ledger says what happened. An
adjustment itself is never voided.

## Retries and conflicts

Retrying is safe. The same date, balance and basis returns the recorded result
with `created: false` while the ledger still matches. Once the ledger has moved,
the retry fails with 409 instead of looking like a success. The response body
`detail` says why:

| `detail.code` | Meaning |
| --- | --- |
| `reconciliation_moved` | This reconciliation is recorded, but the balance on that date has changed since. `detail.difference` is the ledger balance minus the target. |
| `reconciliation_conflict` | A different balance or basis is already recorded for that date. Each account has at most one reconciliation per date. |
| `reconciliation_out_of_order` | The date is before the account's latest reconciliation. Reconcile that date or a later one. |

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

A loan statement is not reconciled. Record its figure with the MCP
tool `record_valuation` (write scope), entered as printed, with
`convention` set to `statement`:

```json
{
  "account": "liabilities.mortgage",
  "as_of": "2026-09-30",
  "value": "250000.00",
  "convention": "statement"
}
```

Purser stores `-250000.0000`, the ledger sign of an amount owed, and reports it
as the loan's balance from then on. Without `convention`, `value` is read in
the ledger's sign, so a positive figure on a loan is refused rather than
recorded as an asset. Here too, never flip the sign yourself.

The design and its trade-offs are in
[`DESIGN.md`](https://github.com/mlamoure/purser/blob/main/DESIGN.md)
section 3.7 and decision 61.
