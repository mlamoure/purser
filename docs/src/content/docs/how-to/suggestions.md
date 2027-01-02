---
title: Suggestions inbox
description: Decide what Purser thinks you should do — detected recurring bills and transfers, agent-proposed schedules, bill matches the matcher proposes, bank transactions that look like one transfer, banks that flipped their sign — from the Needs attention page or the MCP tools.
---

A **suggestion** is something Purser thinks you should decide: a recurring
payee it found in your history, a schedule an agent proposed, a payment for a
card you just added, a bank transaction the matcher thinks paid one of your expected bills, two rows
that look like one transfer between your accounts, a new bank transaction to split
the way you split the payee's last one, a bank transaction that may be the other side
of a split's account line, or a rule to mark brokerage rows like
one you marked as a securities trade. Two kinds report something instead of
offering it: a fixed bill whose charges agree on a new price, and a bank that
re-sent transactions with the opposite sign.
It carries a typed **draft** of what it would create, the **evidence** behind
it, a **confidence** where Purser scored one, and it remembers what you
decided. The cards on the Needs attention page and the MCP tools are two
renderings of the same rows.

Every suggestion has a `kind`, and the kind decides what its draft is:

| Kind | Draft | Accepting it creates |
| --- | --- | --- |
| `schedule` | a schedule (name, account, rrule, amount, ...) | an **active** schedule, materialized immediately |
| `schedule_update` | current and proposed values on an existing schedule, with an optional note | applies the displayed changes to that schedule |
| `match` | an expected row and the bank transaction the matcher proposed for it, with both amounts and the variance | the confirmed **match**: the bill is paid by that row |
| `transfer_pair` | two rows of exactly opposite amounts on two of your accounts (bank transactions, or a row you entered by hand), close in date, that nothing links on its own | the **transfer**: one transaction in place of the two rows |
| `split` | a new bank transaction and the lines of the payee's split on that account closest to it in amount, with the amount difference on the largest category line | the **split**: the row split into those lines |
| `split_backing` | a split entry (a split's account line that no bank transaction matches yet), and the bank transaction (or one day's bank transactions from one sync) on that account that may match it | the **match**: the bank transactions become the record on that account, on the bank's dates |
| `trade_rule` | a securities-trade [rule](../../how-to/brokerage-trades/) for one brokerage account, matching rows like the one you marked (their text and direction) | the rule as a **draft**, which marks nothing until you activate it |
| `sign_change` | the transactions a bank re-sent with the opposite sign, for one account | nothing: accepting **acknowledges** the report |

## Where suggestions come from

- **Detection.** The nightly detector (07:05 UTC), `POST /schedules/detect`
  or MCP `detect_schedules` scans your history per account and counterparty —
  payees for ordinary bills, the other account for transfers — for recurring
  cadences (weekly to yearly, including semi-monthly paydays). Each pattern
  becomes one suggestion — never a schedule — with a confidence that reflects
  how much evidence there is, how regular the gaps are and how steady the
  amount is. Running detection again refreshes the open row (its `seen_count`
  climbs) instead of creating a duplicate. A pattern a schedule already
  covers is skipped: one with a schedule for its payee or counterparty, and
  one whose bank transactions a schedule's occurrences matched, such as a loan
  payment written as split lines with a `[Loan]` line.
- **Agents.** A `create_schedule` call with `propose=true` lands here with the draft
  the agent asked for, `source = agent`. It has no confidence, because
  nothing scored it, so it lists after the scored suggestions. The agent can
  attach a `note` of up to 200 characters, such as the statement line it read,
  and the card shows it. If the account already has a schedule for that payee
  or counterparty (active, paused or ended), the proposal is refused with a
  `422` that names the schedule, so the inbox never holds a duplicate of it.
- **A new liability account** (card, loan) triggers a scan for payments to it
  — linked transfers to the account and one-sided outflows whose payee names
  it — and lands them as `source = account_added`.
- **Not a link you make.** Linking two rows by hand files no card: the link
  itself offers the rule that would link their like from now on (see
  [Link these automatically from now on](../../how-to/transfers/#link-these-automatically-from-now-on)).
  The cards an earlier release filed for such a rule stay in the history:
  `?status=all` without a `kind` lists them among the others.
- **A securities-trade mark.** When you mark a brokerage row as a securities
  trade (the register's picker, `PATCH /transactions/{id}` with
  `securities_trade: true`, or MCP `update_transaction`), Purser drafts a
  rule that marks rows like it on that account the same way and files it as
  a `trade_rule` card (`source = mark`) on the same terms: the rule would
  mark at least one other row now, or it matches another row you marked
  within the last 400 days. Marking more rows like it refreshes the same
  card. See
  [Mark brokerage buys and sells](../../how-to/brokerage-trades/#let-a-rule-mark-the-next-ones).
- **The matcher.** When the nightly matching pass (or `POST /matching/run`)
  finds a bank transaction that meets some of a scheduled bill's matching criteria, or
  all of them while something else fits too, it proposes the match and the proposal
  appears here as a `match` card (`source = detected`, the match score as
  its confidence). The card only mirrors the proposal: confirming or
  rejecting it in an account register, or marking the bill paid with that
  transaction, decides the card too, and when the proposal goes away on its own —
  the bank drops the pending transaction, it is linked into a transfer, a clearly
  better one arrives and is proposed or matches the bill, you pause or end the
  schedule or move its dates, or you change a manual transaction so that the
  bank transaction no longer fits it — the card is
  **withdrawn** (a withdrawn card is no rejection: its bank transaction can be proposed
  again). A suggestion can go from one bill when the payment meets another
  bill's criteria. A bank transaction matched to an
  expected transfer waits a few days for its other leg before it gets a card,
  because the transfer usually matches it by itself. See
  [How matching works](../../explanation/matching/).
- **Transfer candidates.** After each import and the nightly matching job,
  two bank transactions that leave one account and arrive in another with exactly
  the same amount, inside the household's transfer window (5 days unless
  changed) but with no keyword, rule or schedule that links them, or farther
  apart but at most 7 days apart (or within a `transfer_link` rule's own
  wider window, when nothing links them), or two rows that could both be one
  row's partner (each pair offered, nearest date first), become a
  `transfer_pair` card (`source =
  detected`, no confidence: amount and date are all there is to go on).
  Only pairs whose two sides have both posted, the newer in the last 60
  days, get a card, so importing years of history does not flood the inbox;
  older pairs stay flagged in the account register, and a pair with a side
  still pending waits until both post. Linking the pair with the register's
  Link transfer (or `confirm_transfer`) accepts its card, and its Not a
  transfer rejects it;
  when the pair stops being a candidate any other way — a rule or keyword
  links it, an `[account]` edit or the categorize pass pairs a row
  elsewhere, a side is voided or matched to a bill — the card is
  **withdrawn** (a conversion's withdrawal is audited with the reason
  `transfer.convert`). When the categorize pass corrects one of the rows (a
  posted row gets a reversal and a replacement), the card stays the same
  card, snooze included, and names the replacement. See
  [Manage transfers](../../how-to/transfers/#confirm-first-candidates).
- **Recommended split.** After each import and the nightly matching job,
  a new posted bank transaction from a payee you or an agent split on that account
  in the last 120 days — not a split a QIF file brought in — gets a `split`
  card (`source = detected`, no confidence). It copies the split whose amount
  is closest to the row's (the newest on a tie), and only when the two
  amounts have the same sign and are within 25% of the larger; otherwise no
  card. The payee is matched with every name a rename rule merged into it,
  and so is a rejection "for the payee on that account". Its
  draft copies that split's lines; the amount difference goes to the
  largest category line, and an `[account]` line names the one bank transaction on
  that account that exactly matches it, when there is exactly one. Only rows
  from the last 30 days get a card. Splitting the row by hand withdraws it,
  and so does confirming a match for it; while a match is proposed for the
  row the card is not listed (rejecting the match lists it again).
  See [Split a transaction](../../how-to/split-transactions/#recommended-split).
- **A split entry's bank transaction.** After each import and the nightly matching job, a
  bank transaction that may match a split's waiting account line gets a
  `split_backing` card (`source = detected`, no confidence) when Purser is
  not certain: two that fit, a pending one, one another payer's line could
  take, one that could also be one side of a transfer, or a day's bank transactions
  from one sync that add up to the line together. A certain one is
  matched during the sync instead; its card is written already accepted
  (`source = automatic`), so it is listed under Done for you and an undo is
  remembered. One bank transaction for several lines is never a card: Needs attention's
  **Split entries to match** lists the bank transaction with the lines that add up to it,
  for you to review and match. A card whose line or bank transactions
  stop fitting is withdrawn. See
  [Split a transaction](../../how-to/split-transactions/#match-an-account-line).

## What needs your attention

**Needs attention**, next to **Overview** in the sidebar, is the
page that lists everything Purser asks you to look at: the suggestions above,
and also late bills, entries the bank never matched, bank transactions with no category, reconciliation
adjustments, split entries a bank transaction could match together and what was
confirmed automatically. The **Needs attention** card on the Overview is a preview of
it, one type at a time. Its header shows what counts, such as "2 problems"
and "5 to decide". Each problem and decision type with something in it has
a tab, the most urgent first, showing the number it adds to that count, and
one **Recommendations** tab gathers the recommendations; with only one, there
are no tabs. The first tab is selected when the Overview opens, and a tab
stays selected until you pick another, even after you have dealt with
everything in it, so the **Undo** of a card you just decided stays in
reach. A tab shows the type's line of help and its first three items
as small cards, with the same buttons and links as the page: late bills with
their two actions and **More**, accounts with **Open in register**, and the cards of
Confirm matches and Possible transfers as they are; accounts come with
the most rows first. Uncategorized transactions also shows its two numbers. When a tab leaves items out, a link such as **See all 5 late
bills** or **See all 11 accounts** opens the page at that type’s heading. The
**Recommendations** tab shows one card per type, each with a **Review N**
button that opens its heading on the Recommendations tab. What was confirmed automatically
is one quiet line at the bottom, with **See them** (**See it** when there is
one). Your agent reads the same
list with the `needs_attention` tool (see [Decide from a chat](../../how-to/decide-from-a-chat/)).

The page opens on **Needs attention**, with **Recommendations** and
**Done for you** in their own tabs. Each type has a heading with its count,
a short phrase and a help button. Its level determines its tab and count:

- **Problems**: something may be wrong; left alone, a bill may stay unpaid or
  a balance may stay off.
- **To decide**: a question only you can answer; left alone, it waits, and
  what depends on it (a bill's amount, a transfer, a category in your
  spending) stays open.
- **Recommendations**: optional; left alone, nothing goes wrong, you just do
  without the shortcut.
- **Done for you**: what Purser already did on its own, listed so you can
  check it; there is nothing to decide.

| Type | Level | What is in it |
| --- | --- | --- |
| Late bills | Problems | Planned payments, deposits and transfers past their date with nothing recorded for them yet: a schedule's occurrence, a one-off you planned ahead on an account a bank feeds, a file import's uncleared row |
| Unmatched entries | Problems | Entries you recorded after the fact, and scheduled transactions entered on their due date, that no bank transaction has matched (one waits 7 days first, or the entry match window plus 2 days if you changed it). Only where a bank feed can send the transaction |
| Late transfers | Problems | Recorded transfers that haven't cleared by the account's reminder date |
| Reconciliation adjustments | Problems | Differences a reconcile posted that nobody has explained or accepted (see [Reconciliation adjustments](../../how-to/review-new-transactions/#reconciliation-adjustments)) |
| Bank sign changes | Problems | A bank re-sent transactions Purser already had with the opposite sign, so it may have changed how it signs amounts on that account (`sign_change` cards; see [When a bank changes its sign convention](../../how-to/simplefin/#when-a-bank-changes-its-sign-convention)). **Acknowledge** clears one; only a newly re-sent transaction brings it back |
| Bank connections | Problems | A bank login that needs you: for SimpleFIN, sign in again at SimpleFIN Bridge, or, when the Bridge refused Purser's own access (code `con.access`, no institution), renew that access there (see [Bank errors and connection status](../../how-to/simplefin/#bank-errors-and-connection-status)). It leaves the list at the first sync that no longer reports the login |
| Rules to closed accounts | Problems | An active rule sends rows to an account that is closed, so it files nothing: rows it matches stay as if no rule matched. Reopen the account or change or pause the rule, and the warning leaves the list |
| Confirm matches | To decide | Compare a bank transaction with a scheduled payment. A badge names what does not agree with the schedule: the amount ("Amount differs"), the date ("4 days early") or the bank text. A match can need approval even when every detail agrees. |
| Possible transfers | To decide | Two bank transactions that may be one movement between your accounts (`transfer_pair` cards), and a bank transaction that may match a split's account line (`split_backing` cards) |
| Split entries to match | To decide | Per account, a bank transaction that equals several split lines counted before it came: the bank transaction, the lines dated around it that add up to it exactly, and what agrees (their total, their payee). **Review** opens the match with those lines and that bank transaction ticked; Purser never matches them by itself. A line no bank transaction fits is not listed here: see [Match an account line](../../how-to/split-transactions/#match-an-account-line) |
| Uncategorized transactions | To decide | Bank transactions with no category (see [Rows with no category](../../how-to/review-new-transactions/#rows-with-no-category)) |
| Recommended scheduled transactions | Recommendations | Repeating payments Purser found, or an agent proposed, to add to your forecast (`schedule` cards) |
| Category rules | Recommendations | Ways to file incoming transactions like ones you filed before: recommended splits (`split`) and securities-trade rules (`trade_rule`) |
| Other uncategorized transactions | Recommendations | One recommendation while any transaction with no category needs no review, such as imported history: how many, their first and last dates, **Show them**, and **Snooze 30d** or **Don't show this again** (see [Imported rows with no category](../../how-to/review-new-transactions/#imported-rows-with-no-category)) |
| Stale prices | Recommendations | One item per brokerage account with holdings still valued at a price older than the staleness threshold (the `price_stale_days` setting, 7 days by default), such as a fund with no public ticker whose price you enter yourself: each such holding with its value and the price's date, **Record price** to enter a newer one, and **Open holdings**. A newer price, from you or the price provider, clears it |
| Confirmed automatically | Done for you | The scheduled transactions matched on their own at another amount than the scheduled one, and the bank transactions matched to their split line, in the last 7 days (**Send to review** or **Undo** on each) |

A suggestion of a kind this version of Purser has no heading for gets a type
of its own, under To decide, so it is counted and seen until it has one.

### What the number counts

The number beside **Needs attention** in the navigation counts what needs you:
every problem and every decision. With nothing to count, the link shows no
number. The Overview card's header shows the same total split in two, such
as "2 problems" and "5 to decide", and your agent's `needs_attention` reports it as
`total`. Recommendations and Done for you never add to it; each type still
shows its own count.

**Uncategorized transactions** count toward that number only when they are
recent: when their transaction date falls within the look-back window, which
is today and the 90 days before it, in the household time zone, unless you
change the number of days. The heading counts recent transactions, and a line
below them gives the older count and opens the corresponding Transactions search.
The window uses transaction dates so a first bank sync with months of history
does not swell the number.

### Change the look-back window

An admin sets the window under **Settings -> General**, on the **Needs
attention** card: **Count uncategorized transactions from the last** N
**days**, from 1 to 3650 (90 by default), then **Save**. A change takes
effect without a restart. Over REST it is `PUT /config` with
`{"attention_uncategorized_days": N}` (`DELETE
/config/attention_uncategorized_days` goes back to the default), and
`PURSER_ATTENTION_UNCATEGORIZED_DAYS` sets it at startup; see
[Configuration](../../reference/configuration/).

### Working through the page

Each row shows the payee, why it is here, the date, the amount and the
actions. Select a row with the pointer, Enter or Space to open its figures
below it. Selecting another row closes the first. You can decide from a
closed row. The result and any available **Undo** stay on the page during
your visit.

**Account** narrows the list to one account. For suggestions, **Suggestion
order** offers **Oldest first**, **Strongest first** and **Largest difference
first**. When nothing counts, the first tab says **Nothing needs your attention**
and provides a shortcut to each other tab that has items.

**Late bills** shows each one's account, amount and how late it is, with
**≈** when its amount is an estimate and a label when its
schedule is paused. Its name opens it in the register, and it carries its
actions: **Find payment** on an account with a bank feed or **Mark paid** on
one without, **Change expected date**, and under **More** skipping or
cancelling it, editing its schedule and **Remind me tomorrow** (see
[Act on a late bill](../../how-to/schedules-and-bills/#act-on-a-late-bill)).
A past date doesn't prove a missed payment: Find payment shows what the
account has. An entry dated ahead of the day it was made is a late bill from
the day after its date, like any other planned payment, unless its account has
no bank feed or is a loan or property: what you entered there is never late. A paused schedule
can keep an explicitly confirmed or pinned occurrence; inspect it before
deciding what to do. A late bill the matcher has proposed a bank transaction
for is not listed here: it waits as a card under Confirm matches.

**Unmatched entries** lists what you recorded after the fact (dated on or
before the day you entered it) once its date is more than 7 days back (the
entry match window, 5 days unless you changed it, plus 2 days for the bank's
transaction to arrive) and no bank transaction has matched it. Nothing is owed: the
entry is waiting for the bank's transaction. **Find transaction** lists that
account's unmatched bank transactions, as Find payment does, to link one
yourself (a tip or a typo makes the amounts differ, which keeps the two from
matching on their own); **Edit entry** opens the entry's form in the
register. What you entered on an account with no bank feed, or on a loan or
property, is never listed: no bank transaction has to come for it.
A scheduled transaction entered on its due date (automatic entry, the
default) is listed here the same way once it has waited as long with no
bank transaction to confirm it: the bill was not paid, was paid from
another account, or came in at an amount too different to match on its
own. One on an account no bank feeds, or on a loan or property, is never
listed: no bank transaction has to come for it.

**Late transfers** lists recorded transfers that haven't cleared by the
[reminder date](../../how-to/transfers/#choose-when-purser-reminds-you).
Purser uses the setting for the account still waiting for the transfer to
clear. You can set the wait to 3, 7, 14 or 30 days, or choose Never to turn
off reminders for that account.

### Confirm matches

Compare the scheduled payment with the bank transaction on each card.
Check the account, dates, descriptions and amounts. A warning tells you
what differs. If you chose to review every match, even a payment that
agrees with the schedule can appear here.

When two payments could fit the same two bank transactions, compare both
assignments together. Check the difference for each payment and use each
bank transaction once. Confirm both only when you recognize both payments.
If neither arrangement looks right, leave them for review.

When the bank words the payee its own way, the card says "The bank's text
doesn't name it the same way." Once you confirm it, **Also match this bank text next
time** adds that text to the schedule (see
[Name the bank's text](../../how-to/schedules-and-bills/#name-the-banks-text)).

- **Confirm match** matches the occurrence to that bank transaction. **Undo** puts the
  card back (`POST /suggestions/{id}/undo`).
- **Not this one** remembers that the row is not this bill's. **Undo** forgets
  that; **Pick the right one** lists the bank transactions within ten days to mark it
  paid with.
- **Confirm n with small differences** confirms, in one step, the shown cards
  that differ by less than a quarter of the amount and have no reason to look
  closer. A card where you chose another category is left for you to confirm.
- After at least two confirmed matches on an active schedule set to match the
  exact amount, Purser can suggest an amount tolerance based on the recent
  differences. This offer appears when the household uses **Match on its own
  when certain**. Matches made on their own at another amount
  than the scheduled one appear for seven days under **Confirmed
  automatically**, each with **Send to review**. See
  [How much the amount may differ](../../how-to/schedules-and-bills/#how-much-the-amount-may-differ).

A card with the badge **Price changed** is a fixed bill charged at another
amount than its schedule allows. Confirming it offers to make the new amount the
schedule's; see
[A fixed amount at a new price](../../how-to/schedules-and-bills/#a-fixed-amount-at-a-new-price).

### The other types

Other cards' actions say what they do: **Link as transfer...**, **Split like
this**, **Create scheduled transaction**, or **Create draft rule**. Inspect the
records before confirming. **Link as transfer...** and **Match to the split
entry...** open the link's options first: **Link these automatically from now
on** (see [Manage transfers](../../how-to/transfers/#link-these-automatically-from-now-on)).
A schedule editor offers monthly, weekly, two-week
and four-week choices and preserves custom recurrence rules. A created schedule
can be edited or paused on the **Bills & income** page, and a transfer can be
unlinked in the register. A securities-trade rule still requires its
separate activation.

**Recommended scheduled transactions** and **Category rules** each have
**Dismiss all** on their heading, for a batch you want none of (see
[Dismiss every card of a type](#dismiss-every-card-of-a-type)).

**Uncategorized transactions** and **Reconciliation adjustments** list each
account with transactions that
[need review](../../how-to/review-new-transactions/) for that reason, with
how many and a link to its register narrowed to the rows that need review
(for either reason); Uncategorized transactions also shows its two numbers,
such as "25 in the last 90 days · 371 in all". A row leaves the list when it is
categorized, or when an adjustment is recategorized, split or accepted.
Global counts count a transfer once; account counts include both sides.
A pending transaction an agent or an API client entered is no type here: it
is a pending row in its account's register like any other. Over REST,
`GET /attention/summary` (read scope, optionally `account`) returns every
type's count and what counts, and `GET /transactions/review-summary` the
transactions that need review by reason and account.

When a check fails, the page and the card say the results may be incomplete
and offer **Retry attention checks**. When nothing counts, the page says
"Nothing needs your attention" and links to Recommendations and Done for you
when they have items. If older uncategorized transactions remain, the page
shows their count and a link to Transactions beneath that message.

## Detection safeguards

Four-week patterns use a weekly recurrence with interval four when repeated
28-day gaps and calendar drift support it. Calendar-month patterns retain
monthly recurrence. Opposite-sign entries are not combined into one recurring
cash flow. When a previously stable series has a changed latest amount, the
proposal shows that latest amount and asks you to verify the possible price
change; it may instead be a one-time adjustment.

A proposed schedule is drafted at an amount and a day the bill actually had.
A steady (`fixed`) amount is the latest charge, and the card says when the
earlier ones differed: "Amount: -126.00, was -120.00" (the summary's
`earlier_amount_range`). A varying (`estimated`) amount on its default basis,
the average of the last three payments, is the average of the last three
occurrences: what the schedule forecasts on its first day. A payment sized
from a card's balance keeps the typical amount, since the balance sizes it.
A bill that lands on the last day of the month, or on its last weekday when
the month ends on a weekend, is proposed for the last day of every month
(`BYMONTHDAY=-1`, shown as "on the last day"), whatever the interval; another
day after the 28th is proposed on the 28th, so it exists in every month. A
yearly bill keeps its own day (29 February is proposed as the 28th).

Every figure on a schedule card (how many occurrences, the first and last,
the amount range, the typical and latest amount) comes from the same
occurrences: the rows of one day with one payee count as one occurrence, their
amounts summed, over the whole history the detector read. The evidence table
lists the latest 12 of them and says so when there are more.

On an investment (brokerage) account, money in that a securities trade on the
same account and day spends exactly, such as a reinvested dividend, is not an
occurrence: the pair leaves no cash, so a schedule for the income alone would
forecast money that never stays.

Detector-owned schedule cards are hidden when their evidence has lapsed. A
completed detection scan withdraws patterns no longer supported by current
history, with an audit entry. If the pattern returns, the same withdrawn card
can reopen; accepted and rejected decisions remain durable. Agent-authored
proposals are not expired by this detector. Stale automatic proposals must be
refreshed before acceptance. Match cards and their counts require a live
proposal and live transaction rows, and show variance from current signed
amounts.

Positive rows explicitly described as refunds, cash-back/reward credits,
dividends or earned-interest credits are excluded from amount-and-date-only
transfer candidates. You can still explicitly link a mislabeled bank transaction.
Loan and investment recurrence proposals require particular care: inspect
both accounts and the evidence to distinguish a cash movement from an internal
allocation. These safeguards use transaction evidence, not merchant-specific
or household-specific exceptions.

## Deciding

`POST /suggestions/{id}/decide` or MCP `decide_suggestion`, write scope:

| Decision | Effect |
| --- | --- |
| `accept` | Applies the draft exactly as shown. A `schedule` becomes an **active** schedule, materialized immediately; a `match` confirms the match; a `transfer_pair` links the two bank transactions as one transfer, exactly as confirming them in the register does — the response's `transfer` names the linked transfer and, with `create_rule`, the rule it made (`rule_id`), or says whether the pattern `repeats`; a `split` splits the row with the draft's lines (the response's `split_transaction_id`, MCP `split.transaction_id`, is the split row); a `trade_rule` becomes a **draft** securities-trade rule (below); a `sign_change` is acknowledged (nothing else changes); a `split_backing` matches the split entry to its bank transactions (the response's `split_backing` names the split and the bank transactions, and its rule the same way). Accepting a `transfer_pair` or `split_backing` card takes `create_rule`, and `link_earlier` with `confirm_links`, as the link calls do. |
| `edit_then_accept` | Same, after merging your `edits`. A schedule takes any draft field — `name`, `rrule`, `dtstart`, `amount`, `amount_from`, `estimate_from`, `estimate_count`, `payee`, `category`, `counterparty_account`, `amount_match` with `within_amount` or `within_percent` (unset: the amount kind's default when it is accepted), and `payee_match` (`equals` or `contains`) with `payee_match_texts` (unset: automatic). The draft's `autopost_policy` sets whether an occurrence enters the register on its due date (`auto_post`, the default) or waits for the bank (`wait_for_match`). A match has nothing to edit: to pay the bill with a different row, mark it paid with that row (`POST /matching/match`, MCP `match`). A transfer pair has nothing to edit either: to link other rows, confirm them (`POST /matching/confirm-transfer`, MCP `confirm_transfer`). A split takes `lines` (the draft's line shape: `target`, `amount`, `memo`, `backing_ids`) — the card's Edit opens the split editor prefilled and saves through the card. A trade rule takes `match_field`, `match_mode`, `match_text` and `direction` — its account is what it proposes. A split_backing card has nothing to edit: to match the line to other bank transactions, save the split with them in the line's `backing_ids` The edits are validated by the same schema before anything is created. |
| `reject` | Durable. `reject_scope = counterparty` means "never suggest this payee or counterparty on this account again"; `exact` (default) rejects just this pattern. A match is rejected exactly: the matcher never proposes that bank transaction for that bill again, nor the posted row that replaces it when it was pending. A transfer pair is rejected exactly too: "not a transfer" — nothing links those two rows automatically again, not even a rule you activate later. A split is rejected for that row (`exact`) or for the payee on that account (`counterparty`). A trade rule is rejected for that wording (`exact`) or for every trade rule on that account (`counterparty`). A split_backing card is rejected exactly: those bank transactions are never matched to that line, by a card or automatically. |
| `snooze` | Hides it until `snooze_until` (default 30 days). Nothing auto-accepts on expiry — it simply returns to the inbox. A snoozed match stays proposed: its bank transaction is still held, and the forecast still counts the bill as paid pending your confirmation, so the card has no snooze action. |

A match card's accept or reject can be taken back with
`POST /suggestions/{id}/undo` (write scope): an accepted card's match goes back
to review, a rejected card's pair is proposed again and the rejection
forgotten, and the open card comes back (422 once the rows moved on). A match
accept on a fixed schedule whose bank amount differs carries `price_change_offer`
(the schedule's amount and the bank's): `PATCH /schedules/{id}` with that
amount makes it the schedule's. A `split_backing` card's decision is taken back the same way:
an accepted card (yours, or one matched automatically) is undone exactly,
which Purser remembers (the card comes back rejected), and a
rejected card is opened again. A match accept's `match.bank_text` says whether the schedule recognized the bank's text and, when
not, the text to `offer` (see
[Add a text after a match](../../how-to/schedules-and-bills/#add-a-text-after-a-match)).
The response also carries `amount_match_offer` when the schedule could confirm
its occurrences on its own from now on (see
[How much the amount may differ](../../how-to/schedules-and-bills/#how-much-the-amount-may-differ)).

Deciding a match card whose proposal is already gone answers 422 and
withdraws the card, and so does deciding a transfer pair whose rows no longer
pair (one was linked elsewhere, voided or matched to a bill).

A trade-rule card says what its rule would do now: "Would mark 3 rows now"
on the card, and `evidence_summary.projected_matches` in the REST and MCP
rows. The count is taken when the card is filed or refreshed by a mark, so it
can be out of date by the time you read it; accepting answers with the
current one. A card whose evidence is all gone — every row it names no longer
marked a trade — is withdrawn by the nightly detection pass. Evidence that is
only old stays. A later mark that files the card again opens the same card.

On **Recommendations**, a suggested schedule's row shows how often it repeats,
the account, how many charges support it, the next date and the amount. Open
it to see the charges. **Create scheduled transaction** adds it to the forecast.
**Edit first…** opens the draft. **More** offers **Snooze 30d**, **Reject this one**
and **Never for this payee**. Creating a schedule sends no payment.
`GET /suggestions` lists the open inbox by confidence, a page at a time
(`limit`, at most 25, and `offset` for the next page) — `?kind=schedule`,
`?kind=match`, `?kind=transfer_pair`, `?kind=split`, `?kind=trade_rule`, `?kind=sign_change` or `?kind=split_backing` narrows it, and
`?status=withdrawn` shows the cards Purser closed on its own;
`GET /suggestions/counts` says how many of each kind are open (snoozed ones
left out), and `GET /suggestions/{id}` adds the full evidence. A match card is described
under [Confirm matches](#confirm-matches); its
draft adds the bank's description (`posted_description`), the bill's own
description when it says more than the payee (`note`), whether the scheduled
amount is an estimate (`amount_estimated`), its schedule and why Purser asked
(`reason`: `ambiguous` when something else fits too, `payee` when the bank's
text does not agree, `price_changed` when the amount falls outside the allowed
range, `difference` when only the date does, `recommend` when a certain match
needs your approval, or `returned` for a pair someone sent back; `estimate`
appears only on older cards). `failed` lists each of the schedule's criteria the
bank transaction does not meet (`bank_text`, `amount`, `date`), and
`price_changed` says that the amount failed on a fixed bill. A transfer pair
card shows where the money left and arrived, both dates and both bank texts,
with **Link as transfer**, **Snooze 30d** and **Reject** (then **Not a
transfer**).
Transfer pairs and agent proposals carry no confidence, so
they sort after everything Purser scored. The page therefore lists each
kind on its own, within its type, ten cards at a time with a button such as
**Show 10 more of 14** for the rest, so no kind is ever hidden behind
another. MCP `list_suggestions` (with an optional `kind`) returns the same
rows with a one-line `headline`, the draft, an evidence summary (count,
first/last, amount range, cadence, and an agent's `note`) and the confidence,
beside `open` (every open row) and `open_by_kind`; `whats_new` carries the
open count and the top few. A headline names accounts the same way, for
example `Card payment: monthly ≈ −500.00 on Checking with Example Card`, since
people read what an agent relays; the draft keeps the account paths
(`assets.checking`), which accepting applies and other calls take. `≈` marks
an estimated amount (the draft's `amount_type` is `estimated`), written with
a real minus sign; a fixed amount is a plain decimal string such as `-15.99`.
Withholding amounts removes the number either way (`≈ [withheld]`).


### Proposed schedule changes

An agent can send `propose=true` and an optional note when it calls
`update_schedule` or `PATCH /schedules/{schedule_id}`. This places one card
under **Proposed schedule changes** in Recommendations. The schedule changes
when you choose **Apply changes**. **Snooze 30d** puts the card aside, and
**Reject** remembers that exact change.

A newer proposal replaces the open card for the same schedule. Purser
withdraws a card if one of its proposed fields changes or the schedule ends.

### Accepting a securities-trade rule

A `trade_rule` card's accept (or Edit & accept, which changes the text, how it
matches and the direction) creates a categorize rule as a **draft** that marks
matching rows on the account as a securities trade, and returns
`projected_matches`: how many rows in your history it matches today. The card
then offers **Activate**, which needs no count to confirm (an active
categorize rule acts on new rows only); past rows are marked by applying the
rule to history over REST (`POST /rules/{id}/apply-history`, a dry run first;
see [Applying a rule to history](../../how-to/rules/#applying-a-rule-to-history)).
Reject this
one remembers the proposal; Never for this account stops trade-rule proposals
for the account.

### Dismiss every card of a type

After an import of years of history, or a session of tidying old transfers,
**Recommended scheduled transactions** or **Category rules** can hold dozens of
cards you do not want. **Dismiss all** on the type's heading rejects every open
card of the type at once, after one question that names the count, such as
"Dismiss all 18 recommended scheduled transactions? Purser won't suggest them
again; you can still add any of them yourself." With an account chosen it
dismisses only that account's cards. A snoozed card is left alone.

It is the same decision as **Reject this one** on each card: rejected exactly,
remembered, and written to the audit log one card at a time. Like a single
reject, it is for good and has no undo: Purser never suggests those patterns or
rules again, and if you change your mind you add the scheduled transaction or
create the rule yourself. Only these two types have it: problems and decisions
wait for an answer, and **Other uncategorized transactions** keeps its own
**Snooze 30d** and **Don't show this again**.

Over REST it is `POST /attention/dismiss` (write scope) with `kind`
`recommended_schedules` or `category_rules`, `decision` `reject`,
`confirm_count` (the type's count you read, from `GET /attention/summary`) and
optionally `account`; the answer is `{kind, dismissed}`. A count that differs
from the current one is refused with the current one, so a card filed since you
looked is never dismissed unseen. An agent uses `dismiss_recommendation` with
the same arguments.

## Why it remembers

Every suggestion has a stable **fingerprint** — the account it lives on plus
who it is with (a payee, or a counterparty account). One row per
fingerprint, ever: a pattern found tomorrow lands on the same row, a pattern
you rejected last week stays rejected, and a pattern already covered by one
of your schedules is never suggested at all. That is what keeps the inbox from becoming noise. A match's
fingerprint is the bill's schedule slot (or the expected row) plus the bank
transaction, so rejecting it holds even when the bill comes back as a fresh copy in
the same slot. A transfer pair's fingerprint is its two bank transactions, in either
order — as they were before any correction, so a correction of either row keeps
the same card and the same "not a transfer".

Schedules
themselves are covered in
[Scheduled transactions and recurring bills](../../how-to/schedules-and-bills/), rules in
[Write deterministic rules](../../how-to/rules/).
