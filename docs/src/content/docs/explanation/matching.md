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
bank's row, exactly as it settles a schedule's instance. The matcher finds
that row mostly by its payee, so the payee is required for such an entry. On
an account with no feed there is nothing to wait for, so it is saved as
`posted`. Until it matches, the row's menu offers Edit, Mark paid (pick the
bank row yourself) and Delete. The register's status filter **Manual
entry, not matched yet** lists those rows alone; over REST it is
`GET /transactions?status=hand_entered`, and with `status=pending` and
`status=posted` it is the register with them. `POST /transactions` and
`POST /transactions/transfer` both take `"status": "expected"` for an entry of
your own. Only rows a person or an agent entered count: a manual import's
uncleared rows are plain expected rows (**Expected (upcoming)**), which also
offer Mark paid and Delete. When you undo the match of an entry of yours, the
row that comes back is still yours, tagged **Manual entry** again.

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
account would never get its side. Wait for the bank's row on the account with
the feed and choose **Transfer to** (or **Transfer from**) the other account
as its category, which makes it the transfer. With no feed on either side the
transfer is saved `posted`. A schedule's transfers are not affected.

A purchase you enter after the fact (dated on or before the day you enter it)
is not a late bill as soon as its date passes: a bank usually posts a
purchase a day or more after it was made. The entry waits the matcher's date
window (5 days) plus 2 more days before it counts as late, because a bank row
dated at the window's edge can still settle it but reaches the feed after its
own date, and matching runs only after each scheduled sync and once a day. An entry dated after the day you
enter it, such as a bill you record ahead, is late from the day after its
date, like a schedule's instance.

## Candidate scoring

For each expectation the matcher looks at rows in the **same account** within a
date **window** (default plus or minus 5 days), scoring normalized-payee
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
late bills, and **posted-but-unexpected** rows are new spending to triage. The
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
