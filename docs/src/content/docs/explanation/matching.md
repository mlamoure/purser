---
title: Matching
description: How expected payments are matched to bank transactions, with candidate scoring and recorded variances.
---

Purser matches expected payments to bank transactions. Expectations include
manual bills, [schedule](../../how-to/schedules-and-bills/) instances and
uncleared rows from a [file import](../../how-to/import-qif-csv/). Matching
retains the bank-reported amount and records differences from the estimate.

The scheduled matching job and `POST /matching/run` match bank transactions before
booking due occurrences. A proposed occurrence stays planned until the
proposal is decided. The proposal for a scheduled transfer follows the
bank transaction if a correction turns it into the matching transfer.

## Expected versus imported

An `expected` transaction is an estimate: the $60.00 gym charge you know is
coming. An imported `pending` or `posted` row is what the feed reported. The
matcher's job is to recognize that these two are the same event and collapse
them into one truthful row — without ever letting the estimate overwrite what
really happened.

### Manual transactions

**Add transaction** in an account's register enters a row you know about
before the bank does: a check you wrote, a card payment you just made. A
dated entry appears under **Upcoming** until its date. From that day it is
pending and counts in the balance. When the bank's transaction matches a flat
entry, the bank transaction takes its place. The payee is optional. While it waits for
the bank, the row's menu offers Edit, Mark paid (pick the bank transaction yourself),
Split and Delete. On an account with no bank feed it waits for no bank transaction, and
once its date has come the menu offers Edit, Post, Split and Void. On a loan or
property with a bank feed the menu offers Edit, Split, Void and Find payment,
and no Post: the transaction counts while it is pending, and stays pending so
that the lender's or bank's own transaction, if one comes, can match it. A manual transaction can split across
categories and accounts while it waits. When the bank transaction matches, it
takes those lines unless you or your agent already categorized or split
the bank transaction. A difference goes to the category line marked **Takes any
difference**, or the largest category line in the transaction's direction.
Account lines keep their amounts and clear with their own bank transactions in
either order; with no category line, a difference goes on one more line on
the uncategorized category and the row is flagged for review while **Flag
bank-sync transactions with no category for review** (**Settings ->
Categories**) is on. Undo reopens the manual transaction and restores the bank
transaction's earlier category and payee, except one you or your agent chose. `POST /transactions` saves an unposted
single-account entry as pending through the ledger day and expected if dated ahead. A manual import's uncleared rows remain expected and also
offer Mark paid and Delete. When you undo the match of an entry of yours, the
row that comes back is still yours, listed in **Not cleared** again.

### How a manual transaction finds its bank transaction

A manual transaction (and an uncleared row from a file import) is matched by one
rule: **the same amount, close in date**. A bank transaction fits when it is on the
same account, in the same currency, of exactly the entry's amount, and dated
within the **entry match window** of the entry's date, before or after: 5 days
unless you change it (Settings, General, Matching; `entry_match_days` in
[Configuration](../../reference/configuration/#runtime-editable), 0 to 14). The payee
plays no part, so "Corner Cafe" matches the bank's
"SQ *0042 PURCHASE", and an entry with no payee matches too.

- **The only fit both ways** is certain: one bank transaction fits the entry, and no
  other open expected transaction could claim it. It matches on its
  own, or waits for your approval when matching is set to Recommend.
- **Anything else that fits** is a review card and never matches on its own:
  two bank transactions of that amount inside the window, two entries of that amount
  for one bank transaction, or a scheduled bill that the same bank transaction could also pay. The
  card proposes the bank transaction nearest in date. Rejecting it is remembered, so the other
  one can then match. Two purchases of the same amount with two bank transactions
  are two cards, one per entry: you say which bank transaction is which purchase
  (each entry's category goes onto the one it matches), and once you
  accept one, the other matches by itself. A card you leave unanswered never
  makes Purser choose.
- **No fit**: nothing happens and there is no card. A bank transaction of a different
  amount is never proposed for a manual transaction, however alike the payee; use
  Mark paid to pair the two yourself, which records the difference.

The same amount every week, such as a class or an allowance, can ask more than
once. When several of these and their bank transactions arrive together, as in a
first sync or a file import, one week's manual transaction can also fit the bank
transaction of the week before, and each is a question. A smaller entry match
window asks less: choose fewer days than there are between one bank transaction
and the next week's manual transaction. Entered and synced week by week, they
match without asking.

When you change the amount or the date of a manual transaction, or the entry
match window, and the bank transaction on its card no longer fits, Purser takes
the suggestion back at the next matching pass. Another transaction can then match
that bank transaction. A suggestion you sent back to review stays until you
answer it.

A transfer between two of your accounts is never the bank transaction of a purchase:
a manual transaction with a category does not match a transfer of the same amount,
on its own or as a card. A manual transfer matches the transfer
between the same two accounts, or the bank's transaction on either side.

Scheduled bills are matched differently, by the criteria on their schedule: see
[How a scheduled transaction is matched](#how-a-scheduled-transaction-is-matched).

### Register views

An account's register has three views, as tabs above its rows. The view is
part of the page's address, so a view can be bookmarked or linked.

- **All activity** opens at **Today** in the default newest-first order. Recent activity is below
  the line. Plans and transactions recorded with a later date are above it.
  Scroll up for the rest of the forecast range. Sort oldest first to page
  through the history, then Today and the forecast in date order. The
  **All / Pending / Posted** filter narrows the view.
- **Not cleared** lists items through today whose side on this account is
  waiting for the bank. That includes manual transactions and amounts Purser already
  counts. A bank-pending row joins this view when the online balance excludes
  pending activity. The summary shows the count and total. Use the
  **All activity** tab to return to the full register. On a checking, savings,
  cash or credit-card account with no bank feed it lists every transaction you
  have not marked cleared, and the rows an imported file left uncleared
  ([Reconcile](../../how-to/reconcile-an-account/#an-account-with-no-bank-feed)).
  Older split entries with
  no counterpart remain under **Account reconciliation**
  ([Match an account line](../../how-to/split-transactions/#match-an-account-line)).
  A waiting line from a file-imported transaction you split appears on the
  destination account and contributes to that account's total. Its clearing
  mark still follows the bank evidence.
- **Upcoming** lists schedule occurrences, a file import's uncleared rows
  and transactions dated after today, at any forecast range.

Shaded rows are planned or waiting to clear. Hover over one to see its
status, which a screen reader also announces. A scheduled payment still expected after its due date
sits next to Today and shows **Late** beside its original date.
Recorded activity dated ahead stays in the list even with **Forecast** Off.
Transactions waiting to clear keep their place in history.
The Balance column shows a labelled projection for a row ahead when the
forecast covers that date. Any sort other than Date leaves out the Today line
and the Balance values.

The Purser UI shows a check for a transaction the bank posted, a half ring for one
pending at the bank, and an empty ring for one still waiting for its bank
transaction. Focus or hover over a mark for its date. Each account shows its own
side of a transfer. Historical balances, adjustments, voids and future rows
have a blank cell. A checking, savings, cash
or credit-card account with no bank feed has the column too: a ring until you
mark the row, and a blank cell for what a file imported as posted. Loans,
hand-valued assets and manual brokerage accounts have no column.

Sometimes the bank's balance has the money though no bank record stands behind
the row: a check you wrote down before the bank listed it, or a transaction
rebuilt from a statement after a gap in the feed. You can mark such a row
cleared, as in Quicken: any row **Not cleared** lists, a manual transaction, one
side of a transfer or a split's account line included, except one the bank lists
as pending. The Purser UI does it with a click on the empty ring. The row shows a
check dated the day you marked it, leaves **Not cleared**, and the balance
summary counts it as part of the bank's balance. Click the check again to take
the mark away. The bank's own check and the half ring are not buttons.

The mark changes what is cleared and nothing else. The row still waits for its
bank transaction, and **Needs attention** still lists it when none comes. When it
arrives, Purser matches the two as it would have without the mark, the bank's
check takes the mark's place, and the money counts once. If the bank posts
another amount, match the two yourself: until then both count. On an account
with no bank feed there is no bank transaction to wait for: your mark is the only
evidence. Reconciling an account marks the transactions you say the statement
includes
([Reconcile an account](../../how-to/reconcile-an-account/#what-purser-records)).
Over the API it is `PUT /transactions/{tx_id}/cleared` with `cleared` and an
optional `account` (the side of a transfer), and the agent tool `mark_cleared`;
`clearing_marked` says the check is a person's or an agent's mark.

**Mark paid** asks which bank transaction paid the expected transaction. On an account
with no bank feed (cash, say) there is no bank transaction to pick, so it asks you to
confirm the actual amount and date. **Paid** posts the confirmed transaction.
On a loan or property with a bank feed, a bank transaction need not come. There **Paid**
enters a planned bill as pending: it counts in the balance, and a transaction the lender
sends later can still match it. If it is already there, pick it with
**Find payment**.

The register's header says where the account's transactions come from in two
fields, **Synced through** (the provider that fills it, SimpleFIN say) and
**Last synced** (when, and how long ago), or one field, Entered by hand,
when no feed does. A brokerage account names its holdings separately:
**Holdings from** SimpleFIN, or entered in Purser. The Accounts list and
Settings -> Connections use the same two fields.

A transfer to an account with no bank feed (cash you withdrew, say) waits for
the bank only in the register of the account with the feed, because no bank
transaction will ever arrive for the other side. A transfer between two accounts you
keep by hand waits for none. In the register of an account you keep by hand such
a transfer is under **Not cleared** until you mark it. On a loan, or an asset
whose feed reports its value, nothing waits for a bank transaction either, so a
transaction you enter there is never **Not cleared** or late.

Over REST, ask for All activity with `GET /transactions?account={id}&register_view=activity&forecast_days=30`.
For newest first, use `register_section=history` to page through history and `register_section=ahead`
for the rows above Today. The ahead response supplies the Today-line balance,
projected balances and a count of additional scheduled transactions without
rows. For oldest first, use `sort=date&direction=asc` and omit the section.
`register.today_index` gives the Today line's position on an unsectioned date
page when the line falls on that page. The `search_transactions` tool accepts these filters and pages either
section. For Not cleared use `status=unmatched`, and for Upcoming use
`status=upcoming`. Add `register_view=annotated` for the row classifications.
Each REST row of
the answer carries `unmatched`, which says why it is waiting: `hand_entry`,
`transfer_side` or `split_entry` (null on every other row, and on every pending or posted row of
an account with no bank feed or of a loan or property, where nothing waits for a bank). With `account`
naming an account the waiting side is on that account; without it you get
every account's. `status=hand_entered` still lists every manual transaction that has
not matched, whatever its date, and `status=expected` every expected row. The clearing fields give the mark and its date. The
MCP tool `search_transactions` takes the same values in `status`. These are
filter values, not statuses a row can have, so the search syntax's `status:`
does not take them.

When your entry is matched, the bank's transaction takes the entry's category, so a
"Utilities, -42.00" you entered does not come back as an uncategorized bank
transaction to review. This happens however it is matched: on its own, when you accept
the matcher's proposal, or when you Mark paid. The bank's transaction keeps its own
amount, date and description, since the bank is the record of what
happened. It takes your entry's payee, unless you or an agent already chose
the payee on the bank's transaction. An entry you split gives the bank's transaction its
lines. A category that a
rule, the payee's history or the AI model gave the bank's transaction is replaced,
because you named the category of this very transaction. A category you or an
agent already chose on the bank's transaction stays. When the bank's transaction was still pending and you (or
an agent) changed its category before it posted, the posted row takes that
choice instead. Either way the row's history says who chose it and when. A posted bank transaction is never edited: the
change is a correction (a reversal and a replacement), exactly as when you
recategorize it yourself. A transfer or a split's account line is matched without
moving any category.

A [schedule](../../how-to/schedules-and-bills/)'s occurrence works the same
way: when it is matched, the bank's transaction takes the occurrence's category (the one
you edited on that occurrence, if you did), tagged **schedule**, and the
row's history says "Category from its schedule". From then on rules, the
payee's history and the AI model leave it alone, as they leave a category you
chose. An occurrence with no category and a transfer schedule move no
category.

**Undoing the match** restores the bank transaction's earlier payee and category, each on
its own. A category or a payee you or your agent chose stays, before the match or
after it: change only the payee after a match, and undoing it keeps your payee
and restores the earlier category. Undo reopens the matching transaction at its original amount with
its original category or split lines. A due manual transaction or an entered
bill or paycheck returns as pending.

A manual transfer with a feed on only one side counts on both accounts
when saved as pending. The fed account's bank transaction joins it when it arrives.
A bank transaction joins a manual transfer on its own when it has exactly the transfer's amount, is
dated inside the one-off entry match window in Settings and is the only
one that fits; otherwise (two that fit, or matching set to Recommend) it
waits as a card under **Possible transfers** in Needs attention, and the
register offers the same link. Accepting it joins the bank transaction and posts the
transfer; **Not a transfer** is remembered.
Over the API, `"status": "expected"` is refused for this shape with a message
that says to record it pending. With no feed on either side the
transfer is saved `posted`. A waiting transfer
that ends up with a feed on one side only (you connected a bank to one of its
accounts later, or it came from a file import) does not match that
bank's transaction either: it stays due, and you delete it and give the bank's transaction
the **Transfer to** (or **Transfer from**) category, or match the two with
Mark paid. A schedule's transfers are not affected.

A purchase you enter after the fact (dated on or before the day you enter it)
is not late as soon as its date passes: a bank usually posts a
purchase a day or more after it was made. The entry waits the entry match
window (5 days) plus 2 more days before it counts as late, and then it is
listed under **Unmatched entries**, not Late bills: nothing is owed, the
bank's transaction is what is missing (so a window you
change moves the wait with it), because a bank transaction
dated at the window's edge can still match it but reaches the feed after its
own date, and matching runs only after each sync (scheduled or Sync now) and once a day. An entry dated after the day you
enter it, such as a bill you record ahead, is late from the day after its
date, like a schedule's instance. On an account with no bank feed neither is
ever late: no bank transaction can come, and your entry is the record. A transfer you
recorded as pending is late from then too, when one of its accounts has a feed
that no bank transaction has joined or matched; it is listed under **Unmatched
entries**, because it already counts on both accounts.

## How a scheduled transaction is matched

This is how a **scheduled** bill, income or transfer is matched (a manual
transaction is matched by [exact amount](#how-a-manual-transaction-finds-its-bank-transaction)
instead). A schedule has three matching criteria, which you set and can see on
its form:

1. the **bank's text**: by default the words of the schedule's payee, or the
   texts you list ([Name the bank's text](../../how-to/schedules-and-bills/#name-the-banks-text));
2. the **amount**: exactly the scheduled one, within a limit, or any
   ([How much the amount may differ](../../how-to/schedules-and-bills/#how-much-the-amount-may-differ));
3. the **date**: how many days it may be from the due date (3 unless you
   changed it).

For each scheduled transaction the matcher looks at the bank transactions in the
**same account** at most 5 days from the due date:

- **All three agree and nothing competes:** it is matched on its own.
- **The bank's text agrees, but the amount or the date does not:** it is
  suggested, for you to confirm or reject.
- **The amount and the date agree, but the text does not:** it is suggested,
  and the card says "The bank's text doesn't name it the same way." When the schedule takes any amount, only a
  bank transaction of exactly the scheduled amount is suggested this way.
- **Anything else** is left alone. You can still pick it with **Find payment**.

Nothing hidden decides. A bank transaction that looks a lot like the payee but
does not have its words is suggested, never matched; confirming it offers to add
the bank's text to the schedule, so the next one matches on its own. A price
rise from "-9.99" to "-11.99" on a fixed subscription is suggested, and the
price change is *recorded*, not hidden by a failure to match.

A short text can accept more than one payment. A bill with the payee "Example
Bank" and any amount matches the bank's mortgage payment too, if that arrives
near the due date. Give such a schedule a longer text, or a limit on the amount.

A transfer between two of your accounts is matched only to a scheduled transfer
between the same two accounts. Its scheduled side can be found from either
account, so a card payment is found whichever bank sends its side first.

### When something competes

Two bank transactions that both meet the criteria, or one that meets two
schedules, are a question: Purser suggests one and says that another fits as
well. The question stays a question until you answer it. Leaving the card
unanswered never makes Purser choose, and rejecting one lets the other match.
The two sides of one transfer, a bank transaction on each account, do not
compete; two that fit on the same account do.

A schedule that repeats every few days often has several dates open at once. A
bank transaction that fits two of them is a question too, so such a schedule asks
more often; a smaller number of days makes it ask less.

Between two bills that want one bank transaction, the bill whose criteria it
meets has it. Of several scheduled dates of one schedule, the oldest open one
has it, since a payment pays the oldest due first. The other bill takes nothing
and stays due until its own payment arrives. Rarely, with three bills from one
payee, a payment stays unmatched until you mark the right bill paid with it.

### Suggestions you have not answered

A suggestion waits as a `match` card in the [suggestions
inbox](../../how-to/suggestions/), and in the account register. It does not hold
its bill against a clearly better bank transaction that arrives later: one that
meets all the criteria, or a suggestion that agrees clearly better, takes its
place. The old one is free again, and nothing is remembered against it. Nor does
it hold a bank transaction against another bill: if that bill's criteria are met
and this one's are not, the suggestion goes and the other bill matches the bank
transaction, or gets the suggestion when something else competes. When you
change the schedule's payee or its criteria, the waiting suggestions of its
planned occurrences are decided again at once; one already entered keeps the
criteria it was entered with. A suggestion you sent back to review, or put back by undoing a
rejection, is yours and is never replaced; a snooze is not a decision.

### Rejecting and undoing

Rejecting a suggestion with **Not this one** is remembered: the matcher never
suggests that bank transaction for that bill or manual transaction again, or
matches it on its own, nor the posted one that replaces it, nor the transfer it
becomes part of. Another bank transaction can still match. The answer holds when
another match is later undone, or falls away because the bank dropped a pending
transaction, and the manual transaction is waiting again.

When a scheduled transaction listed under **Confirmed automatically** in Needs
attention was matched to the wrong bank transaction, choose **Send to review**,
which opens the question again, and then **Not this one**. Any other match Purser
made on its own is undone through the API (`POST /matching/{id}/unmatch`), which
does both at once: the match is released and the pair is remembered as rejected.

Your latest decision counts. Matching the two by hand, undoing the rejection or
sending the match to review replaces an earlier rejection.

Whether a certain match is automatic is one household option for every
kind of match (the other side of a transfer, a scheduled bill, a manual transaction, a
split entry): **Match on its own when certain** (the default) or **Recommend
(needs approval)**, where every match waits for you, with the reason "A certain
match. Waiting for your approval because matching is set to Recommend." Every
match made on its own can be undone. See
[How much the amount may differ](../../how-to/schedules-and-bills/#how-much-the-amount-may-differ).

## Posted amount wins, and supersede

When a match is made, the expectation is **voided with a `superseded_by` link**
to the posted row, and the posted amount is truth. The flat view collapses the
pair to the single real transaction; the ledger keeps the forensic lineage. The
`matches` row records the score and the variance, and that variance is not
discarded — it sharpens future schedule estimates and, past a threshold, emits a
`variance.threshold` event.

A match can name a pending row, and pending rows are not final. When the feed
replaces a pending with its posted row, a confirmed match moves to the posted
row and a proposal is decided again, except one you sent back to review or put
back by undoing a rejection: that card moves to the posted row and stays yours
to decide, whatever amount posted. The same holds when the row is linked into a
transfer: your card moves to the transfer. If the posted row or the transfer
already has another match, nothing moves and the next pass decides the bill as
any other (if something else is changing that posted
row at that moment, the match is released and the next matching pass matches
the bill to the posted row, as you decided). When
the bank drops the pending, the match is released and the expectation comes
back, because a dropped charge paid nothing. Voiding a matched pending yourself
works the same way: the match is released (a proposal is withdrawn) and the
expectation is due again. Estimates read only posted rows,
and they read the current version of each: the posted successor of a pending,
the transfer a row was linked into, the replacement of a corrected row.

Two decisions about one match at the same moment (two people, a person and the
nightly job, a double-click) never both land: the second is refused with "it
was decided since" or "it was undone since" and changes nothing, so a confirmed
match is never turned into a rejection and an unmatch never opens the bill
twice. Rarely, two changes to the same transactions wait on each other; the
database then ends one of them, which answers `409` "try again" with nothing
saved, and repeating it works.

## Transfers whose sides post on different days

An entered scheduled transfer or pending manual transfer can match a bank
transfer Purser has already recorded between the same two accounts. The
bank transfer keeps its receipts and the matched entry stops counting.
Undo reopens the pending transaction at its original amount. A single bank
receipt can still clear its own side while the other side waits.

The two bank legs of a transfer rarely post together, and the nightly job
matches before it links transfers. When only the first leg has arrived, an
expected transfer can match it from its own account (proposed when only the
amount and date agree). That does not lock the leg away. A bank transaction matched to
an expected transfer stays available for pairing, but only with a row on the
transfer's other account, and when its counterpart arrives and the two link,
the match **follows the bank line** into the linked transfer: a confirmed
match simply moves, and a proposal is decided again against the transfer, which
agrees on accounts, amount and date. The expectation is matched exactly once,
to the transfer, and the linked transfer then matches nothing
else. A row matched to an ordinary bill never takes part. Unlinking the
transfer releases what it matched, so the expectation is due again rather
than matched to a row that no longer exists.

## Unmatched, both directions

The gaps are reported both ways, with aging: **expected-but-missing** rows are
late bills (or unmatched entries, for what is already recorded), and
**posted-but-unexpected** rows are new spending to triage. Each late row's
`attention` says which of the two lists it today, and
[Act on a late bill](../../how-to/schedules-and-bills/#act-on-a-late-bill)
is what you can do with one where it is listed. The
`list_unmatched` tool answers each direction, so an agent can ask "what bills
haven't shown up?" and "what did I spend that I didn't plan?" as one call each.

Transfer detection is a specialized branch of the same machinery — see
[Manage transfers](../../how-to/transfers/). A pair that looks like a transfer but
carries nothing to link it waits for you the way a proposed match does: as a
`transfer_pair` card in the inbox, and rejecting it is remembered by every
automatic path.

Correction history contributes only its current replacement. A reversal is an
accounting entry, not a bank payment, and cannot match an expected bill.


## Occurrence certainty and review

Whether a payment's amount or date is an estimate does not change how a
scheduled transaction is matched: an estimated amount
starts with an amount match of **any**, and the criteria decide from there.
Account, direction, currency and counterparty compatibility are checked even for
manual confirmation.

The original estimate and its provenance remain available beside the linked
actual and amount/timing variance. Unmatching keeps confirmation evidence on the
replacement occurrence; reset explicitly returns it to the rule. It never creates
another posted transaction. See [Known and estimated payments](../../how-to/schedules-and-bills/#known-and-estimated-payments).
