---
title: Matching
description: How expected payments are matched to bank transactions, with candidate scoring and recorded variances.
---

Purser matches expected payments to bank transactions. Expectations include
manual bills, [schedule](../../how-to/schedules-and-bills/) instances and
uncleared rows from a [file import](../../how-to/import-qif-csv/). Matching
retains the bank-reported amount and records differences from the estimate.

## Expected versus imported

An `expected` transaction is an estimate: the $60.00 gym charge you know is
coming. An imported `pending` or `posted` row is what the feed reported. The
matcher's job is to recognize that these two are the same event and collapse
them into one truthful row — without ever letting the estimate overwrite what
really happened.

### Manual entry

**Add transaction** in an account's register enters a row you know about
before the bank does: a check you wrote, a card payment you just made. On an
account a bank feed fills it is saved as `expected`, tagged **Manual
entry**, and stays out of the balance until the matcher settles it against the
bank's row ([how](#how-a-manual-entry-finds-its-bank-row)). The payee is
optional. On
an account with no feed there is nothing to wait for, so it is saved as
`posted`. Until it matches, the row's menu offers Edit, Mark paid (pick the
bank row yourself) and Delete. `POST /transactions` and
`POST /transactions/transfer` both take `"status": "expected"` for an entry of
your own. Only rows a person or an agent entered count: a manual import's
uncleared rows are plain expected rows, which also
offer Mark paid and Delete. When you undo the match of an entry of yours, the
row that comes back is still yours, tagged **Manual entry** again.

### How a manual entry finds its bank row

A manual entry (and an uncleared row from a file import) is matched by one
rule: **the same amount, close in date**. A bank row fits when it is on the
same account, in the same currency, of exactly the entry's amount, and dated
within the **entry match window** of the entry's date, before or after: 5 days
unless you change it (Settings, General, Matching; `entry_match_days` in
[Configuration](../../reference/configuration/#runtime-editable), 0 to 14). The payee
plays no part, so "Corner Cafe" settles against the bank's
"SQ *0042 PURCHASE", and an entry with no payee settles too.

- **The only fit both ways** is certain: one bank row fits the entry, and no
  other open expected transaction could claim that row. It settles on its
  own, or waits for your approval when matching is set to Recommend.
- **Anything else that fits** is a review card and never settles on its own:
  two bank rows of that amount inside the window, two entries of that amount
  for one bank row, or a scheduled bill that could also be that row. The card
  proposes the row nearest in date. Rejecting it is remembered, so the other
  row can then settle. Two purchases of the same amount with two bank rows
  are two cards, one per entry: you say which row is which purchase (each
  entry's category goes onto the row it settles against), and once you
  accept one, the other settles by itself.
- **No fit**: nothing happens and there is no card. A bank row of a different
  amount is never proposed for a manual entry, however alike the payee; use
  Mark paid to pair the two yourself, which records the difference.

A transfer between two of your accounts is never the bank row of a purchase:
a manual entry with a category does not match a transfer of the same amount,
on its own or as a card. A transfer you entered by hand matches the transfer
between the same two accounts, or the bank's row on either side.

Scheduled bills are matched differently, by a score that tolerates a changed
amount: see [Candidate scoring](#candidate-scoring).

### Register views

An account's register has three views, as tabs above its rows. The view is
part of the page's address, so a view can be bookmarked or linked.

- **All activity** (the one a register opens on): the pending and posted
  rows, and your manual entries dated today or earlier. A second filter,
  **All / Pending / Posted**, narrows it to pending or posted rows.
- **Unmatched**: what you recorded that the bank has not shown yet. A manual
  entry dated today or earlier, tagged **Manual entry**, with Edit, Mark paid
  and Delete in its menu; a pending transfer you (or an agent) typed whose
  side on this account still waits for the bank's row, tagged **waiting for
  its bank row**; and a split's line into this account that waits for the
  account's own row, tagged the same. When nothing is waiting the view says
  so. Older split entries that no bank row fits are listed at the top under
  **Account reconciliation**
  ([Settle an account line](../../how-to/split-transactions/#settle-an-account-line)).
- **Upcoming**: plans. Schedule occurrences (Override, Mark paid, Skip), a
  file import's uncleared rows (Mark paid, Delete), and manual entries dated
  after today (Edit, Mark paid, Delete). A manual entry you date ahead moves
  to Unmatched on its date.

**Mark paid** asks which bank row paid the expected transaction. On an account
with no bank feed (cash, say) there is no bank row to pick, so it asks you to
confirm instead: **Paid** posts the row as entered, and it counts in the
balance from then on.

The register's header says where the account's transactions come from:
"Transactions: SimpleFIN" (the provider that fills it, with when it last
synced) or "Manual account" when no feed does. A brokerage account names its
holdings separately: "Holdings: SimpleFIN", or "Holdings: entered in Purser".

A transfer to an account with no bank feed (cash you withdrew, say) is
unmatched only in the register of the account with the feed, because no bank
row will ever arrive for the other side. A transfer between two accounts you
keep by hand is never unmatched.

Over REST the views are `status` values of `GET /transactions`:
`status=pending&status=posted&status=unmatched` is All activity,
`status=unmatched` is Unmatched and `status=upcoming` is Upcoming. Each row of
the answer carries `unmatched`, which says why it is waiting: `hand_entry`,
`transfer_side` or `split_entry` (null on every other row). With `account`
naming an account the waiting side is on that account; without it you get
every account's. `status=hand_entered` still lists every manual entry that has
not matched, whatever its date, and `status=expected` every expected row. The
MCP tool `search_transactions` takes the same values in `status`. These are
filter values, not statuses a row can have, so the search syntax's `status:`
does not take them.

When your entry settles, the bank's row takes the entry's category, so a
"Utilities, -42.00" you entered does not come back as an uncategorized bank
row to review. This happens however it settles: on its own, when you accept
the matcher's proposal, or when you Mark paid. The bank's row keeps its own
amount, date, payee and description, since the bank is the record of what
happened; only when it has no payee does it take yours. A category that a
rule, the payee's history or the AI model gave the bank's row is replaced,
because you named the category of this very transaction. A category you or an
agent already chose on the bank's row stays. The register shows the category
with a quiet **manual** tag. When the bank's row was still pending and you (or
an agent) changed its category before it posted, the posted row takes that
choice instead, tagged **manual** too: either way a person or an API token
chose it, and the row's history says who and when. A posted bank row is never edited: the
change is a correction (a reversal and a replacement), exactly as when you
recategorize it yourself. A split entry or a transfer entry settles without
moving any category.

A [schedule](../../how-to/schedules-and-bills/)'s occurrence works the same
way: when it settles, the bank's row takes the occurrence's category (the one
you edited on that occurrence, if you did), tagged **schedule**, and the
row's history says "Category from its schedule". From then on rules, the
payee's history and the AI model leave it alone, as they leave a category you
chose. An occurrence with no category and a transfer schedule move no
category.

**Undoing the match** puts the bank's row back as the bank sent it: it gets
the category it had before the match gave it one (a rule's, the AI model's, or
uncategorized again), and the expected row is open again. If you or an agent
changed the row's category after the match, that category stays. This holds
for your own entries and for a schedule's occurrences alike.

A transfer waits for the bank only when both accounts have a feed: each bank
reports its side, the two rows are linked into one transfer, and the matcher
settles your entry against it. With a feed on one side only Purser does not
save it as a waiting entry: neither the register's form, the category picker
on an entry ("Transfer to" an account), the REST API nor an agent. The
matcher would settle it against the one bank row there is, and the other
account would never get its side. Such a transfer (cash you withdrew, say) is
recorded **pending** instead, which the register's form does for you: it
counts on both accounts at once, and when the bank's row arrives on the
account with the feed it joins the transfer rather than counting a second
time. The row joins on its own when it has exactly the transfer's amount, is
dated inside the one-off entry match window in Settings and is the only
row that fits; otherwise (two rows that fit, or matching set to Recommend) it
waits as a card under **Possible transfers** in Needs attention, and the
register offers the same link. Accepting it joins the row and posts the
transfer; **Not a transfer** is remembered.
Over the API, `"status": "expected"` is refused for this shape with a message
that says to record it pending. With no feed on either side the
transfer is saved `posted`. A waiting transfer
that ends up with a feed on one side only (you connected a bank to one of its
accounts later, or it came from a file import) does not settle against that
bank's row either: it stays due, and you delete it and give the bank's row
the **Transfer to** (or **Transfer from**) category, or match the two with
Mark paid. A schedule's transfers are not affected.

A purchase you enter after the fact (dated on or before the day you enter it)
is not late as soon as its date passes: a bank usually posts a
purchase a day or more after it was made. The entry waits the entry match
window (5 days) plus 2 more days before it counts as late, and then it is
listed under **Unmatched entries**, not Late bills: nothing is owed, the
bank's row is what is missing (so a window you
change moves the wait with it), because a bank row
dated at the window's edge can still settle it but reaches the feed after its
own date, and matching runs only after each sync (scheduled or Sync now) and once a day. An entry dated after the day you
enter it, such as a bill you record ahead, is late from the day after its
date, like a schedule's instance.

## Candidate scoring

This is how a **scheduled** bill or income is matched (a manual entry is
matched by [exact amount](#how-a-manual-entry-finds-its-bank-row) instead).
For each occurrence the matcher looks at rows in the **same account** within a
date **window** (plus or minus 5 days), scoring normalized-payee
similarity and amount closeness. Crucially, **amount is weighted softly**: a row
whose payee and date agree but whose amount differs is still a confident match —
it just carries a **variance**. That is deliberate. A subscription that quietly
rose from "-9.99" to "-11.99" should still match its schedule, and the price
change should be *recorded*, not hidden by a failure to match.

Candidates are bank reality: imported rows, and any live **transfer** — the
two-leg row the auto-linker (or your confirm) builds when both sides of a card
payment arrive. Every row is scored **through the account being matched**: a
one-leg import and a two-leg transfer are both "-500.00 on checking" from
checking's point of view. An expected transfer (a schedule with a counterparty
account) is tried from each of its two accounts, and two rows that name the
same counterparty account count as agreeing on the payee — which is how the
expected card payment pairs with a merged transfer that carries no payee.

## Three tiers

The score sorts each expectation into one of three outcomes:

- **auto** — a high score matches automatically only when the occurrence is not estimated and the candidate is unambiguous.
- **proposed** — a middling score becomes a `proposed` match for you to confirm
  or reject. It waits as a `match` card in the
  [suggestions inbox](../../how-to/suggestions/), and in the account register.
  Rejecting it is remembered: the matcher never proposes — or matches on its
  own — that bank row for that bill again, nor the posted row that replaces
  it. You can still mark the bill paid with it by hand. A proposal does not
  hold its bill against a clearly better row that arrives later: when the
  pass's best row for the bill scores clearly higher than every other row
  (the proposal's included) and no other bill is as likely to own it, the
  matcher withdraws its proposal (the old row is free again, and nothing
  is remembered against it) and proposes the better row, or matches it on its
  own when it is certain. A row only slightly better, or contested, changes
  nothing. A proposal you sent back to review or put back by undoing a
  rejection is yours and is never replaced; a snooze is not a decision.
  Two bills can want the same bank row, say a gas bill and a streaming bill
  due the same day when only the streaming charge has posted. The row goes
  to the bill that matches it best (between occurrences of one schedule, to
  the earlier occurrence); the other bill takes nothing and stays due until
  its own row arrives. Rarely, with three bills from one payee, a payment
  stays unmatched until you mark the right bill paid with it, or until the
  other bill's own payment arrives and Purser offers it as a card.
- **unmatched** — a low score leaves both rows standing.

A schedule's **amount match** (`amount_match`) makes a proposal-tier pair
certain too, an estimated occurrence's included, when the amount differs by no
more than it allows (`exact`, the default; `within` an amount or a percent;
`any` amount) and the dates are within its days. It never makes a pair certain
when another candidate is as likely or when the payee doesn't agree.

Banks often word a charge in a way that looks nothing like the payee you gave
the schedule. A schedule can name the bank's text instead (under **Advanced**
in the schedule editor; `payee_match` and `payee_match_text`):
`equals` means the text is the bank row's payee or its description, `contains`
that it appears in either as whole words; case, accents and punctuation are
ignored. Once you set it, the rule is mandatory: a bank row that fails it is
never matched or proposed for that schedule, and a row that passes agrees on
who, so with the date and the amount it settles as a row with the schedule's
exact payee would. See
[Name the bank's text](../../how-to/schedules-and-bills/#name-the-banks-text).

Whether a certain match settles on its own is one household option for every
kind of match (the other side of a transfer, a scheduled bill, a hand entry, a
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
to decide, whatever amount posted. The same holds when the row is merged into a
transfer: your card moves to the transfer. If the posted row or the transfer
already has another match, nothing moves and the next pass decides the bill as
any other (if something else is changing that posted
row at that moment, the match is released and the next matching pass settles
the bill against the posted row, as you decided). When
the bank drops the pending, the match is released and the expectation comes
back, because a dropped charge paid nothing. Voiding a matched pending yourself
works the same way: the match is released (a proposal is withdrawn) and the
expectation is due again. Estimates read only posted rows,
and they read the current version of each: the posted successor of a pending,
the transfer a row was merged into, the replacement of a corrected row.

Two decisions about one match at the same moment (two people, a person and the
nightly job, a double-click) never both land: the second is refused with "it
was decided since" or "it was undone since" and changes nothing, so a confirmed
match is never turned into a rejection and an unmatch never opens the bill
twice. Rarely, two changes to the same transactions wait on each other; the
database then ends one of them, which answers `409` "try again" with nothing
saved, and repeating it works.

## Transfers whose sides post on different days

The two bank legs of a transfer rarely post together, and the nightly job
matches before it links transfers. When only the first leg has arrived, an
expected transfer can settle against it — the matcher sees that leg from the
account being matched, so it is a fair candidate (proposed when only the
amount and date agree). That does not lock the leg away. A bank row matched to
an expected transfer stays available for pairing, but only with a row on the
transfer's other account, and when its counterpart arrives and the two link,
the match **follows the bank line** into the merged transfer: a confirmed
match simply moves, and a proposal is decided again against the merge, which
agrees on accounts, amount and date. The expectation is settled exactly once,
by the transfer, and the merged transfer — now matched — settles nothing
else. A row matched to an ordinary bill never takes part. Unlinking the
transfer releases what it settled, so the expectation is due again rather
than settled by a row that no longer exists.

## Unmatched, both directions

The gaps are reported both ways, with aging: **expected-but-missing** rows are
late bills (or unmatched entries, for what you recorded after the fact), and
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
automatic path. The authoritative spec is
[`DESIGN.md`](https://github.com/mlamoure/purser/blob/main/DESIGN.md)
section 5, and the principle behind it is design principle 5.

Correction history contributes only its current replacement. A reversal is an
accounting entry, not a bank payment, and cannot settle an expected bill.


## Occurrence certainty and review

Amount and date estimates are tracked independently. An estimated dimension
cannot make a plausible candidate certain: estimated occurrences require review,
unless the schedule's amount match covers the difference.
Two candidates within 0.10 of the best score, or competing recurrence slots for
the same movement, also require review. Account, direction, currency and
counterparty compatibility are checked even for manual confirmation.

The original estimate and its provenance remain available beside the linked
actual and amount/timing variance. Unmatching keeps confirmation evidence on the
replacement occurrence; reset explicitly returns it to the rule. It never creates
another posted transaction. See [Occurrence estimates](../../how-to/schedules-and-bills/#estimate-certainty-on-one-occurrence).
