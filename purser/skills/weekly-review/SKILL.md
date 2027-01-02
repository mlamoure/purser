---
name: weekly-review
description: >-
  Run a weekly money check-in with Purser: what changed since the last one
  (whats_new), then what needs the user's attention (needs_attention):
  problems such as late bills first, then what only the user can decide,
  decided one at a time with the user, with recommendations offered as
  optional. Use when the user asks for a weekly review or check-in, "what
  needs my attention?", "anything I should look at?", or to clear Purser's
  inbox.
license: PolyForm-Noncommercial-1.0.0
---

# Purser: weekly review

A review has two parts: tell the user what changed, then work through what
waits for their decision. Purser computes everything; you narrate and ask.
Amounts are decimal strings. Deciding needs the `write` scope; with `read`
only, report and give the links.

## 1. What changed

Call `whats_new(since_cursor=<the cursor from your last review>)`; a first call
without a cursor looks back 7 days. Keep the `cursor` it returns for next
time. Narrate in your own words, most important first: projected shortfalls and credit-limit breaches,
bank feed problems (a login to renew at the bank), a bank that re-sent transactions
with the opposite sign (`sign_changes`) or a balance adjustment that looks
like rows with the wrong sign (`suspect_true_ups`), budget overages, bills
confirmed with a difference, price changes, then the rest in a sentence. Every
line carries its entity id, so you can drill into one without a search.

## 2. What needs a decision

Call `needs_attention()` (pass `account` for one account, `kind` with a type
key for one type, `limit` for more than the default 3 items per type, up to
10). It returns the web app's Needs attention page as data: `total`, then
`groups`, one per type with something in it, in the page's order. Each group
has its `key`, `title` and `help` (use them as written), `level`, exact
`count`, `counted`, `url` and its first `items`. When a group has more than it
lists, its `more` is the ready-made call that pages the rest (`{tool,
arguments}`: `list_suggestions` with `sort="oldest"` and an `offset`,
`list_unmatched`, or `review_batch`); `truncated` means the response budget
left an item out. Start with the headline it returns, then go type by type.

**What counts.** Every type has a level: `problem` (something may be wrong),
`decide` (only the user can decide), `recommended` (optional) and `done`
(already done, nothing to decide). `total` counts the problem and decide
items only; it is the number the user sees on the Needs attention link.
Recommendation and done types have their own `count` and add nothing to `total`
(their `counted` is 0). Walk the types in the order they come: problems
first, then decisions; then offer the recommendations as optional ("there are
also 3 category rules you could add, if you like"), never as something
overdue; then mention what was done automatically.

**In an MCP Apps host** (one that draws Purser's widgets), `needs_attention`
draws as the Needs attention widget, with each item's buttons. The person's
clicks there are real decisions, made with your token. After calling it, let
the person decide in the widget; it then tells you which items were decided
(type, id and the button's label), so do not decide those again. Never call
`attention_details` yourself: it exists for the widget only.

**Anywhere else**, render the actions as buttons yourself. For each item (in
a messaging app, one message per item):

1. Say what it is in one line, from the item: a suggestion's `headline`, or a
   bill's or a row's payee, account, amount and date.
2. Offer its `actions` as the choices, each action's `label` as the button
   text. Labels are fixed words (the Purser UI's buttons) and never contain a
   payee, a description or an amount.
3. When the user picks one, call the action's `tool` with its `arguments`
   unchanged, after adding a value for every name in `needs`: a category path
   (from `describe`) for "Set category", the bank transaction's id as `posted_id` for
   "Find payment", the `amount` and `date` actually paid for "Mark paid", the
   new `date` for "Change expected date".
4. Offer the item's `url` as "Open in Purser" for anything without a button:
   editing a draft first, activating a draft rule, undo, sending an
   automatic confirmation back to review.

Decide only what the user chose. A suggestion is the user's decision: never
accept, reject or snooze one on your own initiative. If they say "accept all
of these", act on exactly the items they meant, one call each.

## The types

Problems:

- **Late bills** (`late_bills`): planned payments, deposits and transfers
  past their date with nothing recorded for them yet. The first action
  follows the account. With a bank feed it is "Find payment" ("Find
  deposit", "Find transfer"): `payment_candidates(transaction_id)` lists the
  bank transactions that could have paid it, best first; when the right one is not
  there, call it again with `days` = the answer's `wider_days`. Show the
  user the row's payee, date and amount beside the bill's, and on their say
  call `match(expected_id, posted_id)`: it matches the bill however late the
  row or different its amount. With no bank feed it is "Mark paid" ("Mark
  received", "Record transfer"): ask what was paid and when, then
  `settle_expected(transaction_id, amount, date)`. "Change expected date"
  (`reschedule_expected(transaction_id, date)`) moves this one payment and
  leaves the series; "Skip this payment" is "not this month" for an
  occurrence of a series, "Cancel planned payment" drops a one-time one;
  "Remind me tomorrow" (`remind_tomorrow`) only takes it off this list until
  the next day. A bill no longer open is refused, saying
  what happened to it: tell the user and read the list again.
- **Unmatched entries** (`unmatched_entries`): a purchase the user recorded
  after the fact, or a scheduled transaction entered on its due date, that
  no bank transaction has matched, listed only 7 days past it (the household's
  entry match window, 5 days unless changed, plus 2). Entries on accounts
  with no bank feed are never listed here. For a purchase nothing is owed.
  For a scheduled transaction, ask whether it was paid, paid from
  another account or came in at another amount. "Find transaction" works like "Find payment": a tip or a typo
  usually explains why the amounts differ. To correct the entry itself,
  offer its `url`.
- **Late transfers** (`late_transfers`): a recorded transfer still waiting
  to clear after the affected account's `transfer_alert_days` (3, 7, 14 or
  30 days). The `bill.late` event follows the same wait. Never (0) turns
  off both for that account. Nothing is owed.
- **Reconciliation adjustments** (`reconciliation_adjustments`): the
  difference a reconcile posted that nobody has explained. Its buttons are
  "Set category" (recategorize it to what it really was; a split is made in
  the Purser UI) and "Accept"
  (`accept_reconciliation_adjustment(transaction_id, note)`), when the user
  says it is right as it is. When the user has since recorded the rows it
  stood for, or the reconciliation was a mistake, it is voided like any row
  (`void_transaction(transaction_id)`): that undoes the reconciliation.
- **Bank sign changes** (`sign_changes`, kind `sign_change`): the bank sent
  again, with the opposite sign, transactions Purser already had, so it may
  have changed how it signs amounts on that account and new ones may be
  landing backwards. Purser skipped the copies; nothing was lost. Tell the
  user what the item says (its `pairs`: each date with the sign the bank used
  before and now) and its `advice`, and give its `settings_url`. The fix is
  theirs: check the account's new transactions and, if the bank flipped every
  kind of row, flip the account's feed setting (`feed_invert`, an admin
  change). Never change that setting or correct rows on your own initiative.
  "Acknowledge" (`decide_suggestion(suggestion_id, decision="accept")`) clears
  it once they have seen it; it comes back only for a newly re-sent row.
- **Bank connections** (`bank_connections`): a bank login that needs the
  user. Tell them what the item says and give its `url`; never ask for a
  bank password.
- **Rules to closed accounts** (`rules_to_closed_accounts`): an active rule
  sends rows to an account that is closed, so it files nothing. Show the
  item's `message`; the user reopens the account or changes or pauses the
  rule (no buttons).

To decide:

- **Confirm matches** (`payment_variations`) lists `match` cards.
  Compare the scheduled payment with the bank transaction. Say which details differ.
  When two schedules could fit the same bank transactions, show both assignments
  together and ask which deposit or charge goes with each schedule. The user
  can compare and confirm the pair in Needs attention. Confirming accepts the
  bank amount. Rejecting keeps those two from being paired again.
  When the same bill
  keeps varying a little and the user says "always accept it", that is the
  schedule's amount tolerance (the bills-and-card-statements skill), set
  only when they ask.
  A `match` with `draft.reason` = `price_changed` is a fixed bill (a
  subscription, say) charged at a new amount: after confirming it,
  `update_schedule(schedule_id, amount=...)` sets the new price when the
  user says it changed.
- **Possible transfers** (`possible_transfers`): two rows (bank transactions, or one
  the user entered by hand) that may be one movement between the user's
  accounts. Accepting confirms them as one
  transfer; rejecting means "not a transfer".
- **Uncategorized transactions** (`uncategorized`): bank transactions with no
  category. `count` is all of them; `counted` is only those dated within the
  last `days` days (the look-back window, 90 unless the user changed it under
  Settings -> General), and only those add to `total`. Say both when they
  differ ("12 from the last 90 days, 340 in all"). The web page lists recent
  rows and links to older ones in Transactions. Lead with the recent ones.
  "Set category" is the button:
  `update_transaction(transaction_id, category=<path>)`. When the payee will
  recur, propose a rule matching the bank's wording: check it with
  `preview_rule(match_field="payee", match_mode="contains",
  match_text=<the payee's wording>)`, then `propose_rule(type="categorize",
  category=<path>, match_field="payee", match_mode="contains",
  match_text=<the same>)`. It stays a draft unless the user asked for it to
  run (`activate=true`).
  Look across the rows for **one merchant under several payee names**: a
  reference that changes with every charge (`Example Tips Ab`, `Example Tips
  Cd`), a wallet word in front on one card only, a place name cut short.
  Purser has no detector for this; you judge it. Propose one `rename` rule
  that folds them into one payee: check it with `preview_rule(match_field=
  "payee", match_mode="prefix", match_text=<the shared part>)` (`contains`
  when the shared part is not at the start), then `propose_rule(type=
  "rename", payee_name=<the one name>, match_field="payee",
  match_mode="prefix", match_text=<the same>)`. Like every rule it does
  nothing until it is activated. New rows then arrive under the one name;
  applying it to history (Purser UI) makes payee memory read the old names
  together, but past rows keep their names, so a categorize rule for them
  needs the same `prefix` or `contains` predicate.
  "From now on tag these as X" is a `rename` rule too: `tags=["X"]`, with
  `payee_name` left out unless the name should change. Its answer says how
  many `past_transactions` it would tag; ask before tagging those.
- **Split entries to match** (`split_entries`): one item per account whose
  bank transaction equals several split lines counted before it came. Each of its
  `combinations` is the evidence for one match: the bank transaction (`row`), the
  `entries` dated within its window that sum exactly to it (`total`,
  `difference` 0) and whether they share a payee (`same_payee`). Show it
  and match only when the user agrees (the splits-and-paychecks skill);
  Purser never matches one itself.
- A type whose key is a suggestion kind not listed here (a newer Purser):
  give its headlines and `url`s; it has no buttons.

The review types (`uncategorized`, `reconciliation_adjustments`) name their
`accounts` with register links and list rows newest first with their
`reason`. Their `more` is a `review_batch` call with the type's `reason` and
an `offset` past the rows already listed: call it as given, add the rows it
returns to `offset`, and call again until `remaining` is 0. A fixed row
leaves the list by itself.

Recommendations (optional; offer, never press):

- **Recommended scheduled transactions** (`recommended_schedules`, kind
  `schedule`): a pattern Purser found, or a schedule an agent proposed.
  Accepting adds it to the forecast.
- **Category rules** (`category_rules`) holds two kinds, in this order:
  `split` (a new row from a payee the user split before; accept it as
  offered, or with changed lines, the splits-and-paychecks skill), then
  `trade_rule` (accepting creates a draft rule that does nothing until a
  person activates it in the Purser UI; say so). Its
  `evidence_summary.projected_matches` is how many rows the rule would mark
  now: quote it.
- Linking a `transfer_pair` card (or matching a `split_backing` one) may
  answer `repeats: true` with a drafted rule: the user has linked this
  before. Ask whether to link it automatically from now on; with a yes,
  `confirm_transfer` / `decide_suggestion` take `create_rule=true` (check
  `preview_link_rule` first to ask before the link).
- When the user wants none of either type's cards, `dismiss_recommendation`
  (`kind` the type's key, `decision` `reject`, `confirm_count` the group's
  `count`) rejects every open one for good, with no undo. Tell them the
  count and that it cannot be taken back, and call it only when they agree.
- **Other uncategorized transactions** (`uncategorized_other`): one item
  saying how many transactions have no category without needing review
  (`rows`, usually imported history), from `oldest_date` to `newest_date`.
  Mention it once; if the user wants to work through them, page them with
  `search_transactions` and its `q`, and categorize the ones they decide
  (`update_transaction`, or a rule for a payee). If they would rather not
  be reminded, its actions snooze it for 30 days or hide it for good
  (`dismiss_recommendation`); the count stays in `describe`.
- **Stale prices** (`stale_prices`): per brokerage account, holdings still
  valued at an old price (`holdings`: `symbol`, `price_as_of`, `value`), so
  the account's value and net worth may be off. Mention it; if the user
  knows the current price (from the plan's site, a statement), "Record
  price" is `record_price(symbol, date, close)`. Never guess a price.

Done for you:

- **Confirmed automatically** (`confirmed_automatically`): scheduled
  transactions matched on their own in the last 7 days at another amount than
  the scheduled one, with their `variance`, and bank transactions matched on their own
  to a split's line. Nothing to decide and no buttons; mention a difference that
  looks wrong and give its `url` (sending it back to review is done in the
  Purser UI).

A suggestion's buttons are `decide_suggestion` calls (accept, reject,
snooze for 30 days, or reject with `reject_scope="counterparty"` for "never
again"). Use each action's `label` as given: the "never again" button reads
differently by kind (for this payee, this pair or this account).
`edit_then_accept` with `edits` has no button: make it when the user tells
you what to change.

## A row that should not count

Sometimes a bank transaction should not be in the ledger at all: the bank delivered
one charge twice (a second copy a day later, or with a store number added),
or it lists a row only for information, already counted in another row (a
loan servicer itemizing the month's interest beside a payment that includes
it). That is a void, not a category:

- **Void** when the row should not exist. Find the row it repeats with
  `search_transactions` on that account, confirm with the user, then
  `void_transaction(transaction_id)`, with a `note` if one helps. Void one
  copy only: Purser does not check that the other still counts, and a posted
  row beside a pending one of the same amount is usually that charge posting
  (the next sync pairs them, so void neither). The row stays in the ledger as
  history, counts zero, and no sync brings it back.
- **Recategorize** when the row is real but filed wrong
  (`update_transaction(transaction_id, category=<path>)`). A row in the
  wrong category is never voided.
- **Never void to hide a balance gap.** When the balance disagrees with the
  bank and no row is wrong, the difference belongs in a reconciliation
  (`reconcile_account`), which records it openly. Void only a row the user
  agrees should not count.

Undo is `void_transaction(transaction_id, restore=true)`. A transfer, a
split, a trade's cash and Purser's own entries are refused with what to do
instead (unlink, remove the split, reverse the trade); follow it.

## Privacy

When the user only wants the shape of the week (how many, which accounts),
pass `withhold=["payee", "description", "amount"]` to `whats_new` and
`needs_attention`: payees arrive as references, while labels, links and
actions are unchanged and still work. To show the user the rows themselves without
repeating them, call `present(transaction_ids, note)` and reply with its link.

## 3. Wrap up

Call `needs_attention()` again and finish with what was decided and what
still waits (from `total` and the counts; recommendations as "also
available", not as unfinished), and the next review's starting point (the
`whats_new` cursor you kept).
