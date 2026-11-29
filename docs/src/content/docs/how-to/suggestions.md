---
title: Suggestions inbox
description: Decide what Purser thinks you should do — detected recurring bills and transfers, agent-proposed schedules, transfer-link rules your confirms propose, bill matches the matcher proposes, bank rows that look like one transfer — from the Dashboard cards or the MCP tools.
---

A **suggestion** is something Purser thinks you should decide: a recurring
payee it found in your history, a schedule an agent proposed, a payment for a
card you just added, a rule to link a transfer you keep confirming by hand, a
bank row the matcher thinks paid one of your expected bills, two bank rows
that look like one transfer between your accounts, a new bank row to split
the way you split the payee's last one, or a rule to mark brokerage rows like
one you marked as a securities trade.
It carries a typed **draft** of what it would create, the **evidence** behind
it, a **confidence** where Purser scored one, and it remembers what you
decided. The Dashboard cards and the MCP tools are two renderings of the same
rows.

Every suggestion has a `kind`, and the kind decides what its draft is:

| Kind | Draft | Accepting it creates |
| --- | --- | --- |
| `schedule` | a schedule (name, account, rrule, amount, ...) | an **active** schedule, materialized immediately |
| `transfer_link` | a `transfer_link` [rule](../../how-to/rules/#a-pair-scoped-to-a-payee) for one account pair, scoped to a payee | the rule as a **draft**, which links nothing until you activate it |
| `match` | an expected row and the bank row the matcher proposed for it, with both amounts and the variance | the confirmed **match**: the bill is paid by that row |
| `transfer_pair` | two bank rows of exactly opposite amounts on two of your accounts, close in date, that nothing links on its own | the **transfer**: one transaction in place of the two rows |
| `split` | a new bank row and the lines of the payee's last split on that account, with the amount difference on the largest category line | the **split**: the row split into those lines |
| `trade_rule` | a securities-trade [rule](../../how-to/brokerage-trades/) for one brokerage account, matching rows like the one you marked (their text and direction) | the rule as a **draft**, which marks nothing until you activate it |

## Where suggestions come from

- **Detection.** The nightly detector (07:05 UTC), `POST /schedules/detect`
  or MCP `detect_schedules` scans your history per account and counterparty —
  payees for ordinary bills, the other account for transfers — for recurring
  cadences (weekly to yearly, including semi-monthly paydays). Each pattern
  becomes one suggestion — never a schedule — with a confidence that reflects
  how much evidence there is, how regular the gaps are and how steady the
  amount is. Running detection again refreshes the open row (its `seen_count`
  climbs) instead of creating a duplicate.
- **Agents.** A `create_schedule` call with `propose=true` lands here with the draft
  the agent asked for, `source = agent`. It has no confidence, because
  nothing scored it, so it lists after the scored suggestions. The agent can
  attach a `note` of up to 200 characters, such as the statement line it read,
  and the card shows it. If the account already has a schedule for that payee
  or counterparty (active, paused or ended), the proposal is refused with a
  `422` that names the schedule, so the inbox never holds a duplicate of it.
- **A new liability account** (card, loan) triggers a scan for payments to it
  — merged transfers to the account and one-sided outflows whose payee names
  it — and lands them as `source = account_added`.
- **A manual transfer confirm.** When you merge two bank rows with
  `confirm_transfer` (MCP) or `POST /matching/confirm-transfer`, Purser
  proposes a `transfer_link` rule for that account pair, scoped to the payee
  on the rows, as `source = confirm`. Confirming another pair of the same
  accounts and payee refreshes the same suggestion — its evidence is the
  pairs you confirmed — instead of adding one. A split loan payment proposes
  nothing, and neither does a pair whose rows carry no payee. See
  [Manage transfers](../../how-to/transfers/#from-a-confirm-to-a-rule).
- **A securities-trade mark.** When you mark a brokerage row as a securities
  trade (the register's picker, `PATCH /transactions/{id}` with
  `securities_trade: true`, or MCP `update_transaction`), Purser proposes a
  `trade_rule` card, `source = mark`: a draft rule that marks rows like it on
  that account the same way. Marking more rows like it refreshes the same
  card. See
  [Mark brokerage buys and sells](../../how-to/brokerage-trades/#let-a-rule-mark-the-next-ones).
- **The matcher.** When the nightly matching pass (or `POST /matching/run`)
  scores a bank row in the middle tier for an expected bill — close, but not
  sure enough to match on its own — it proposes the match and the proposal
  appears here as a `match` card (`source = detected`, the match score as
  its confidence). The card only mirrors the proposal: confirming or
  rejecting it in an account register, or marking the bill paid with that
  row, decides the card too, and when the proposal goes away on its own —
  the bank drops the pending row, the row merges into a transfer, a better
  row settles the bill — the card is **withdrawn**. A bank row matched to an
  expected transfer waits a few days for its other leg before it gets a card,
  because the transfer usually settles it by itself. See
  [How matching works](../../explanation/matching/).
- **Transfer candidates.** After each import and the nightly matching job,
  two bank rows that leave one account and arrive in another with exactly
  the same amount, at most 3 days apart, but carry no keyword, rule or
  schedule that links them, become a `transfer_pair` card (`source =
  detected`, no confidence: amount and date are all there is to go on).
  Only pairs whose two sides have both posted, the newer in the last 60
  days, get a card, so importing years of history does not flood the inbox;
  older pairs stay flagged in the account register, and a pair with a side
  still pending waits until both post. Linking the pair with the register's
  Link ⇄ (or `confirm_transfer`) accepts its card, and its ✗ rejects it;
  when the pair stops being a candidate any other way — a rule or keyword
  links it, an `[account]` edit or the categorize pass pairs a row
  elsewhere, a side is voided or matched to a bill — the card is
  **withdrawn** (a conversion's withdrawal is audited with the reason
  `transfer.convert`). When the categorize pass corrects one of the rows (a
  posted row gets a reversal and a replacement), the card stays the same
  card, snooze included, and names the replacement. See
  [Manage transfers](../../how-to/transfers/#confirm-first-candidates).
- **Split like last time.** After each import and the nightly matching job,
  a new posted bank row from a payee whose most recent split on that
  account (in the last 120 days) you or an agent made — not one a QIF file
  brought in — gets a `split` card (`source = detected`, no confidence). The
  payee is matched with every name a rename rule merged into it, and so is a
  rejection "for the payee on that account". Its
  draft copies that split's lines; the amount difference goes to the
  largest category line, and an `[account]` line names the one bank row on
  that account that exactly matches it, when there is exactly one. Only rows
  from the last 30 days get a card. Splitting the row by hand withdraws it.
  See [Split a transaction](../../how-to/split-transactions/#split-like-last-time).

## Reviewing Needs attention

The Dashboard lists **Scheduled transactions not seen** before suggestions:
each one's account, amount, how late it is, and an estimate or paused-schedule
label. A past date doesn't prove a missed payment; check the account first. A
paused schedule can keep an explicitly confirmed or pinned occurrence; inspect
it before deciding what to do.

Suggestions are collapsed into **Confirm scheduled transactions**, **Price
changes** (a fixed bill whose charges agree on a new amount: **Update the
schedule** or **Dismiss**, see
[A fixed amount at a new price](../../how-to/schedules-and-bills/#a-fixed-amount-at-a-new-price)),
**Possible transfers**, **Split like last time**, **Suggested scheduled transactions**,
**Transfer rules** and **Securities trade rules**. Filter by account (either
side of a transfer), choose oldest first, strongest first, or largest
difference first (`sort=difference`: the match cards whose bank row differs
most from the scheduled amount), then expand a group. Pages contain ten
suggestions. Pattern strength is a heuristic evidence score, not a probability;
"checked" counts detector runs, not transactions. Evidence dates link to the
underlying records.

### Confirm scheduled transactions

Each card asks one question: is this bank transaction the one you scheduled?
It shows the schedule's payee (or a transfer's other account) and account,
the **Scheduled** row against the **Bank** row with the bank's own description,
and the difference in words — "$85.00 less (47%) · 3 days late". A difference
of a quarter of the amount or more is highlighted. When Purser asked because
another bank transaction looks just as likely, or because the bank's
description doesn't match the payee, the card says so.

- **Confirm** settles the occurrence with that bank row. **Undo** puts the
  card back (`POST /suggestions/{id}/undo`).
- **Not this one** remembers that the row is not this bill's. **Undo** forgets
  that; **Pick the right one** lists the bank rows within ten days to mark it
  paid with.
- **Confirm n with small differences** confirms, in one step, the shown cards
  that differ by less than a quarter of the amount and have no reason to look
  closer.
- After a confirm, a schedule with two confirmed matches offers to confirm its
  occurrences automatically from now on; see
  [When it posts](../../how-to/schedules-and-bills/#when-it-posts). What such a
  rule confirmed in the last 7 days is listed under **Confirmed automatically**,
  each with **Send to review**.

Other cards' actions say what they do: **Link as transfer**, **Split like
this**, **Create scheduled transaction**, or **Create draft rule**. Inspect the
records before confirming. A schedule editor offers monthly, weekly, two-week
and four-week choices and preserves custom recurrence rules. A created schedule
can be edited or paused in Scheduled transactions; matches and transfers can be
undone in the register. A transfer rule still requires its separate activation
preview.

**Transactions that need review** counts, per account, the transactions that
[need review](../../how-to/review-new-transactions/), with how many have no
category and how many are reconciliation adjustments, and links to each
register filtered to them. A row leaves the count when it is categorized, or when an adjustment is
recategorized, split or accepted. Global counts count a transfer once; account
counts include both sides. Agent proposals are shown separately. The REST
summary is `GET /transactions/review-summary` (read scope).

A failed check shows an incomplete-results message and Retry. **All clear**
appears only after every attention check succeeds and every group is empty.

## Detection safeguards

Four-week patterns use a weekly recurrence with interval four when repeated
28-day gaps and calendar drift support it. Calendar-month patterns retain
monthly recurrence. Opposite-sign entries are not combined into one recurring
cash flow. When a previously stable series has a changed latest amount, the
proposal shows that latest amount and asks you to verify the possible price
change; it may instead be a one-time adjustment.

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
transfer candidates. You can still explicitly link a mislabeled bank row.
Loan and investment recurrence proposals require particular care: inspect
both accounts and the evidence to distinguish a cash movement from an internal
allocation. These safeguards use transaction evidence, not merchant-specific
or household-specific exceptions.

## Deciding

`POST /suggestions/{id}/decide` or MCP `decide_suggestion`, write scope:

| Decision | Effect |
| --- | --- |
| `accept` | Applies the draft exactly as shown. A `schedule` becomes an **active** schedule, materialized immediately; a `transfer_link` becomes a **draft** rule (below); a `match` confirms the match; a `transfer_pair` links the two rows as one transfer, exactly as confirming them in the register does — the response's `transfer` names the merged row and, when the confirm proposed one, the `transfer_link` suggestion for that pair and payee; a `split` splits the row with the draft's lines (the response's `split_transaction_id`, MCP `split.transaction_id`, is the split row); a `trade_rule` becomes a **draft** securities-trade rule (below); a `price_change` sets the schedule's amount to the new price. |
| `edit_then_accept` | Same, after merging your `edits`. A schedule takes any draft field — `name`, `rrule`, `dtstart`, `amount`, `amount_type`, `estimate_basis`, `payee`, `category`, `counterparty_account`, `autopost_policy`. A transfer link takes only what narrows or widens it — `amount_exact` (a decimal string), `window_days` (0 to 14) and `effective_from` — because its account pair and payee are what it proposes. A match has nothing to edit: to pay the bill with a different row, mark it paid with that row (`POST /matching/match`, MCP `match`). A transfer pair has nothing to edit either: to link other rows, confirm them (`POST /matching/confirm-transfer`, MCP `confirm_transfer`). A split takes `lines` (the draft's line shape: `target`, `amount`, `memo`, `backing_ids`) — the card's Edit opens the split editor prefilled and saves through the card. A trade rule takes `match_field`, `match_mode`, `match_text` and `direction` — its account is what it proposes. The edits are validated by the same schema before anything is created. |
| `reject` | Durable. `reject_scope = counterparty` means "never suggest this payee or counterparty on this account again" — for a transfer link, never again for this account pair, whatever the payee; `exact` (default) rejects just this pattern, or this pair and payee. A match is rejected exactly: the matcher never proposes that bank row for that bill again, nor the posted row that replaces it when it was pending. A transfer pair is rejected exactly too: "not a transfer" — nothing links those two rows automatically again, not even a rule you activate later. A split is rejected for that row (`exact`) or for the payee on that account (`counterparty`). A trade rule is rejected for that wording (`exact`) or for every trade rule on that account (`counterparty`). |
| `snooze` | Hides it until `snooze_until` (default 30 days). Nothing auto-accepts on expiry — it simply returns to the inbox. A snoozed match stays proposed: its bank row is still held, and the forecast still counts the bill as paid pending your confirmation, so the Dashboard's match cards don't offer it. |

A match card's accept or reject can be taken back with
`POST /suggestions/{id}/undo` (write scope): an accepted card's match goes back
to review, a rejected card's pair is proposed again and the rejection
forgotten, and the open card comes back (422 once the rows moved on). A match
accept on a fixed schedule whose bank amount differs carries `price_change_offer`
(the schedule's amount and the bank's), unless the schedule ignores price
changes. A match accept's response carries `auto_confirm_offer` when the schedule could confirm
its occurrences on its own from now on (see
[When it posts](../../how-to/schedules-and-bills/#when-it-posts)).

Deciding a match card whose proposal is already gone answers 422 and
withdraws the card, and so does deciding a transfer pair whose rows no longer
pair (one was linked elsewhere, voided or matched to a bill).

### Accepting a transfer link

A transfer-link suggestion never links anything by itself, and accepting it
does not either. Accepting creates the rule as a **draft** and returns
`projected_links`: how many of your past pairs the rule would link if you
activated it now. Activation is the rule's own confirm step — the Dashboard
card asks it right after you accept, the Rules page
(**Settings -> Categories -> Rules**) offers it for every draft, and over
REST it is `POST /rules/{rule_id}/state` with
`{"state": "active", "confirm_links": N}`. An agent can accept with
`decide_suggestion`, but there is no MCP tool to activate the rule: the count
confirm happens on the Dashboard card, the Rules page or over REST. See
[Activating a pair rule](../../how-to/rules/#activating-a-pair-rule) for why the
count is asked for.

On the Dashboard each open suggestion is a card: the headline, its source and
confidence, an evidence summary that expands into the occurrences (or, for a
transfer link, the pairs you confirmed), and the four decisions (rejecting
asks whether to reject just this one or never suggest the pair again). A card
names accounts and categories as you named them ("Checking", "Groceries"),
and a schedule card's **Edit first** picks the category, or a transfer
account, from the same list as the register.
`GET /suggestions` lists the open inbox by confidence, a page at a time
(`limit`, at most 25, and `offset` for the next page) — `?kind=schedule`,
`?kind=transfer_link`, `?kind=match`, `?kind=transfer_pair`, `?kind=split`, `?kind=trade_rule` or `?kind=price_change` narrows it, and
`?status=withdrawn` shows the cards Purser closed on its own;
`GET /suggestions/counts` says how many of each kind are open (snoozed ones
left out), and `GET /suggestions/{id}` adds the full evidence. A match card is described
under [Confirm scheduled transactions](#confirm-scheduled-transactions); its
draft adds the bank's description (`posted_description`), the bill's own
description when it says more than the payee (`note`), whether the scheduled
amount is an estimate (`amount_estimated`), its schedule and why Purser asked
(`reason`: `estimate`, `ambiguous`, `payee`, `difference`, or `returned` for a
pair someone sent back). A transfer pair
card shows where the money left and arrived, both dates and both bank texts,
with **Link as transfer**, **Snooze 30d** and **Reject** (then **Not a
transfer**).
Transfer pairs, transfer links and agent proposals carry no confidence, so
they sort after everything Purser scored. The Dashboard therefore shows each
kind on its own, its group title beside its count, ten cards at a time with a
button such as **Show 10 more of 14** for the rest, so no kind is ever hidden behind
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

### Accepting a securities-trade rule

A `trade_rule` card's accept (or Edit & accept, which changes the text, how it
matches and the direction) creates a categorize rule as a **draft** that marks
matching rows on the account as a securities trade, and returns
`projected_matches`: how many rows in your history it matches today. The card
then offers **Activate**, which needs no count to confirm (an active
categorize rule acts on new rows only); past rows are marked through the
rule's apply to history on the Rules page, which previews first. Reject this
one remembers the proposal; Never for this account stops trade-rule proposals
for the account.

## Why it remembers

Every suggestion has a stable **fingerprint** — the account it lives on plus
who it is with (a payee, or a counterparty account); for a transfer link, the
two accounts in either order plus the payee. One row per fingerprint, ever: a
pattern found tomorrow lands on the same row, a pattern you rejected last week
stays rejected, and a pattern already covered by one of your schedules — or a
pair and payee one of your `transfer_link` rules already covers — is never
suggested at all. That is what keeps the inbox from becoming noise. A match's
fingerprint is the bill's schedule slot (or the expected row) plus the bank
row, so rejecting it holds even when the bill comes back as a fresh copy in
the same slot. A transfer pair's fingerprint is its two bank rows, in either
order — as they were before any correction, so a correction of either row keeps
the same card and the same "not a transfer".

A transfer link's payee is matched through its **aliases**: if a rename rule
later merges that payee into a friendlier one, a confirm under the new name
still refreshes the same suggestion, and a rejection still holds.

The authoritative spec is
[`DESIGN.md`](https://github.com/mlamoure/purser/blob/main/DESIGN.md)
section 6 (schedules and forecasting) and decisions 57, 67, 86 and 102. Schedules
themselves are covered in
[Scheduled transactions and recurring bills](../../how-to/schedules-and-bills/), rules in
[Write deterministic rules](../../how-to/rules/).
