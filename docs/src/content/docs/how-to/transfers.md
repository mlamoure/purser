---
title: Manage transfers
description: How Purser links the two sides of a transfer deterministically, when it asks first, and how to convert, absorb, and unlink.
---

A transfer between your own accounts is not spending. In Purser it is **one
transaction with two real-account postings** — money leaving `assets.checking`
and arriving in `assets.savings` — not two unrelated rows. Getting the two bank
sides joined into that single transaction is what this page is about. A loan
payment whose bank sides differ by its interest is the one variation: it adds a
single interest/fee posting (see
[Confirm a split loan payment](../../how-to/transfers/#confirm-a-split-loan-payment)).

If you have already split a bank transaction, its individual lines stay with the split.
To match an account line to a bank transaction, use **Match…** in the account's register.

## Check where a transfer cleared

Choose **Transfer details…** in the row menu of a transfer or a split to see
each account. **Cleared** shows when the bank confirmed it or you did.
**Waiting** means the account still expects its bank transaction. **Not
tracked** tells you when Purser has no bank transaction to look for.

Once a transfer has waited the number of days set for its account, the
register says how many transfers are still waiting to clear. Select that label to see which accounts are waiting. On a split,
the count follows the transfers in its lines. The split's own account shows
its state in the details.

If a transfer is already in the bank's balance, use **Mark cleared** beside
the account. The label updates and your balance stays the same. Purser can
still match the bank transaction when it arrives. **Undo** removes your mark.

## Choose when Purser reminds you

In **Account options**, choose **Transfer settings…**. Under **Transfers**,
set **Tell me if a transfer hasn't arrived after** to 3, 7, 14 or 30 days,
or Never. An account whose bank sends its transactions starts at 7 days.
A manual account, loan or property starts at Never. A saved choice stays
when you connect or disconnect that account. Choose the option marked
**(default)** to follow the default again.

When the wait is up, the register label and the Late transfers item in
**Needs attention** use the affected account's setting. Select the item
to open its transaction. **Find transaction** searches that account's bank
transactions. **Mark cleared** confirms that the money is in its balance.
**Transfer settings…** opens the account's setting.

If the account gets bank transactions, Purser needs a successful sync
that includes it on or after the reminder date and a bank transaction
previously delivered to that account. A matching bank transaction
or a match ready for review takes priority. The register still shows transfer
labels for transactions dated before the upgrade. Needs attention shows
reminders from that history only for pending transfers that the old unmatched
list covered.

## Deterministic auto-linking

At import (and on the daily sweep), Purser looks for opposite-amount pairs
across accounts whose dates are at most the household's **transfer window**
apart: 5 days unless an administrator changes it under Settings -> General
(**Transfer window**, 0 to 7 days; `transfer_window_days` in
`PUT /config`). A pair is
**auto-linked** only when the amount-and-window match is joined by a
**signal**:

- a **name signal** — a transfer or payment-style keyword (`transfer`, `xfer`,
  `payment`, `autopay`, ...) or the counterparty account's own name in the
  text;
- a **declared pair** — an active `transfer_link` rule for the two accounts,
  which can also give that pair its own window (see
  [Declared pairs and their window](../../how-to/transfers/#declared-pairs-and-their-window));
- a **scheduled transfer** — a transfer schedule's instance covers the pair
  (see [Scheduled transfers](../../how-to/transfers/#scheduled-transfers) below).

When a signal is present the two one-sided rows are linked into a single transfer
and the originals are voided with links back. This is deterministic by design
— no scoring, no guessing.

A pair links on its own only when it is the **only** candidate for both its
rows, counting both kinds: another bank transaction of exactly the opposite amount, and
a transfer waiting for its other side (below). When a row has two candidates
inside the window (on two accounts, two the same day, or a bank transaction and a
waiting transfer), nothing links or joins on its own, whatever the text, a
`transfer_link` rule or a categorize rule's `[account]` says: each pair becomes
a card, and you choose.
A pending row counts as a candidate too, unless it is the pending copy of a
posted row already there. Candidates are listed nearest date first. A link
already made stays when a second row arrives later.

Every automatic link is **logged, evented, badged, and reversible**: it writes an
audit row, emits a `transfer.auto_linked` event whose `signal` names what
linked it — `rule:<rule id>`, `categorize_rule:<rule id>`, `name` or `schedule:<schedule id>`, the first
that applies — shows a badge in the register, and can be undone with unlink.
A register names a transfer by its other account, from the side you are
looking at: "Transfer to Savings" in the account the money left, "Transfer
from Checking" in the one it reached, with the row's payee or description on
the line under it. The Transactions page and the Overview's recent
transactions list a transfer once, under the account the money left, by the
same name.
The auto path acts on **posted rows only**; pending pairs stay confirm-first
until they post. To have every pair wait for you instead, choose **Recommend
(needs approval)** under Settings -> General -> **When a bank transaction arrives for
something Purser already recorded** (`auto_match`; the default is **Match on
its own when certain**). That one option covers bills, manual transactions and split
entries too, and a categorization rule naming the other account
then leaves the pair to its card as well (when that account has its own bank
feed, before its row has even arrived). Under Recommend a bank transaction for a
transfer you recorded yourself waits for your approval too: until you accept
its card, the transfer's side and the bank transaction both count.

Pairs farther apart than the window, up to **7 days**, are recommended:
they become candidates (below) and are not linked on their own, whatever their
text and under either matching choice, unless a `transfer_link` rule's own
wider window covers the pair (see
[Declared pairs and their window](../../how-to/transfers/#declared-pairs-and-their-window)).
Past 7 days Purser neither links nor recommends a pair on its own, a rule's own
window aside; you can still link any two rows yourself (see
[Link two rows by hand](../../how-to/transfers/#link-two-rows-by-hand)).

## Scheduled transfers

A [transfer schedule](../../how-to/schedules-and-bills/#recurring-transfers)
names the two accounts, amount and date. By default its occurrence enters as
a pending transfer on the due date and counts on both accounts. A match
proposal keeps the occurrence planned. The first
bank transaction that fits establishes the transfer amount. The other bank transaction then
clears its side at that amount. An account without a feed keeps its entered
amount. Unlink restores the bank transaction and leaves the transfer on both
accounts, with the released side uncleared. Use Void if the transfer did
not happen.

When the occurrence is still planned and its other account has no bank
feed, the fed account's bank transaction matches it by becoming the transfer: the
row moves the money to the account without a feed, at the bank's amount, so
both balances change. Undoing that match gives the bank transaction its earlier
category back and the occurrence is planned again; if a row on the other
account was joined to the transfer since, unlink it first. A bank transaction whose
category you chose yourself is proposed rather than matched on its own;
accepting the proposal makes it the transfer.

While the occurrence is still planned, the
schedule can link its two bank transactions even when their descriptions carry no
transfer keyword. A pair is covered when an instance of an **active**
transfer schedule:

- names the same two accounts, in the same direction;
- has the pair's amount: **exactly**, or for an estimated instance any amount
  its amount match allows (below);
- is dated within the transfer window of **both** legs.

The bank legs of a transfer often post a day or more apart, and the nightly
job matches expectations before it links transfers, so the first leg is
usually matched to the instance by the time its counterpart arrives — proposed
when only the amount and date agree, matched outright when the description
agrees too. That leg stays linkable: a bank transaction matched to an expected
transfer still pairs with a row on that transfer's other account (never with
anything else), so the pair links whichever side posts first. Either way the
instance ends up **matched once, to the linked transfer**: a confirmed match
moves onto it, a proposal is replaced by an automatic match on it, and
an instance that was still open is matched to it at link time. The
linked transfer is then matched, so no other expectation can claim it. A bank
transaction matched to an ordinary bill is never pulled into a transfer this way.

An estimated instance links any two bank transactions whose amount its
[amount match](../../how-to/schedules-and-bills/#how-much-the-amount-may-differ)
allows (any amount, unless you set a limit). When a fixed instance, or one with a
limit, is off (the card statement says 8,347.00, not the amount on the
schedule), override the instance to the statement amount
([Rules and instances](../../how-to/schedules-and-bills/#rules-and-instances)). Both
of its legs move, and an instance at exactly the bank's amount is a signal
again, so the payment links when its bank transactions arrive.

## Confirm-first candidates

An amount-and-window pair with **no** signal, and any pair farther apart than
the window but at most 7 days apart (or within the wider window of a
`transfer_link` rule declaring it), is a **candidate**, not an auto-link: it looks like a transfer but Purser will not link it silently. A
bank transaction already matched to an expected transfer is still listed with its
counterpart, and confirming the pair carries the match onto the transfer.
Posted rows pair first, as the auto-linker pairs them; a pending row pairs
only with what is left, so it never takes a posted row's counterpart.
Positive rows explicitly labeled as refunds, cash-back/reward credits,
dividends or earned-interest credits are excluded from this amount-and-date
candidate search. A coincidentally equal debit is not evidence that an earned
credit moved between your accounts. Explicit confirmation remains available
when you have verified that the bank mislabeled a genuine transfer.

Transfer recommendations ignore categories. A bank transaction a rule, payee memory,
the AI, you or an agent categorized is a candidate exactly as an uncategorized
one is: it gets the **Possible transfers** card and the register's **Link
transfer**. The one exception is the card: a pair with no transfer signal
**both** of whose rows a rule, you, an agent or a file import filed under a
category (a card purchase and a statement credit of the same amount on another
card, say) gets no card, and an open one is withdrawn at the next sync. A
transfer signal is a transfer word such as "payment" or the other account's
name in either row, a transfer rule for the two accounts, or a transfer
schedule between them. The register's **Link transfer** still lists the pair.
A pair with one filed row, or rows filed only by payee memory or the AI, keeps
its card. If your rules file both sides of your card payments under a category
and their texts carry no signal, link those pairs from the register. Correcting a posted row writes a reversal and a replacement, and
the replacement carries the bank line on. Linking on its own is narrower: a row
the categorize pass categorized (a rule, payee memory or the AI) links, absorbs
and gets its card just as the original would have, but a row **you** (or an
agent) categorized by hand is never linked automatically. The category you
chose is a decision, so a pair that would link on its own is offered as a card
instead, when its newer row is at most 60 days old; an older pair appears only
in the register's **Link transfer** list. Editing only its payee or memo is no such decision: the row
stays uncategorized and still links. Linking a pair makes the row a transfer,
so its category goes; unlink gives the two rows back as they were. Confirming
ids you read before the categorize pass corrected one of them links the
replacement.

You meet candidates in two places:

- **The suggestions inbox.** After each import and the nightly matching job,
  a candidate whose two sides have both posted, the newer in the last **60
  days**, becomes a `transfer_pair` card under **Possible transfers** in Needs
  attention (and in MCP
  `list_suggestions`), and Purser emits one `transfer.candidate` event for
  it. A pair with a bank transaction still pending waits until it posts (a pending
  transfer you typed yourself does not hold its card back). **Link as transfer**
  opens the link's options (its rule, below) and links the pair; **Not a
  transfer** remembers that it is not one; snooze hides it for 30 days. See the [suggestions inbox](../../how-to/suggestions/).
- **The register.** Every candidate, however old, shows **Link transfer**
  in its rows' category cell, and **Not a transfer** beside it. Over the API the
  list is `GET /matching/transfer-candidates`: the whole history of every
  account by default, `?account=<id or path>` for the pairs with a row on one
  account (what that account's register reads; a transfer's row is on both of
  its accounts), and `?lookback_days=N` for pairs whose newer side is at most
  N days old. The filters combine, and a filtered list holds the same pairs
  as the whole one. Each pair names its inbox card as `suggestion_id` when it
  has one. Reading the list changes nothing.

To link a pair yourself, use the card, the register's Link transfer, or
`confirm_transfer` (MCP) / `POST /matching/confirm-transfer`. Or leave it as
two categorized rows.

### Manual transactions

A row you (or an agent) typed in is a candidate too: a cash wallet or payment
app you keep by hand, where you record "+50.00 from Checking" and Checking's
bank transaction "-50.00 ONLINE PMT 8812" arrives from the feed. The same rules apply
(exact opposite amount, two accounts, the transfer window, then up to 7 days),
on any account, with or without a bank feed, pending, posted, or an entry
still waiting for its bank transaction. The Purser UI shows a clearing mark for each
account's own side of a transfer. Two entries that both still
wait for their banks are never offered as a pair: neither bank has reported
the money yet. Once an entry's own bank transaction has arrived, that bank transaction stands
for it, and the entry itself is no longer offered.

- **Right after you save it**, the register shows **Recommended transfer** on
  the new row, with **Link transfer**; pointing at it or tabbing to it
  previews the other side: its account, its row's date and the bank's text. The answer
  to `POST /transactions` and `PATCH /transactions/{id}` (and MCP
  `create_transaction` / `update_transaction`) lists the row's
  `transfer_candidates`, nearest first; `confirm_transfer` links one.
- The nightly matching job and the pass after each sync file its card, as for
  bank transactions. The card does not wait for a row you entered to post.
- **Transfer to** finds a row you entered on the other account, from either
  side, instead of recording a second side next to it.

Purser does not link a row you entered on its own, whatever its text says, and
a rule's `[account]` answer never pairs with it (the pair is a card
instead). The one exception is an active **transfer rule** you made for the two
accounts: it links a posted row you entered, as it links bank transactions, when the
pair is the only fit both ways and the household option is "Match on its own
when certain". Its start date bounds what it reaches; unlink undoes a link.

Once linked, a row you entered on an account with a bank feed keeps waiting
for that account's own bank transaction: when it arrives, it joins the transfer
instead of counting the money again. A second row you enter is never joined
into a side a row already filled. On an account with no feed that side never
gets a bank transaction, so a rule that links a repeating pair may offer this
period's row as a card while last period's transfer is still within the
window.

A loan or property whose feed reports its balance behaves like an account
with no feed here: nothing on it waits for its own bank transaction. A transfer into
it is the paying account's bank transaction alone, and a lender transaction of exactly that
amount still joins it; the lender's other transactions stay its own (see
[Loans](../../explanation/balances/#loans)). A transfer pays the whole
amount to the loan, so to track the interest, pay with a split instead: a
loan line for the principal and an interest line.

### When a rule names an account

On an account with bank sync, the rule's answer waits for that account's
bank transaction. When both banks have posted the two sides, Purser checks that the
amounts cancel in the same currency, the dates are within your transfer
window, and each row has only one fit. **When certain** can link the pair
automatically. **Recommend** leaves it for you to approve. When a row has
two fits in the window, the Purser UI offers both. A rule can
still record the other side on an account with no feed.

A scheduled payment between two accounts with bank feeds matches the
first bank transaction that fits the schedule, from either account, before or after
it enters the register; the other bank's transaction joins it when it arrives (see
[Schedules and bills](../schedules-and-bills/)). If more than one schedule
fits, review the match proposal. Under
**Recommend**, when both banks have reported a scheduled payment that was
already entered, the two bank transactions are one card: accepting it records both
as that payment, once on each account.

If Purser already grouped the bank receipts into a transfer, a pending
scheduled or manual transfer can match that bank transfer. Use **Find
transfer** in the Purser UI to pick a posted transfer, or accept the match
proposal when Purser offers one. The bank transfer keeps its receipts.
Undo brings the original pending transaction back.

### Link two rows by hand

`confirm_transfer` links any two one-sided rows of opposite amounts on two
accounts, whatever their dates. In the register, choose **Transfer to X** as
a row's category: when X has rows of the opposite amount, whatever their
dates, the register lists up to five of them, nearest first and the nearest
picked: **Link** it, with its rule's options, or choose **None** to record the
row as a transfer to X on its own. When X has no such row, the row becomes a
transfer to X at once (joining a transfer already waiting for it on X, with no
rule offered). The list is
`GET /matching/transfer-partners?transaction_id=...&account=...`, a plain read.

A `transfer` answer from AI categorization leaves the transaction and its
category as they were. Purser looks for potential pairs using the same
criteria as for other rows.

### Not a transfer

Rejecting a candidate is remembered, and not only by the inbox. Purser never
links that pair automatically again: not by a keyword in the bank text, not by
a `transfer_link` rule you activate later (its projected link count leaves the
pair out, so the count you confirm is still what gets linked), and not by a
rule conversion to `[account]` — a rule answer that names the
other row's account counts as no answer at all, so neither row becomes a
transfer to the other's account by automation (the categorize pass leaves
the row to its next tier; a rule's apply-history skips it and reports
`skipped_not_a_transfer`). The pair also leaves the candidate list.
Each row stays free for its real counterpart, though: if the money actually
went to another of your accounts, that pair can still link or become a card.
The rejection follows each row through what comes after it — the posted row
the bank replaces a pending one with (also while an outage repair or a
manual re-fetch has brought the posted row in but no regular sync has
retired the pending yet), the replacement a correction writes, and the copy
an unlink brings back — so it holds for the same bank lines, and rejecting
by the old ids or the new ones is the same rejection.

The register's **Not a transfer** button rejects through the pair's card when it has one. For an older
pair with no card, it uses:

```bash
curl -sX POST https://purser.example.com/matching/transfer-candidates/reject \
  -H "Authorization: Bearer $PURSER_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"outgoing_id": "CHECKING_ROW_ID", "incoming_id": "SAVINGS_ROW_ID"}'
```

It needs **write** scope, like deciding a card. Repeating it changes nothing
(`already_rejected: true`). To link a rejected pair after all, confirm it
explicitly; like an unlink, a rejection binds only the automatic paths.

## Link these automatically from now on

Every action that links two existing rows offers to link their like on its
own from now on: **Link as transfer** (the register, an inbox card, Needs
attention), **Transfer to X** when it pairs with a row X already has,
**Match to the split entry** on a split's card, and a match of one split
entry with one bank transaction (a match of several offers no rule: those are never
matched on their own).
Before you link, the dialog shows the `transfer_link` rule it would make, as
a sentence: the two accounts (in either direction), the payee on the rows,
the window the pair needed, and the pair's date as its start. Tick **Link
these automatically from now on** and the rule is created, active, with the
link.

- **Who.** The payee of the rows: between two bank transactions the paying side's,
  else the other's; beside a manual transaction the bank transaction's, the text
  that recurs; for a split, the split's payee. When the payee carries a
  reference number that changes with every payment
  (`ALEX EXAMPLE IAT **********0817`), the rule takes the start of the payee
  instead, the words before the number, so every spelling is one rule (see
  [A pair scoped to the start of a payee](../../how-to/rules/#a-pair-scoped-to-the-start-of-a-payee)).
  Rows with no payee draft a rule for the whole pair, never ticked for you.
- **On by default when it repeats.** The box is ticked, and the dialog says
  why, when the rule would link another pair of your history now, or the
  payee was on another link between the same two accounts within the last
  400 days ("You've linked this 3 times"). The first link of a new monthly
  transfer is unticked; so is a pair an **active** transfer schedule covers
  (the schedule links those payments as they arrive).
- **Going forward.** The rule starts on the linked pair's date. The dialog
  says how many later pairs it also covers; the next sync links them (or,
  under the matching option **Recommend**, offers them as cards).
  **Also link the N earlier ones** (unticked by default, shown only when
  there are earlier ones) starts the rule with no date and links at once
  every pair it covers now, the later ones too; the count you confirm is
  that total, and the link is refused (nothing written) if it changed
  meanwhile.
- **A rule already covers it.** When a rule for the two accounts already
  covers the payee, the dialog names it instead (active, paused or a draft),
  with **Edit**, and no second rule is made.
- **Adjust...** links with the rule and opens it in **Settings -> Rules**,
  where every part of it can be changed.

Over the API, `POST /matching/link-preview` with the rows' `transaction_ids`
answers what the dialog shows (the rule, `covered_by`, `repeats` and why,
`earlier` — every pair it would link now, the later ones included — `later`,
and `automatic`, the household option); MCP `preview_link_rule` the same. The link calls
(`POST /matching/confirm-transfer`, accepting a `transfer_pair` or
`split_backing` card with `POST /suggestions/{id}/decide`, `POST /merges`, and
MCP `confirm_transfer`, `decide_suggestion`, `merge_split_entries`) take
`create_rule`, and `link_earlier` with `confirm_links` = N. Their answer names
the rule (`rule_id`) or, when none was made and the pattern repeats,
`repeats: true` with the drafted rule as a sentence, so an agent can ask you.

Unlinking a pair undoes that link and nothing else: a rule exists only when
you asked for one, and an unlinked pair is never linked again on its own.
A split loan payment offers no rule: its unequal sides could never link on
their own. Under the household's matching option **Recommend**, a rule's pairs
are offered as cards rather than linked on their own; the links you confirm a
count for are made either way.

## Declared pairs and their window

When two of your accounts transfer to each other regularly but the bank text
carries no signal, declare the pair with a `transfer_link`
[rule](../../how-to/rules/#declaring-a-transfer-pair) — or tick **Link these
automatically from now on** as you link one. For that pair the name signal is no longer needed, and the rule can
also set the pair's own date window with `window_days` (0 to 14 days; the
household's transfer window when unset). A card autopay whose
two sides post 9 days apart links once its pair rule has `window_days` of 9 or
more, while every pair you have not declared keeps the household's window.

A wider window never takes a row from a closer pair already in your ledger:
each pass links everything within the household's window first, exactly as it would without
the rule, and pairs the declared accounts farther apart only among the rows
left without a partner. Activating the rule, or a change to it, asks you to
confirm how many pairs it will link now, counted with its window, and links
them at once.

## Confirm a split loan payment

A loan payment rarely shows the same amount on both sides. Checking reports the
whole payment leaving; the loan account reports only the principal it was paid
down by; the difference is interest or fees. Those two rows never auto-link
(every automatic path needs exactly opposite amounts), so confirm them yourself
and name the category the difference belongs to:

```bash
curl -sX POST https://purser.example.com/matching/confirm-transfer \
  -H "Authorization: Bearer $PURSER_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"outgoing_id": "CHECKING_ROW_ID", "incoming_id": "LOAN_ROW_ID",
       "remainder_category": "expenses.fees.interest"}'
```

Over MCP, call `confirm_transfer` with the same three arguments. With checking
at `-612.40` and the loan at `+540.15`, Purser records **one** transaction:

| Posting | Amount |
| --- | --- |
| `assets.checking` (the bank's cash leg, unchanged) | `-612.40` |
| `liabilities.carloan` (the loan's principal leg, unchanged) | `540.15` |
| `expenses.fees.interest` (the remainder) | `72.25` |

It sums to zero by construction, and it never invents a full-payment `612.40`
posting on the loan — each bank leg stays exactly what its bank reported. The
response, the audit row and the `transfer.confirmed` event carry the
`remainder` and its `remainder_category`.

The rules:

- The incoming (principal) amount must be positive and **smaller** than the
  outgoing (cash) amount. Equal legs are an ordinary transfer — confirm them
  without `remainder_category`. A principal larger than the cash, a zero, or a
  negative leg is refused with a 422 that names the problem.
- `remainder_category` must be an expense category, and not
  `expenses.uncategorized`.
- It needs **write** scope, and nothing automatic ever does it — no
  auto-link, absorb or rule path produces a split.
- **Unlink** restores both bank transactions exactly as they were, and the interest
  posting goes with the split. To change the category, unlink and confirm
  again.

In the register the row shows the other account as its `[account]` value, with
a **split** line under it giving the remainder amount and category. Over the
API the row carries `is_transfer: true`, `transfer_account_path`,
`category_path` (the remainder category) and `remainder_amount`; MCP
`search_transactions` rows carry `counterparty`, `category` and `remainder`.
Only the shapes Purser writes count as transfers: a row that touches two real
accounts and several categories is shown as what it is, not as a transfer.

## Convert a row into a transfer

In the flat view a transfer's "category" is the other account in Quicken-style
brackets, and the same sugar works for writes. Set a row's category to
`[assets.savings]` (via `update_transaction` or a PATCH) to convert it into a
transfer to that account. Depending on what already exists on the other side,
the conversion **absorbs** into a matching transfer, **links** with a live
one-sided counterpart (including one already matched to an expected transfer
between the same two accounts — the match moves onto the transfer), or converts
in place. One conversion is refused: an `expected` row that no schedule made
(a [manual transaction](../../explanation/matching/#manual-transactions)
that waits for the bank, say) cannot become a transfer when only one of the
two accounts has a bank feed, because the other account would never get its
side. Record the transfer as **pending** instead (the register's form does
this for you): it counts on both accounts at once, and the bank's transaction on the
account with the feed joins it when it arrives, on its own when it is the
only one of that amount inside the one-off entry window. Competing rows appear as a card
under **Possible transfers**. Set a plain category back to undo
it, naming in `account` the side that keeps the row. A conversion must be the
**only** change in the call, and a transfer carrying linked bank transactions must be
unlinked first.

## Change a transfer's amount

An expected or pending transfer takes a new amount in place: send `amount`
with `account` naming the side it is read from, and both legs move (a schedule
instance defaults to its schedule's account). The direction never changes — an
amount whose sign would reverse the transfer is refused. A transfer carrying
linked bank transactions and a split loan payment are not edited
this way: unlink them so their bank transactions come back as separate transactions.

## Edit a transfer you entered yourself

A transfer you or an agent typed, with no bank transaction behind either side, can be
edited from either account's register: its amount, date and payee. Both sides change together, so the two registers never disagree.
In the register, choose **More actions → Edit transaction…** on the row. While
the transfer is expected or pending a small form changes it in place (the
amount is this account's side, negative for money out); once it is posted the
same action opens the reviewed edit, whose preview shows the change to both
accounts' balances before you save.
A read tells you which transfers these are: `transfer_editable` is `true` on
the row (`GET /transactions`, `GET /transactions/{id}`).

- **Expected or pending**: `PATCH /transactions/{id}`, with `account` naming
  the side an `amount` is for. The row changes in place. The MCP tool
  `update_transaction` does the same for the amount and payee.
- **Posted**: a posted row is never changed in place, so the edit is a
  reviewed correction. Send the change to
  `POST /transactions/{id}/edit-preview`, again with `account` naming the side
  an `amount` is for. The preview lists the transfer and the change to each of
  the two accounts. Send the same body to
  `POST /transactions/{id}/edit-apply` with the preview's `preview_token` and
  a fresh UUID `retry_key`. Purser writes a reversal of the transfer and a
  replacement between the same two accounts; the answer names the replacement
  and an `edit_id`, and `POST /transactions/edits/{edit_id}/undo` takes the
  edit back. A changed payee alone needs no preview: `PATCH` takes it.

For example, a 100.00 transfer from checking to savings that should have been
125.00, corrected from the savings side:

```json
{ "account": "assets.savings", "amount": "125.00" }
```

The preview answers with a change of `-25.00` on `assets.checking` and
`25.00` on `assets.savings`. In the reviewed correction the sign of `amount`
is yours to choose: `-125.00` on the savings side would turn the transfer
around, and the preview's account changes show that before you apply it.

A transfer that carries bank transactions keeps its own rules: unlink it first, or
use the same preview, which names the link it would release and applies only
with `remove_matches: true`. A bank transaction you converted into a transfer is
converted back to a category to correct it.

## Absorb and unlink

**Absorb** handles the late-arriving side. A transfer can wait for its other
side when you convert or enter a transfer, or a rule creates one. When the card's own bank transaction arrives with **exactly**
the waiting side's amount, dated within the transfer window of the transfer,
it is voided into that transfer instead of duplicating it, whatever its text
says (a `transfer.absorbed` event whose `signal` is `rule:<rule id>`, `name`
or `amount`, the first that applies). It joins on its own only when it is the
only candidate of that side and that side is its only candidate (a bank transaction
of the opposite amount on another account counts as one too, unless the two are
both sides of this one transfer: then each joins its own side), and matching is
**Match on its own when certain**; otherwise, and for a row you or an agent
categorized by hand, it is a card (Link as transfer joins it), which says that
until you decide, the transfer's side and the bank transaction both count. A row
farther away, up to 7 days (or a `transfer_link` rule's own window), is only a
card, and only when nothing inside the window is a candidate for it. `confirm_transfer` with the transfer and the row joins them
whatever the dates. A side a bank transaction already
accounts for is never absorbed into: the side of a linked bank transaction, and the
own side of a bank transaction you converted to
`[account]` — so a second, real payment of the same amount from that
account stays a row of its own. Nor is a row a file import created ever
absorbed into a transfer the same import booked: the file counts both, so
the row is another register line, not the bank's copy of the transfer.
**Unlink** undoes a link —
the linked transfer splits back into its one-sided originals (with their
content hashes moved onto the resurrected rows) and a `transfer.unlinked`
event fires. If the transfer matched an expectation, such as a scheduled
transfer's instance, that match goes with it: the instance is due again
in its slot and the next matching run decides what matches it — it is never
brought back as a posted copy. A pair you explicitly unlinked is suppressed
from the **auto** paths only, and from the candidate list; an explicit confirm
or convert can always relink it. The resurrected rows are your bank transactions
again — even one the categorize pass had recategorized — so each can still
link with a different counterpart, and a transfer that survives the unlink
(one you made with `[account]`) has its side open again for the bank transaction
that does belong to it, never for the row you unlinked.

See
[Events and webhooks](../../reference/events-webhooks/) for the transfer events.
