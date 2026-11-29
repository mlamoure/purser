---
name: weekly-review
description: >-
  Run a weekly money check-in with Purser: what changed since the last one
  (whats_new), then everything waiting for the user to decide (needs_attention):
  suggestions to accept or reject, scheduled transactions the bank has not
  shown, and transactions that need review, decided one at a time with the
  user. Use when the user asks for a weekly review or check-in, "what needs my
  attention?", "anything I should look at?", or to clear Purser's inbox.
license: AGPL-3.0-only
---

# Purser: weekly review

A review has two parts: tell the user what changed, then work through what
waits for their decision. Purser computes everything; you narrate and ask.
Amounts are decimal strings. Deciding needs the `write` scope; with `read`
only, report and give the links.

## 1. What changed

Call `whats_new(since_cursor=<the cursor from your last review>)`; a first call
without a cursor looks back 7 days. Keep the `cursor` it returns for next
time. Narrate in your own words, most important first: projected shortfalls,
bank feed problems (a login to renew at the bank), budget overages, bills
confirmed with a difference, price changes, then the rest in a sentence. Every
line carries its entity id, so you can drill into one without a search.

## 2. What needs a decision

Call `needs_attention()` (pass `account` for one account, `kind` for one
group, `limit` for more than the default 3 items per group, up to 10). It
returns the Dashboard's "Needs attention" card as data: `total` (what waits
for a decision), then `groups` in the card's order, each with its `key`,
`title` (use it as written), exact `count`, `url` and its first `items`. Only
groups with something in them are listed. When a group has more than it
lists, its `more` is the ready-made call that pages the rest
(`{tool, arguments}`: `list_suggestions` with `sort="oldest"` and an
`offset`, `list_unmatched`, or `review_batch`); `truncated` means the
response budget left an item out. Start with the headline it returns, then go
group by group.

**In an MCP Apps host** (one that draws Purser's widgets), `needs_attention`
draws as the Needs attention widget, with each item's buttons. The person's
clicks there are real decisions, made with your token. After calling it, let
the person decide in the widget; it then tells you which items were decided
(group, id and the button's label), so do not decide those again. Never call
`attention_details` yourself: it exists for the widget only.

**Anywhere else**, render the actions as buttons yourself. For each item (in
a messaging app, one message per item):

1. Say what it is in one line, from the item: a suggestion's `headline`, or a
   bill's or a row's payee, account, amount and date.
2. Offer its `actions` as the choices, each action's `label` as the button
   text. Labels are fixed words (the admin app's buttons) and never contain a
   payee, a description or an amount.
3. When the user picks one, call the action's `tool` with its `arguments`
   unchanged, after adding a value for every name in `needs`: a category path
   (from `describe`) for "Set category", the bank row's id as `posted_id` for
   "Mark paid".
4. Offer the item's `url` as "Open in Purser" for anything without a button:
   editing a draft first, activating a draft rule, undo, sending an
   automatic confirmation back to review.

Decide only what the user chose. A suggestion is the user's decision: never
accept, reject or snooze one on your own initiative. If they say "accept all
of these", act on exactly the items they meant, one call each.

## The groups

- **Scheduled transactions not seen** (`late_bills`): past their date with no
  bank row yet. Check the account before acting: it may simply be late.
  "Mark paid" (`match(expected_id, posted_id)`) needs the bank row that paid
  it, from `search_transactions` on that account; "Skip" (`skip_instance`) is
  "not this month" and is offered only for a schedule's occurrence.
- **Confirm scheduled transactions**: the bank posted a row Purser thinks is a
  scheduled one. Confirming accepts the bank's amount; rejecting means the
  matcher never pairs those two rows again. When the same bill keeps varying
  a little and the user says "always accept it", that is the schedule's
  auto-confirm rule (the bills-and-card-statements skill), set only when they
  ask.
- **Price changes**: a fixed bill (a subscription, say) now posts at a new
  amount. Accepting updates the schedule's amount to the new price;
  rejecting dismisses that price, which is not raised again.
- **Possible transfers**: two bank rows that may be one movement between the
  user's accounts. Accepting merges them into one transfer; rejecting means
  "not a transfer".
- **Split like last time**: a new row from a payee the user split before. It
  can be accepted as offered, or with changed lines (the splits-and-paychecks
  skill).
- **Suggested scheduled transactions**: a pattern Purser found, or a schedule
  an agent proposed. Accepting adds it to the forecast.
- **Transfer rules** and **Securities trade rules**: accepting creates a
  draft rule that does nothing until a person activates it in the admin app.
  Say so.
- **Confirmed automatically** (`auto_confirmed`): bank rows a schedule's
  auto-confirm rule settled in the last 7 days, with their `variance`. Nothing
  to decide and no buttons; mention a difference that looks wrong and give its
  `url` (sending it back to review is done in the admin app).
- **Transactions that need review** (`review`): a bank-sync row with no
  category, or a reconciliation adjustment nobody has explained. The group
  counts them `by_reason`, names the `accounts` with their register links,
  and lists rows newest first with their `reason`; `review_batch(account)`
  lists the rest. "Set category" and "Accept" are its buttons.
  - No category: `update_transaction(transaction_id, category=<path>)`. When
    the payee will recur, propose a rule matching the bank's wording: check
    it with `preview_rule(match_field="payee", match_mode="contains",
    match_text=<the payee's wording>)`, then `propose_rule(type="categorize",
    category=<path>, match_field="payee", match_mode="contains",
    match_text=<the same>)`. It stays a draft unless the user asked for it to
    run (`activate=true`).
  - Reconciliation adjustment: recategorize or split it to what it really
    was, or `accept_reconciliation_adjustment(transaction_id, note)` when the
    user says it is right as it is.
  A fixed row leaves the list by itself.

A suggestion's buttons are `decide_suggestion` calls (accept, reject,
snooze for 30 days, or reject with `reject_scope="counterparty"` for "Never
for this payee"). `edit_then_accept` with `edits` has no button: make it when
the user tells you what to change.

## Privacy

When the user only wants the shape of the week (how many, which accounts),
pass `withhold=["payee", "description", "amount"]` to `whats_new` and
`needs_attention`: payees arrive as references, while labels, links and
actions are unchanged and still work. To show the user the rows themselves without
repeating them, call `present(transaction_ids, note)` and reply with its link.

## 3. Wrap up

Call `needs_attention()` again and finish with what was decided and what
still waits (from its counts), and the next review's starting point (the
`whats_new` cursor you kept).
