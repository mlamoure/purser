---
title: Transactions that need review
description: Purser flags a transaction only when there is something to fix — a bank transaction with no category, or a reconciliation adjustment — and the flag clears when you fix it.
---

Purser flags a transaction as **needs review** only when there is a reason,
and it tells you which:

- **No category.** A transaction the bank feed (SimpleFIN) brought in has no
  category: `expenses.uncategorized` or `income.uncategorized`, on the row or
  on a line of a split.
- **Reconciliation adjustment.** The difference Purser posted when you
  [reconciled an account](../../how-to/reconcile-an-account/) and your
  statement did not agree with the ledger.

Nothing else is ever flagged. Rows you type in, rows your agent writes, QIF
and CSV files you import, starting balances, brokerage balance adjustments,
changes in an asset's value, linked transfers and upcoming rows a schedule
expects never need review. Who or what wrote a row does not matter either: a
bank transaction your rule or Purser's payee memory already filed is as done as one
you filed yourself.

The flag is not a mark someone sets. Purser reads it from the row every time,
so it clears the moment the reason is gone, and nothing needs to be marked
as reviewed.

## Rows with no category

A bank transaction needs review while it has no category. It clears as soon as
anything gives it one: a rule, Purser's memory of the payee, the AI
categorizer, you, or your agent. A split clears when none of its lines is
uncategorized.

The flag follows the bank line, not the row id. If you edit a posted bank transaction
(its payee, say) without giving it a category, the corrected row still
needs review; once the bank posts a pending row, the pending row drops out and
the posted row is the one that counts. A linked posted row keeps the
category or split applied to the pending row. When Purser has no link
between the rows, it handles the posting as a new bank transaction.

When you file the same payee over and over, write a rule so it never comes
back: see [Write deterministic rules](../../how-to/rules/).

You can turn this reason off on the **Categories** tab of **Settings ->
Categories** (the `review_uncategorized` setting,
`PURSER_REVIEW_UNCATEGORIZED`). Rows with no category then stay
uncategorized without a flag; reconciliation adjustments are still flagged.

If you use the AI categorizer, its confidence floor decides how sure it must
be before it files a row (`ai_min_confidence`, 0.7 by default; **Minimum
confidence** on the **AI categorization** tab of **Settings -> Categories**,
as a percentage). A guess below the floor is not applied: the row stays
uncategorized, so it needs review. See
[Configuration](../../reference/configuration/). If the model identifies
a possible transfer, Purser records the answer and leaves the row for
[transfer matching](../../how-to/transfers/).

A bank transaction held for a scheduled transfer waits for the other account's
bank transaction. Purser leaves it out of the automatic categorization pass while
it waits. You can still set a category directly in the Purser UI.

### Imported rows with no category

Rows with no category that did not come from the bank feed (a QIF, CSV or
Quicken history, rows you or an agent entered) never need review one by one,
but they leave your spending and income reports for those years under
"Uncategorized". Purser counts them so you can see them: **Needs attention**
lists them as one recommendation, **Other uncategorized transactions**, with
how many there are and their first and last dates, and **Show them** opens
**Transactions** searched to them (`category:uncategorized
-is:needs-review status:pending,posted`). With the `review_uncategorized` setting off, bank transactions
with no category are counted there too. Over REST the count is
`uncategorized_other` in `GET /transactions/review-summary`; an agent finds it
in `describe` and `needs_attention`.

If you mean to leave that history as it is, **Snooze 30d** hides the
recommendation for 30 days and **Don't show this again** hides it for good.
Only the recommendation goes: the count stays in
`GET /transactions/review-summary`. The page then says what it did, with
**Undo** beside it. Once you have left the page, the web app has no button to
bring it back: `POST /attention/dismiss` with
`{"kind": "uncategorized_other", "decision": "restore"}` (write scope) does,
or ask your agent (`dismiss_recommendation` with `decision` `restore`).

The AI categorizer is sent at most a set number of transactions a day (200
by default, **Daily limit** on the same tab), newest first, and each
transaction once per model. So after importing years of history, older rows
with no category wait their turn, and a row the model could not place stays
uncategorized until you file it. To get the model's answer for a particular
row, use **Send to AI for categorization** on a row with no category, or
**Recategorize with AI** in the **…** (More actions) menu of a row that has
one, in its register or on the Transactions page.
See [Use a local model](../../how-to/local-model/#how-many-transactions-are-sent).

## Reconciliation adjustments

When a reconcile posts an adjustment to
`expenses.reconciliation_adjustments`, that row needs review until you deal
with it in one of these ways:

- **Explain it.** If you find what the difference was (a fee, a missed
  deposit), recategorize the row, or split it into what it really was. Once
  no part of it is on `expenses.reconciliation_adjustments`, it no longer
  needs review.
- **Accept it.** If the difference is right as it is, accept it: in the web
  app, **Accept…** on the row in the account's register. The
  acceptance is recorded on the reconciliation, with who accepted it and when,
  and in the audit log (`reconciliation.adjustment_accepted`), with your note
  if you give one. The row's history shows the acceptance and the note to
  everyone who can read the row.
- **Void it.** If you have since recorded the rows it stood for (the missed
  deposit itself, say), or the reconciliation was a mistake, void the
  adjustment like any row: that is how a reconciliation is undone. A voided
  adjustment no longer needs review.

A change in a hand-valued asset's value (a reconcile of a property account) is
never flagged.

## Finding them

In the web app, a row that needs review carries a **Needs review** badge in
its register, its reason (**no category** or **reconciliation adjustment**)
in the badge's tooltip, and the **Needs review** button, which shows how many
rows need it, narrows the register to those rows.
The **Needs attention** page lists them as two types, **Uncategorized
transactions** and **Reconciliation adjustments**. Choose a category on the
transaction's row. A split and a reconciliation adjustment open the register.

A manual transaction never needs category review. Use **Add transaction** to
record it before the bank reports it. It counts from its date. On a synced
account, it appears under **Not cleared** until the bank's transaction matches it. On a
loan or property it never does, because no bank transaction has to come for it. On a
checking, savings, cash or credit-card account with no bank feed, it stays there
until you [mark it cleared](../../how-to/reconcile-an-account/#an-account-with-no-bank-feed).
A future-dated transaction stays under **Upcoming** until its date. See
[Register views](../../explanation/matching/#register-views) and
[Manual transactions](../../explanation/matching/#manual-transactions).

The clearing mark describes what the bank has sent, or that you marked the
row cleared because the bank's balance already has it
([Register views](../../explanation/matching/#register-views)). Rules, AI
categorization and your own category edits keep the mark on the row.

To see where a row came from, use the **History** button beside its **More
actions** menu (it shows when you point at or tab into the row, and always on
a touch screen). Resting the pointer on it previews the history; clicking it
keeps it open until you close it. It says who created the row, how and when:
a person signed in to Purser, an API token by its name (or, for a token you
may not manage, whose token it is), the bank feed and its connection, a file
import, or Purser itself, and the row's text from where it came: **Bank text**
from the bank feed, **Imported text** from a file, **Text entered** on an older
manual transaction. Under that come the changes since (a memo added, changed
or removed among them), newest first, as
far back as the audit log keeps them; an admin can open each change in the
**Audit log**. Over REST it is `GET /transactions/{transaction_id}/history`.

The register shows nothing for how a row got its category: the history says
it. A rule's change names the rule ("Category set Groceries by the rule
“Example Grocer → Groceries”", "Payee renamed from EXMPL GROCER 10234 to
Example Grocer, by the rule “EXMPL GROCER → Example Grocer”"), an archived
rule included. A category Purser chose on its own says **automatically** and,
on newer rows, why: from the payee's earlier rows or as a
payment on a loan. The AI's choice says how sure it was ("by AI (82% sure)"),
and a transfer Purser linked from two bank transactions says "Linked as a transfer
automatically", with the rule when one declared the pair. Agents still read
the source as `category_source` on a transaction (every row with
`with_category_provenance=true`; a pending bank transaction always).

Over the REST API:

| What | How |
| --- | --- |
| Is this row flagged, and why | `needs_review` and `review_reason` (`uncategorized` or `reconciliation_adjustment`, else null) on every row from `GET /transactions` and `GET /transactions/{id}` |
| Only the flagged rows | `GET /transactions?needs_review=true` (`false` is every other row) |
| The same in a search | `is:needs-review` (`-is:needs-review` is every other row; see [Transactions and search](../../how-to/search-transactions/)) |
| Counts by reason and account | `GET /transactions/review-summary` |
| The rows with what it takes to fix them | `GET /transactions/review-batch`, newest first, at most 25 a call: `reason` keeps one reason, `offset` pages on, and `remaining` counts the rows after this page |
| Accept an adjustment | `POST /transactions/{id}/accept-adjustment`, optionally with `{"note": "..."}` (write scope; repeating it changes nothing) |
| Categorize many rows at once | `POST /transactions/categorize` with `{"rows": [{"transaction_id": "...", "category": "expenses.dining"}]}`, or `{"transaction_ids": ["..."], "category": "expenses.dining"}` (write scope; 1 to 500 rows; `"dry_run": true` changes nothing). Each row answers `changed` (with the id that carries the category now), `unchanged` (it already had it, and it is recorded as your choice) or `refused` with the reason; a refused row never stops the others. An agent uses `categorize_transactions`. See [Categorize many at once](#categorize-many-at-once) |
| Ask the AI categorizer about chosen rows | `POST /categorize/ask` with `{"transaction_ids": ["..."]}` (write scope; 1 to 100 ids; `"dry_run": true` changes no category). With an API token each transaction sent counts toward the AI daily limit. Needs a provider set up. |

### Categorize many at once

`POST /transactions/categorize` changes every row it is sent inside one
call, and every row it is sent stays locked until the call ends, whether
it was changed or not. A bank sync
that touches one of those rows at the same moment can collide with it:
the database stops one side, the call answers 409, and sending it again
works. On a slow host, send smaller batches. If the answer is lost and you
send the same rows again, the rows the first call changed come back
`unchanged`: their category is already set.

A row that already has the category you name comes back `unchanged` too, and
Purser records that category as your choice: no rule you apply to past
transactions, automatic transfer link or match replaces it. The transaction
itself is not rewritten. Your confirmation is also the latest choice for its
payee, so confirming a batch of old transactions makes their category the one
the payee's next new transaction gets. Naming the same category on a single
transaction does the same.

A transaction whose category you confirmed reads `person` in
`category_source`. To take the choice back, set the transaction to
Uncategorized: a rule may then file it again, and the category it gets is
the rule's.

Read `needs_review` rather than working it out yourself: the server applies the
one rule above, and every count uses the same rule.

## In Needs attention

A reconciliation adjustment is a problem: it counts toward the number beside
**Needs attention** in the navigation for as long as it waits. A transaction
with no category is a decision, and it counts only while it is recent: its
transaction date is within the look-back window, the last 90 days unless an
admin changes it under **Settings -> General**. Under **Uncategorized
transactions**, the newest 25 appear first. **Show N more** loads the next
rows. Use **Show in Transactions** beside the older count to find earlier
uncategorized bank transactions. Transactions stay available in the register
regardless of their age. See
[What the number counts](../../how-to/suggestions/#what-the-number-counts)
and [Change the look-back window](../../how-to/suggestions/#change-the-look-back-window).

## Correct a payee's display name

Open **Settings → Payees** and find the payee by its current name or a bank
variant. Choose **Edit display name**, check which payee you are editing, and
save the spelling you want. It appears on that payee's past and future
transactions and schedules, including its aliases. Purser keeps the original
bank text and posted records.

If another payee already uses the spelling, choose a different name.
**Restore original name** clears the correction. To change the payee on just
one transaction, edit that transaction in the register.

## Edit a posted transaction

In the register, choose **More actions → Edit transaction** to change the date,
amount, payee, description, or category of a posted transaction. For a split,
open its lines to change the transaction amount or distribute it differently.
You can correct an existing transaction in a hidden or closed account. Setting
categories on many transactions at once skips the ones in a closed account:
[reopen it](../../explanation/ledger/#closed-and-reopened-accounts) first, or
edit them one at a time.

The **Memo** and the [**Tags**](../../how-to/search-transactions/#tag-your-transactions)
are notes beside the transaction: changing only those saves at once with
**Save**, with nothing to review and no correction.

To take a payee off a transaction, clear the field and save. Over the API, send
`"payee": null` to `PATCH /transactions/{id}`; leave `payee` out to keep it.

Choose **Review edit** (or **Review split edit**) to see the balance changes.
A description edit keeps an existing match. If the edited amount would
break a match, the preview lists the entries that would be released, including
any other paycheck covered by the same bank transaction. **Back to edit** keeps your
draft. **Remove match and save edit** applies both changes together. After
saving, **Undo edit** in the register reverses the edit.

## Void a duplicate or information-only row

Some bank transactions should not count at all:

- **A duplicate.** The bank delivered one charge twice, the second copy a day
  later or with a store number added, so Purser could not tell it from a
  second purchase. Only you can.
- **An information-only row.** Some lenders list each month's interest as its
  own transaction beside a payment that already includes it. Once you record the
  payment as principal plus interest, the interest row counts it twice.

In its account's register, open the row's **More actions** menu, pick
**Void…** and confirm, with a note if you want one. For a duplicate, void one
copy and leave the other: Purser does not check that the other still counts.
The row is not deleted. A posted row is corrected to zero, so it stays in the
ledger as history, every balance counts it once, and no later sync, backfill
or refetch brings it back. Voided rows are hidden from the register; turn on
**Show voided** in the register's toolbar to see them, each with a **VOID**
badge under its payee and its note in the tooltip on **Voided**. The row's
history says who voided it and when, with the note. **Restore** in the row's
**More actions** menu undoes the void.
A voided row matches no bill, whichever row of its history a match names,
and a row a bill's match holds is not voided until you unmatch it. Two voids,
or two restores, of one row sent at the same moment do it once: the second is
refused as already voided or already restored.

Void only a row that should not exist. A real row in the wrong category is
recategorized, and a balance that differs from the bank with no wrong row is
a reconciliation (see [Reconcile an account](../../how-to/reconcile-an-account/)),
never a void. A transfer with a bank transaction behind it, a split, a securities
trade's cash and Purser's own entries (a starting balance, a balance true-up)
are not voided; the refusal says what to do instead. A transfer you, an agent
or a schedule entered, with no bank transaction on either side, is voided like any
row. A reconciliation adjustment is voided like any row
(see [Reconcile an account](../../how-to/reconcile-an-account/#undo-a-reconciliation)).

A voided pending is listed with **Show voided** on too, and can be restored
while the bank has not posted it. Voiding a pending never holds back the
charge the bank later posts: if the bank posts it under the same identity,
the posted row comes in and counts, the void ends, and Purser says so once
(`whats_new` and the `transaction.void_posted` event). If that posted row
should not count either, void it too. If the bank posted the charge under
another description, a restore names that row instead.

If an account's starting balance was set from the bank and a row it counted
was imported again since (a purge and replay), Purser cannot tell what the
starting balance counted for it, so the void is refused until you set the
starting balance again in place: one call, `POST
/accounts/{id}/starting-balance` with `{"reset": true}` (or the agent's
`set_starting_balance` with `reset=true`), then void.

Over REST: `POST /transactions/{id}/void` (`note` is optional; `dry_run`
checks without writing) and `POST /transactions/{id}/restore`. `GET /transactions?include_voided=true`
lists the voided rows, each with `void`. Each void and restore emits
`transaction.voided` or `transaction.restored`.

## With an agent

`describe` and `whats_new` say how many transactions need review and why,
and `needs_attention` lists them as its `uncategorized` and
`reconciliation_adjustments` types, with the look-back window in `days`.
`review_batch` lists them, newest first and at most 25 a call (`reason` keeps
one reason, `offset` pages on), each with its reason, account, payee,
description, amount and category. Your agent
categorizes a row with no category with `update_transaction` (and proposes a
rule for a payee that keeps coming back), and either recategorizes, splits or
accepts a reconciliation adjustment (`accept_reconciliation_adjustment`).
Nothing needs to be marked afterwards: a fixed row drops off the list. A row
that should not count at all is voided with `void_transaction` (and restored
with `restore=true`); a voided row never needs review, even when it had no
category.

If you have set up the AI categorizer and want its answer rather than your
agent's, the agent can ask it about the rows you name with
`recategorize_with_ai`.

## See also

- [Reconcile an account](../../how-to/reconcile-an-account/)
- [Write deterministic rules](../../how-to/rules/)
- [Use a local model](../../how-to/local-model/)
- [What needs your attention](../../how-to/suggestions/#what-needs-your-attention)
