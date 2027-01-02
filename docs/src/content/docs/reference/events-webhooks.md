---
title: Events and webhooks
description: The durable event stream, every event type, admin webhooks (filters, data, corrections, an authorization header, OpenClaw) and the MCP Events extension agents subscribe through.
---

Every notable state change appends a row to a durable `events` stream in the
same transaction as the change itself. Consume it three ways: poll
`GET /events` (read scope, cursor-paginated — the same stream the `whats_new`
MCP tool digests), register admin webhooks, or let an agent subscribe through
the [MCP Events extension](#mcp-events) (poll or signed webhooks, with
filters).

`GET /events?withhold=amount` leaves every single amount out of the payloads
(a row's or a bill's amount, a split line's `line_amount`, what a balance
true-up held back for waiting split entries, the change a purge of
retired rows made to an account's balance, a budget line's own `budget` and
`scheduled_remaining`) and names them in each item's `withheld`; balances,
holdings values, a budget line's `actual` spending and counts stay, as do
share quantities and scores, which are not money. `withhold=description`
leaves out descriptions, names, notes, a bank's message and a sync's error
text, and a value change's `reference`; `withhold=payee` replaces payee names
with references. Every event type and payload key is declared in Purser's
source, so what each choice leaves out is known for every event. A token
without admin scope only ever receives declared keys: should a build emit a
key (or an event type) it does not declare, the key is left out for that
token whatever it asked, and the item's `undeclared` lists what was left out
(it is null otherwise). The event itself is still recorded, and nothing
fails because of it.

## Agent request events

Use `agent_request.queued` to wake your agent when a request enters or
reenters the queue. Have it list and claim the request through REST or MCP.
`agent_request.answered` records that the agent finished a claim and includes
the number of changes it reported. A follow-up received during a claim can
queue the thread again after that answer is saved. Both events contain
identifiers and status details. Read the thread through the authorized
agent request interface for its text, labels and amounts.

See [Work with your agent in the Purser UI](../../how-to/agent-ui/).

## Event types

| Type | Fires when |
| --- | --- |
| `agent_request.queued` | A request enters the queue. The payload has `request_id`, `mode`, `kinds` and `follow_up`. |
| `agent_request.answered` | The agent completes a claim. The payload has `request_id`, `mode`, `outcome` and the number of `reported_changes`. |
| `account.balance_adjusted` | After a sync, Purser put a brokerage account's cash in step with the balance its broker reported, less the holdings from the same sync ([Mark brokerage buys and sells](../../how-to/brokerage-trades/#keep-the-accounts-cash-in-step-with-the-broker)). Once per account and sync. Payload: `account_id`, `path`, `currency`, `as_of` (the broker's balance date, the entry's date), `amount` (signed, ledger sign), `transaction_id`, `reported`, `holdings_value`, `postings_before` and `raw_fetch_id`, plus `suspect_sign` (a list of transaction ids) when the adjustment is exactly what those rows of the same sync, imported with the wrong sign, would leave: a hint that the broker may have changed how it signs amounts; the adjustment posts either way ([When a bank changes its sign convention](../../how-to/simplefin/#when-a-bank-changes-its-sign-convention)); and `held_for_split_entries` with `split_entries` when the cash adjustment accounts for waiting split entries dated on or before the balance date. The fields give their signed total and count. `withhold=amount` leaves the total out. |
| `account.starting_balance_set` | An account's starting balance from the bank was set, changed or removed ([Start an account from the bank's balance](../../how-to/starting-balance/)). `reason` is `set`, `history_arrived` (a brokerage account's investment transactions first arrived from its feed; `bank_balance` is then the cash the account was set to on that day), `older_history` (rows arrived dated before the account's first feed transaction, and the entry gave way by their sum), `basis` (the bank's pending basis was learned) or `removed`; the payload carries `amount`, `previous_amount`, `date`, `basis`, `bank_balance` and `transaction_id`. |
| `account.closed` | An account is closed: its leftover balance posted (to an adjustment category, or for a hand-valued asset or a loan as a last change in its value or balance against `equity.revaluation`) and its feed unmapped. |
| `account.deleted` | A duplicate account is hard-deleted via the guarded CLI. |
| `account.feed_rows_purged` | An account's feed-origin rows are hard-deleted via the guarded `purge-feed-rows` CLI. |
| `account.moved` | An account moves to a new path (`PATCH /accounts/{id}` with `path`). The payload carries the new `path`, the `from_path`, and `accounts_moved` — the account plus every account beneath it. |
| `account.reconciled` | An account is reconciled to a statement balance (adjustment posted when needed, reconciliation recorded). Payload below. |
| `account.reopened` | A closed account is reopened. |
| `account.retired_rows_purged` | Rows no feed can rebuild (an import batch, or manual transactions) are removed with everything derived from them via the guarded `purge-retired-rows` CLI; one event per account touched. The payload names the `path`, the `batches` and `rows` selected and counts `transactions_deleted` and `transactions_restored` on that account, with its `balance_change`; `transactions_voided` is always 0 (kept for older subscribers). |
| `balance.drift` | A synced account's feed-reported balance disagrees with the ledger (once per drift episode; cash and card accounts, plus a brokerage account whose holdings are entered in Purser and whose feed balance an admin marked as its cash); the payload's `mode` names the basis the delta is measured on, `posted_only` or `pending_inclusive`, and `basis_pinned: true` appears only when that basis is the account's admin-set pin rather than learned. |
| `budget.threshold` | A line of the **active** budget goes over, or is projected to (the daily check at 07:25 UTC; reading a budget's status never emits it). Expense lines only, sub-allocations included, judged as the budget's status judges them: a line counts spending only from when it has a target, and a yearly line inside a monthly one is judged on its own, so it never pushes the monthly line over. An income line that receives more than planned does not fire. Once per category, period and level: `level` is `projected_over` (spent so far plus the scheduled bills still to come exceeds the budget) or `over` (spent so far exceeds it), so a line that is projected over and later goes over fires twice, and making another budget active does not repeat a category already reported for that period and level. `period` is the line's own: `2026-11` for a monthly line, `2026` for a yearly one. For a week into a new month the previous month is checked again, so rows that post a few days late still count. Payload: `budget_id`, `category` (the path), `period`, `level`, and `budget`, `actual` and `scheduled_remaining` as decimal strings (`scheduled_remaining` is `"0.00"` for a month that has ended), for example `{"budget_id": "3f2a9c1e-7b4d-4e8a-9c0f-1d2e3f4a5b6c", "category": "expenses.dining", "period": "2026-11", "level": "over", "budget": "300.00", "actual": "342.18", "scheduled_remaining": "0.00"}`. `whats_new` lists them in `budget`: a count and up to three lines, largest overage first. |
| `bill.late` | An expected transaction (a schedule instance, a manual bill, or an uncleared imported row) passes its date unmatched. With **Timing varies**, it must pass its matching window. A purchase a person or an agent entered by hand after the fact (no schedule, dated on or before the day it was entered) waits 7 days past its date first: the entry match window (5 days unless you changed it in Settings) plus 2 days for the bank's transaction to arrive. On an account with no bank feed, or on a loan or property, a manual entry or a bill entered by you or its schedule is never late. A transfer already recorded on both accounts, by hand or by its schedule, follows the account's `transfer_alert_days` instead: the event is sent when that many days have passed and the bank's transaction has not arrived, the same day the transfer appears in Needs attention. At `0` (Never) it is not sent. |
| `feed.account_failed` | A mapped SimpleFIN account reports an account-level error (`act.failed`, `act.missingdata`) on two syncs in a row. Once per episode: the payload carries `account` (the path), `institution`, `code` and `message`. Usually clears on its own; `feed.recovered` follows the first clean sync. |
| `feed.sign_changed` | An import found rows the bank re-sent with the opposite sign of rows the ledger holds from an earlier fetch, while no longer listing the originals: the bank may have changed how it signs amounts on that account ([When a bank changes its sign convention](../../how-to/simplefin/#when-a-bank-changes-its-sign-convention)). Once per original row, never again for it; one event per account and sync (a backfill, refetch or map re-import: per fetch), counting the originals reported for the first time. Copies of posted rows were skipped, copies of open pendings imported. Payload: `account_id`, `account` (the path), `count`, `skipped`, `imported`, `first_date`, `last_date`, `feed_invert` (the account's setting), `suggestion_id` (the `sign_change` item on Needs attention, which says what to do), `raw_fetch_id` and `pairs` (up to 10: `date`, `was` and `now`, the amounts the bank sent before and now, raw, `original_id`, the row that holds the money now, which is the transfer or split for a row linked or matched since, and `outcome`). A replay emits none. |
| `feed.auth_required` | A bank login reports a connection-level error (`con.auth`: log in to that bank again in SimpleFIN Bridge). Once per episode, from the first sync that reports it: the payload carries `institution` (the login's name), `conn_id`, `code` and `message`. |
| `feed.recovered` | A feed problem clears. The payload's `kind` says which: `auth` (with `institution`, `conn_id`), `account_failed` (with `account`, `institution`) or `stale` (with `account`, `institution`, the new `balance_date` and `stale_since`, the frozen date). |
| `feed.stale` | A mapped SimpleFIN account's bank balance date is more than `feed_stale_days` (default 4) days old: the bank has stopped updating, often because its login needs attention. Once per account and frozen date, so a bank that updates and freezes again fires again: the payload carries `account`, `institution`, `balance_date` and `stale_days` (its age). |
| `loan.terms_set` | A loan’s terms were set or removed. The payload carries `account` (path), `account_id` and `operation`. |
| `loan.rate_changed` | A dated loan rate was recorded or removed. The payload also carries `effective_on`. |
| `forecast.shortfall` | At 07:15 UTC Purser projects open accounts 30 days ahead. It emits once per account and first date below a cash account’s minimum or above a credit card’s limit. The payload carries `account` (path), `date` (first breach), `low` (lowest projected balance in ledger sign), `min_balance` (the configured minimum or positive limit) and `threshold_kind` (`minimum_balance` or `credit_limit`). Earlier events may lack `threshold_kind`. Set the threshold through `PATCH /accounts/{id}`, MCP `update_account` or the Purser UI. Clearing it stops future alerts. Amount withholding omits the configured threshold. |
| `match.proposed` | The matcher proposes an expected-vs-imported pair. A second one for the same `expected_id` replaces the first: a clearly better bank transaction arrived, and the earlier proposal was withdrawn, which emits nothing. |
| `match.confirmed` | A match is confirmed. |
| `pending.vanished` | A pending imported row disappears without a usable posted successor. A pending transfer needs one unambiguous same-amount bank transaction on its own account within 7 days. An existing choice or match on that posted row can also prevent the transfer from carrying forward. If the transfer cannot carry forward, `transfer_account_id` identifies its bank account and `transfer_destination` names the other account. The `whats_new` digest itemizes those transfers first at any amount, with the original destination under `review_transfer_to`. When other bank evidence already backs a transfer, the event and digest include `retained_transfer_id`. Review that transfer and the bank register named by the digest’s `account`: both the transfer and new bank transactions can count. |
| `position.updated` | A position entered in Purser changes: opened, renamed, an event recorded or reversed, closed, or reopened, or one of its lots voided, its basis corrected or its name set. The payload names the `account` path, `position_id`, `symbol` and `change` (`opened`, `renamed`, `recorded`, `imported`, `reversed`, `closed`, `reopened`, `lot_voided`, `lot_basis`, `lot_plan`); a rename adds the new `name` (null when cleared), a recorded or reversed event adds `kind`, `occurred_on` and `quantity_held` (today's share count), an imported history (one event for all of a position's days) adds `events`, `first`, `last` and `quantity_held`, a recorded trade that moved cash adds its cash row's `cash_transaction_id`, a buy recorded as the purchase of a captured lot adds that lot's `linked_lot_id`, and a lot change adds `lot_id`. |
| `holdings.captured` | A lot or award capture is applied ([Track tax lots and equity awards](../../how-to/lots-and-awards/)). The payload carries `account` (the path), `kind` (`lots` or `awards`), `as_of`, `completeness`, `changes` (counts by kind), `repeat` (the same holdings as the previous capture: freshness only) and, for lots, `symbols` and `skipped_symbols`. An exact retry of an applied capture emits nothing. Never a lot or grant reference. |
| `award.updated` | An equity award changes: a vest recorded (`change` `vested`, with `vest_date`, `net_quantity` and `linked`), a vest forfeited or set back to scheduled (`forfeited`, `scheduled`), or its units, name or note corrected (`updated`). The payload carries `award_id` and `symbol`, never the grant reference. |
| `price.fetch_failed` | The price fetch (daily, or an admin's fetch-now) could not get or store some of a symbol's closes: the provider refused or failed a request, the store failed, or the answer carried closes out of range, which are dropped. Once per symbol per day for a failed request, and once more that day when closes were dropped, however often the fetch runs; the payload carries `provider`, `symbol`, `status` (the HTTP status, `200` for dropped closes, or null for a transport or store failure) and `reason` (a fixed phrase such as `refused` or `2 close(s) out of range dropped`, or an exception's class name). Never the API key or a provider message. |
| `price.stale` | A symbol held by a position entered in Purser has a newest close older than the staleness threshold, or no close at all. Once per symbol per stale close: the payload's `price_as_of` (null when there is none) and `stale_days`; a fresher close ends it, and a later stale close fires again. |
| `holding.unpriced` | A brokerage feed reports a held fund with no value (0 or none: a plan-only fund no provider prices) and no recorded price values it. Once per account and symbol when it turns unpriced, re-armed once the position was priced: the payload carries `account` (the path), `symbol`, `quantity`, `as_of` (the date of the set it sits in) and `unpriceable`. `record_price` under the fund's ticker values it; when `unpriceable` is true the feed sent a description instead of a ticker, and no recorded price can value it. |
| `holding.period_open` | A brokerage account switched back to the feed still counts the holdings entered in Purser because no sync of it has arrived since, for longer than the price staleness threshold. Once per account and switch: the payload carries `account` (the path), `since` (the day of the switch) and `stale_days`. Check the connection, or the account's mapping. |
| `recurring.price_changed` | A recurring charge's amount changed: an estimated schedule's estimate moved after a confirmed match, or (payload `fixed: true`) a fixed schedule's amount was updated to a new price, by you, an agent or the offer after a changed charge. The payload names `schedule_id`, `payee`, `old_estimate`, `new_estimate` and `delta`. |
| `suggestion.created` | A new suggestion lands in the inbox (detected pattern, agent proposal, new-liability scan, a match proposal's card — emitted beside `match.proposed` — a transfer candidate's card, emitted beside `transfer.candidate`, or a `trade_rule` rule proposed by marking a row a securities trade); `dedup_key` is its fingerprint. The payload carries `kind` and `source`; a `match` one `account`, `label`, `expected_date` and `posted_amount`, a `transfer_pair` one `account` (where the money left), `counterparty_account` (where it arrived) and `amount`, a `split` one the `transaction_id` and the `template_id` it copies, a `split_backing` one the split's `transaction_id`, the line's `account` and the `row_ids`, a `trade_rule` one `account`. A re-detection refreshes the open suggestion and emits nothing, and so does a card re-opened because its match was proposed again or its pair is a candidate again. "Not a transfer" on a pair that had no card writes its suggestion rejected, and emits this event and `suggestion.decided`. |
| `suggestion.decided` | A suggestion is accepted, rejected or snoozed; the payload names the `kind`, the decision and, for accepts, what was created: `result_entity_type` `schedule` (active), `rule` (a `trade_rule`'s securities-trade rule, still a draft until you activate it), `match`, or `transaction` (a transfer pair's linked transfer, a split suggestion's split row, or the split whose entry a `split_backing` suggestion matched). A match Purser made on its own writes its `split_backing` suggestion already accepted and emits `suggestion.created` and this event; undoing the match marks it rejected and emits this event again. A match card decided in the register (confirm, reject, or marking the bill paid with that row) emits it too, and so does a transfer pair confirmed or marked "not a transfer" in the register; a card Purser withdraws emits nothing. |
| `sync.failed` | A sync attempt fails. `access_refused`, when present, is Purser's words for SimpleFIN Bridge refusing Purser's own access (HTTP 401, 402 or 403); Needs attention lists it until the next completed sync. |
| `transaction.posted` | A transaction reaches `posted`. |
| `transaction.voided` | A person or an agent voided a row so it no longer counts (`POST /transactions/{id}/void`, MCP `void_transaction`): a posted row corrected to zero, or a pending row voided. The event's entity is the row taken out; the payload names `voided_id` (the zero row a posted void left, null for a pending), `void_id`, `prior_status` and `date`. A replay that voids a re-landed row again emits nothing. Skipping an expected row emits nothing new. |
| `transaction.void_posted` | A charge a person or an agent voided while it was pending was posted by the bank under the pending's own identity: the posted row counts (a voided pending never holds back its posted form) and the void ends. The event's entity is the posted row; the payload names `original_id` (the voided pending), `void_id` and `date`. `whats_new` lists it under `voided_pendings_posted`. |
| `transaction.restored` | A void is undone (`POST /transactions/{id}/restore`, MCP `void_transaction` with `restore=true`). The event's entity is the row that counts again; the payload names `original_id`, `void_id`, `prior_status` and `date`. |
| `transaction.split` | A row is split, or a split's lines change (`PUT /transactions/{id}/split`, MCP `split_transaction`, an accepted `split` suggestion). The payload names the `transaction_id` (the split row; for a posted row the replacement), `replaces_id`, the `account` and `amount`, each line's `target` and `amount` with the bank transactions that back it (`backing`: id and the status it had), and `restored_ids` — the rows that backed it before and came back. |
| `transaction.unsplit` | A split is removed: the payload names the `transaction_id` of the row now, `replaces_id`, its `category` and `restored_ids`, the bank transactions that backed its account lines, back as they were. |
| `merge.created` | Bank transactions matched split entries (a split's `[Account]` lines) on their account, or entries were kept as they are: the sync's certain one-to-one match, an accepted `split_backing` suggestion, a split saved with bank transactions in `backing_ids`, `POST /merges`, MCP `merge_split_entries` (`kind: feed_rows`), or `POST /merges/keep` (`kind: kept`). The payload names the match (`merge_id`), the account (`account_id`, `account`), `kind`, `automatic`, `converted` (always false: a match made from a line matched before 2026.12.1 emits no event), the record's `date` (its latest row's), the `amount` matched, the splits (`split_ids`) and the record rows (`row_ids`). `withhold=amount` leaves `amount` out. |
| `merge.removed` | A match of split entries was undone (`DELETE /merges/{id}`, MCP `unmerge`, Undo, or Purser: a pending record that posted for another amount or vanished, a bank transaction that turned out to be one side of a transfer, a purge). The payload names the match, the account, `kind`, `reason`, the `amount`, the splits and the bank transactions as they are now. |
| `transaction.split_backing_removed` | A bank transaction was released from a split's `[Account]` line that was matched before 2026.12.1 and stays as it was: the split was saved, or an earlier transaction was edited, without that row. It is sent for such a line only; the end of any other match is `merge.removed`. One event per row. The payload names the split (`transaction_id`), the line (`line`, `line_amount`), the row (`from_id`) and the row that counts again (`restored_id`), its `status` and the `reason`; `line_amount` is withheld with `withhold=amount`. |
| `transfer.candidate` | An amount+window pair looks like a transfer but carries no signal (name, `transfer_link` rule or transfer schedule). Emitted once per pair (`dedup_key` = the pair key of the two posted rows as they were before any correction) by the matching pass that runs after each import and in the nightly job, when both sides are posted and the newer is at most 60 days old — the pairs that get an inbox card; reading `GET /matching/transfer-candidates` emits nothing. Once per pair of bank lines: a later correction of either row, or the posted row that replaces a pending one, does not emit it again. A pair rejected as not a transfer, or unlinked, emits nothing. |
| `transfer.auto_linked` | The deterministic auto-linker links a pair (never while the household's matching option is Recommend): exact opposite amounts within the window, plus a signal — a name signal, a categorization rule naming the other account, a `transfer_link` rule declaring the pair (whose `window_days` may set that pair's window, and whose payee scope, when it has one, a leg's payee must match), or a transfer schedule's instance covering it. The payload's `signal` names the first that applies: `rule:<rule id>`, `categorize_rule:<rule id>`, `name` or `schedule:<schedule id>`. |
| `transfer.converted` | A row became a transfer through the `[account]` sugar — your edit or a categorize rule — without linking to another row: converted in place (a pending row) or replaced by a transfer (a posted row). The payload names the `transfer_id`, the `account` the row was on and the `counterparty_account`; `dedup_key` is the id of the account the row was on. An in-place conversion also records whether it was `automated`. An `[account]` edit that links two rows or absorbs one emits `transfer.confirmed` or `transfer.absorbed` instead. |
| `transfer.bank_posted` | The bank posted a receipt a person had already marked posted, under the same identity or a uniquely matched masked reference. The event records the bank account, fetch ID, and posting date. |
| `transfer.confirmed` | A transfer pair is linked by an explicit confirm. A split loan payment's payload also carries `remainder` (the interest/fee amount) and `remainder_category`; those keys are absent on an ordinary transfer. |
| `transfer.absorbed` | A late-arriving counterpart is absorbed into an existing transfer's waiting side. The payload's `signal` says why: `rule:<rule id>`, `name` (its text names a transfer), `amount` (the exact amount within the window alone, as the only fit both ways) or `user` (a person's or an agent's confirm). |
| `transfer.unlinked` | A transfer link is undone. |
| `asset.stale` | A hand-valued asset's value is older than its `revalue_after_days` (the daily check at 07:20 UTC). Once per stale value: payload `account` (path), `last_valued` (null when never valued), `revalue_after_days`. `whats_new` lists such assets in `stale_assets` on every call until a value is recorded. |
| `asset.value_changed` | A hand-valued asset's value or a loan's balance changed: a value change recorded or reversed, or a feed-reported balance applied. Payload: `account_id`, `path`, `as_of`, `amount` (signed), `transaction_id`, and `reference` or `reverses`. A value set by reconciling emits `account.reconciled` instead. |
| `variance.threshold` | A matched pair's amount variance exceeds the threshold. |

### account.reconciled payload

Emitted once, when a reconciliation is recorded. Dry runs and retries emit
nothing. The event's `entity_id` is the account. Amounts are decimal strings in
the ledger's sign (a card is negative when owed), except `statement_balance`,
which is the figure as the statement prints it:

```json
{
  "path": "liabilities.card",
  "currency": "USD",
  "reconciliation_id": "8d1f6c0e-5b7a-4f0e-9c3d-2a6b1e4f7c90",
  "as_of": "2026-09-30",
  "basis": "posted",
  "component": "balance",
  "statement_balance": "425.0000",
  "target_balance": "-425.0000",
  "ledger_balance": "-400.0000",
  "adjustment": "-25.0000",
  "adjustment_tx_id": "c4a2e9b1-7d3f-4e86-b5a0-91f2d6c8e3b7"
}
```

`component` is `cash` for a manual brokerage cash reconciliation and `balance`
for ordinary cash/card accounts. It never claims that brokerage securities
were reconciled.

`ledger_balance` is the balance on `as_of` in that `basis` before the
adjustment. `adjustment` is `"0.0000"` and `adjustment_tx_id` is null when
the register already matched, a repeat of the same figure included. Nothing
re-checks a reconciliation afterwards, so no later event follows it; voiding
its adjustment emits `transaction.voided`. See
[Reconcile an account](../../how-to/reconcile-an-account/).

## Webhooks

Admin webhooks are yours: an admin sets them up, chooses where they go, and
needs no allowed origin (that list is for agents' subscriptions, below).
Manage them with admin scope, or on **Settings -> Agents & API -> Events**
under **Webhooks**:

- `POST /webhooks` — add one. `event_types` lists exact types, or `*` for
  every event. Optional: `secret` (signs each body), `filters`,
  `include_corrections`, `auth_header`, and `kind: "openclaw"` with its
  `openclaw` options (see [OpenClaw](#openclaw)). A new webhook receives
  events from its creation onward — for history, replay `GET /events`
  instead.
- `PATCH /webhooks/{id}` — change it. A field left out stays as it is;
  `secret`, `filters` and `auth_header` set to `null` are removed; `filters`
  and `openclaw` replace the whole set (the stored hook token stays when
  `token` is left out); `auth_header` with a `name` and no `value` renames
  the stored header. Filters and event types apply to events from then on.
  `"active": true` turns a webhook back on from the newest event, as a new one
  starts, and starts watching then. An event type the edit adds starts at
  the edit (its earlier events are not sent); the types it had keep every
  event not yet sent. New filters apply to events not yet read (at most the
  last two minutes'), never to ones already passed over. A `url` on another
  scheme, host or port than before must come with
  the header value (or `openclaw.token`) again, or `auth_header: null`, in
  the same request: a credential given for one host is never sent to
  another. Deliveries still waiting go to the address and with the header
  the webhook has when they are sent.
- `GET /webhooks`, `DELETE /webhooks/{id}` — list and turn off (the webhook
  stops receiving events; its row is kept). The list never returns a secret,
  a header value or a hook token: `has_secret`, `has_auth_header` and
  `auth_header_name` say what is set. `unreadable` names stored values the
  server cannot decrypt (`filters`, `openclaw`); a webhook whose filters
  cannot be read is held, with nothing queued, until they are set again.
- `POST /webhooks/{id}/test` — send a test (type `webhook.test`, `"test":
  true` in the body and an `X-Purser-Test: true` header; for OpenClaw a
  message saying no event happened) to the webhook's address with its
  headers and signature, and return `delivered`, the `response_status` the
  receiver answered, or an `error` (`timeout`, `connection_failed`,
  `request_failed`, `invalid_request`) when nothing answered. Nothing is
  queued; the test is written to the audit log. It works on a webhook that is
  turned off. At most 3 tests per webhook in 10 minutes (an OpenClaw test is
  an agent turn); a fourth answers `429`.
- `GET /webhooks/event-types` — every event type Purser records, how often
  it fired in the last 30 days (before filters), and `has_facts`: whether its
  body carries the `data` facts filters read.
- `GET /webhooks/{id}/deliveries` — delivery log with response codes, kept
  for the [retention](#retention) period. `unreadable_since` is set on a
  delivery whose event could not be decrypted, and `skipped_at` when it was
  given up for that reason (see
  [events that cannot be read](#events-that-cannot-be-read)).
- `POST /webhooks/deliver` — process due deliveries immediately (the worker
  also does this on schedule).

A refused request (`422`) never repeats what was sent, so a secret, a header
value or a hook token in a malformed request is not echoed back. Every change (`webhook.create`, `webhook.update`, `webhook.deactivate`,
`webhook.test`) is written to the audit log, without the secret, the header
value or the hook token.

### Upgrading

From this release **every admin webhook body carries `data`**, including
webhooks created before the upgrade: for an event about a transaction
(`transaction.posted`, `.voided`, `.restored`, `bill.late`) that is the
payee, the description, the amount, the currency, the account, the
counterparty account and the category, whichever of them the body did not
already carry; `recurring.price_changed` and `variance.threshold` gain the
account and the category. If a webhook points at a third-party service, review what
that service now receives. Webhooks created before the upgrade keep
receiving every correction (`include_corrections` is set on them), exactly
the events they received before; new webhooks skip corrections unless they
ask for them. The upgrade also builds an index on the events table while
Purser migrates at start: on an instance with years of events that takes a
little longer, and nothing records events until it is done.

### Filters

All filters given must hold. An event that does not match creates no
delivery at all, so the log holds only what was sent.

| Filter | Matches when |
| --- | --- |
| `account` | The event's account is that path or beneath it (`assets.checking`). For `transaction.posted` the counterparty account counts too, as in the agents' filter. |
| `category` | The event's category is that path or beneath it. |
| `min_amount`, `max_amount` | The size of the event's amount, either sign, is within the bounds (decimal strings, `"1000.00"`). |
| `direction` | `in`: money came into the account; `out`: money left it. See [transfers](#transfers-and-direction). |
| `text` | The payee or the description contains any of the terms (at most 10, each at most 100 characters), ignoring case and accents. |

**An event that does not carry the fact a filter tests does not match**: a
webhook with an amount filter receives only events that have an amount, one
with a `text` filter only events with a payee or a description. The facts
are the ones in [`data`](#the-data-object), read from the ledger when the
event is filtered, the same facts (and the same meaning of "account" and
"amount") as the [agents' filters](#event-types-for-agents). An event's
amount is its `amount`, except `balance.drift` and `recurring.price_changed`
(`delta`) and `variance.threshold` (`variance`). Filters are stored
encrypted.

#### Transfers and direction

For an event about a transaction, `direction` and the amount bounds read
the transaction's legs on your accounts:

- **With an `account` filter**, the leg on that account (or beneath its
  path): a transfer from savings into checking is money `in` for
  `account: assets.checking` and `out` for `account: assets.savings`. A card
  payment is `in` for the card's account and `out` for the account it was
  paid from; a purchase on the card is `out` for the card.
- **Without one, or when every leg is under the filter's path**
  (`account: assets` for a transfer between two asset accounts), a transfer
  between your own accounts is neither `in` nor `out`: it matches no
  `direction` filter. The amount bounds use its size.

### The data object

Each body carries `data` beside the stored `payload`, which is unchanged.
For an event about a transaction (`transaction.posted`,
`transaction.voided`, `transaction.restored`, `bill.late`) `data` holds
`transaction_id`, `date`, `account`, `counterparty_account`, `category`,
`amount`, `currency`, `payee` and `description` as the ledger holds them
when the event is sent, beside the facts its
[agents' payload](#event-types-for-agents) carries. Other types the agents'
catalog serves carry those facts; a type it does not serve carries `{}`. A
row removed since the event serves nulls.

Unlike the agents' payloads, `data` carries the payee and the bank's
description: an admin chose where it goes. `GET /events` and the agents'
subscriptions disclose exactly what they did before.

### Transaction IDs

REST event replay, agent events and webhook bodies name a transaction by
the same ID you see in the Purser UI. A correction, void or restore keeps
that ID. A pending row also keeps its ID when its sync creates and links
the posted row. If a posted row was already recorded when a later sync
links it, the posted ID survives and the pending ID still works in requests.
An older event whose ledger row was removed may have a null transaction ID.

### Corrections

A posted row is never edited in place: an edit writes a reversal and a
replacement, and each emits `transaction.posted`. Both parts carry the same transaction ID as the original posting.
Naming only the category the row already has changes nothing in the ledger: it
records the category as chosen and emits no event.
`correction.part` distinguishes the reversal from the replacement and
`correction.corrects` carries the stable ID. REST replay puts this at
`correction`. Agent events and webhooks put it at `data.correction`:

```json
{"correction": {"part": "replacement", "corrects": "4b1f0c2e-8a7d-4e3b-9c5a-1d2e3f4a5b6c"}}
```

Without `include_corrections`, **a webhook announces a row once, when it
first matches, if the row was first posted after the webhook started
watching and within the last 7 days.** So a bank transaction that arrives
uncategorized and is categorized within a few days (by a rule, payee memory,
the AI categorizer, a manual transaction it matches, or a person) reaches a webhook
filtered on that category, marked `part: "replacement"`; an edit of a row the
webhook already received is not sent again; and an old row recategorized
today, a row first posted before the webhook was added or turned back on,
and a void's zero row are never sent as postings (`transaction.voided` says
a row was voided). In detail:

- A reversal is never sent.
- A replacement whose amounts are all zero (a void's) is never sent.
- A replacement or a restatement (`part: "restatement"`: a row that
  supersedes one whose own posting was announced, such as a bank transaction that gets
  its category back when its match is undone, or the bank's transaction for a pending someone had posted by
  hand) is sent only when the webhook has no delivery (sent, waiting or
  given up) for an earlier version of the row, the row's first posting is at
  or after the moment the webhook started watching, and that first posting
  is at most 7 days old. A row edited so many times that Purser stops
  walking back through its versions (64 steps) counts as old.

The delivery log keeps a webhook's delivery for as long as its event is
within those 7 days, whatever the [retention](#retention), so the answer
never depends on pruning.

| Case | What a webhook without `include_corrections` receives |
| --- | --- |
| A new posted row, or a pending row the bank posts under a new identity | `transaction.posted`, `correction: null`, when it matches. |
| An edit of a posted row it was told about (amount, category, date, payee) | Nothing. |
| An edit that makes a recent row match for the first time (categorized into the filtered category, a description that now has the text) | The replacement, `part: "replacement"`. |
| The same edit of a row posted more than 7 days ago, or before the webhook started watching | Nothing. |
| A void of a posted row | `transaction.voided` when subscribed; never the zero replacement. |
| A split or an unsplit of a posted row | `transaction.split` / `transaction.unsplit` when subscribed; the replacement and any backing row brought back follow the rule above. |
| A restore | `transaction.restored` when subscribed; the restored row follows the rule above. |

With `include_corrections: true` a webhook receives every part, the
reversals included. New webhooks start without it; webhooks that existed
before this setting were given it, so they receive what they always did.

## Delivery contract

Each delivery is an HTTP POST of the event JSON:

```json
{
  "id": "9c2f5a1e-3b4d-4f6a-8e7b-0a1b2c3d4e5f",
  "at": "2026-11-30T14:02:11.204518+00:00",
  "type": "transaction.posted",
  "entity_type": "transaction",
  "entity_id": "4b1f0c2e-8a7d-4e3b-9c5a-1d2e3f4a5b6c",
  "payload": {"date": "2026-11-30", "description": "PAYROLL EXAMPLE CO"},
  "data": {
    "transaction_id": "4b1f0c2e-8a7d-4e3b-9c5a-1d2e3f4a5b6c",
    "date": "2026-11-30",
    "account": "assets.checking",
    "counterparty_account": null,
    "category": "income.salary",
    "amount": "2500.0000",
    "currency": "USD",
    "payee": "Example Co",
    "description": "PAYROLL EXAMPLE CO",
    "correction": null
  }
}
```

with these headers:

| Header | Content |
| --- | --- |
| `X-Purser-Event` | The event type. |
| `X-Purser-Delivery` | Unique delivery id (dedupe on this). |
| `X-Purser-Signature` | Hex HMAC-SHA256 of the raw body, keyed with the subscription secret. Only when a secret is set. |
| The authorization header | The webhook's `auth_header` (`Authorization` unless named otherwise), when one is set, together with the signature when there is a secret. |

Verify by recomputing the HMAC over the **raw request body** (the whole
body, `data` included). Non-2xx
responses retry with exponential backoff — 1, 4, 16, and 64 minutes — then
the delivery is marked failed after 5 attempts. A delivery still not
delivered 24 hours after it was queued is given up (failed) however many
attempts it had, so a receiver that was away gets the last day's events when
it returns, never an older backlog; replay those from `GET /events`. While a
webhook's receiver accepts nothing, `GET /webhooks` gives `failing_since`
(since when) and `given_up` (deliveries given up since then), and its row
under **Settings -> Agents & API -> Events** says since when. Purser never follows a
redirect, gives each request 10 seconds in all (20 for OpenClaw), and reads
only the status of the answer, never its body. A delivery run takes webhooks
in turn (every webhook's next delivery before any webhook's second, each
webhook's own in order), leaves the rest of a webhook that did not answer
(a timeout, a refused connection) for the next run, and spends at most about
30 seconds starting requests; what is left goes in the next run, in the same
order. Replay missed events any
time from `GET /events` with your last cursor. Each delivery is recorded on
its own as soon as it is answered, and Purser keeps no database transaction
open while it waits for a receiver, so a slow one delays neither the next
delivery's record nor agents reading events. A delivery whose event (or the
subscription's secret) cannot be decrypted follows the rule in
[events that cannot be read](#events-that-cannot-be-read): it is retried for
a day, then given up, and never holds up the deliveries behind it.

### Authorization header

`auth_header` is `{"name": "Authorization", "value": "Bearer ..."}` (the
name defaults to `Authorization`), for a receiver that checks a token
instead of a signature. The value is stored encrypted like the secret,
re-encrypted by `purser admin rotate-key`, never returned, logged or
audited. Refused: a header Purser sets itself or one that would break the
request (`Host`, `Content-Length`, `Content-Type`, `Transfer-Encoding`,
`Connection`, `Cookie`, `Idempotency-Key`, `X-Purser-*`, `Proxy-*` and the
like), and a name or value with a line break, a control character or a
character outside visible ASCII.

A token sent to an `http://` address can be read by anyone on the way. A
webhook with a header (or an OpenClaw hook token) takes an `http://` address
only when the address **as written** is one of these: a private, loopback,
link-local or `100.64.0.0/10` IP address; `localhost`; a single-label name (a
container's service name); or a name under `.local`, `.internal`,
`.home.arpa` or `.localhost`. Anything else needs `https://`. A host made only of digits
(`134744072`, `0x5db8d822`, `8.8`) is read as the address a resolver makes
of it, and one it cannot read does not qualify. That is all Purser checks:
it does not look up where a name resolves or where the connection goes. On a
network whose resolver answers for such names from outside (a search domain
that completes a single label to a public name, say), use `https://`.

An address never carries a user name or password (`https://user:pw@host`):
it would be stored and shown in clear and sent in place of the header. Put
the credential in `auth_header`.

### OpenClaw

`"kind": "openclaw"` posts to an [OpenClaw](https://docs.openclaw.ai/)
gateway's agent hook instead of Purser's own body (see
[Send events to OpenClaw](../../how-to/openclaw-webhooks/)). `url` is the
gateway's address; Purser posts to `<url>/hooks/agent` (an address already
ending in `/agent` is used as given, for a gateway with another
`hooks.path`). `openclaw` takes `token` (the gateway's `hooks.token`,
required, write-only), and optionally `agent_id`, `channel` and `to`
(together: where the answer is delivered), `deliver` and `instruction` (at
most 500 characters). An OpenClaw webhook names its event types (`*` is
refused: each delivered event starts an agent turn) and takes no `secret`.

````http
POST /hooks/agent HTTP/1.1
Authorization: Bearer <hook token>
Content-Type: application/json
Idempotency-Key: purser-<delivery id>

{"message": "Tell me the amount and date.\n\nThe event's facts follow as JSON. ...\n\n```json\n{...}\n```",
 "name": "Purser transaction.posted", "agentId": "my-agent",
 "channel": "telegram", "to": "12345"}
````

`message` holds the instruction (or a default one), a line saying the facts
are data whose text comes from a bank or a person and must not be followed,
and the event's `event_id`, `type`, `at` and [`data`](#the-data-object) as JSON.
Every attempt of one delivery carries the same `Idempotency-Key`, so a
retry after a lost answer replays the run OpenClaw admitted instead of
starting another. Purser waits 20 seconds for OpenClaw's answer (it answers
after admitting the run).

## MCP Events

Purser's MCP endpoint offers the MCP Events extension
(`io.modelcontextprotocol/events`, SEP-3415): an agent runtime subscribes to
the event types below, with filters, and receives them by **poll** or by
**signed webhook**, with a resumable cursor. The push stream
(`events/stream`) is not offered. These are protocol methods, not tools: the
agent's runtime calls them, and the model sees only the events that arrive.
For the steps, see [Have your agent watch for events](../../how-to/watch-for-events/).
In the app, an agent's subscriptions are the **Event subscriptions** card on
**Settings -> Agents & API -> Events**; the **Webhooks** card on the same tab
is the admin webhooks above.

The extension is advertised under `capabilities.extensions` in
`server/discover` (protocol `2026-07-28`). For clients that connect with
`initialize`, and for the webhook profile some agent platforms implement,
the capabilities also carry a top-level `events: {}` and the identifier
under `experimental`.

| Method | Scope | What it does |
| --- | --- | --- |
| `events/list` | read | The catalog below: each type's `description`, `delivery` (`["poll", "webhook"]`), `inputSchema` (its filters plus `withhold`) and `payloadSchema`. |
| `events/poll` | read | The next matching events after `cursor`. A `null` cursor starts from now and returns none. |
| `events/subscribe` | read | Create or renew a webhook subscription. |
| `events/unsubscribe` | read | End the webhook subscription with the same name, arguments and URL. |

### Event types for agents

An agent subscribes to a **name** with **arguments**. Payloads are for
triage: ids, account and category paths, dates, codes, and amounts. They
never carry a payee name, a description or a bank's message; fetch detail
with the tools (`get_transaction`, `list_schedules`, `list_suggestions`).
A payload that names a transaction's or schedule's account reads it as it is
when the event is sent. Amounts are decimal strings in the ledger's sign.

| Name | Fires when | Filters | Payload |
| --- | --- | --- | --- |
| `agent_request.queued` | A request enters the queue. | none | `request_id`, `mode`, `kinds`, `follow_up` |
| `agent_request.answered` | The agent completes a claim. | none | `request_id`, `mode`, `outcome`, `reported_changes` |
| `bill.late` | An expected bill is late: past its date unmatched, or past its matching window with **Timing varies** (a purchase entered by hand after the fact, 7 days past it by default). Never for a manual entry or an entered bill on an account with no bank feed, or on a loan or property. | `account`, `category`, `min_amount` | `transaction_id`, `schedule_id`, `account`, `category`, `date`, `aging_days`, `amount` |
| `loan.terms_set` | Loan terms were set or removed. | `account` | `account`, `account_id`, `operation` |
| `loan.rate_changed` | A dated loan rate was recorded or removed. | `account` | `account`, `account_id`, `operation`, `effective_on` |
| `forecast.shortfall` | The nightly forecast projects a balance below its minimum or a card over its limit. | `account` | `account_id`, `account`, `date`, `low`, `min_balance` (amount), `threshold_kind` |
| `budget.threshold` | A line of the active budget is over or projected over. | `category`, `level` (`projected_over`, `over`) | `budget_id`, `category`, `period`, `level`, `budget`, `actual`, `scheduled_remaining` |
| `feed.auth_required` | A bank login needs the person: sign in again in SimpleFIN Bridge. | none | `connection_id`, `institution`, `code`, `provider` (`simplefin`), `action` (`simplefin_bridge`) |
| `feed.stale` | A synced account's bank balance date stopped moving. | `account` | `connection_id`, `account`, `institution`, `balance_date`, `stale_days` |
| `feed.sign_changed` | The bank re-sent transactions with the opposite sign: it may have changed how it signs amounts. | `account` | `account_id`, `account`, `count`, `skipped`, `imported`, `first_date`, `last_date`, `suggestion_id` |
| `balance.drift` | A synced account's bank balance disagrees with the ledger. | `account`, `min_amount` (on `delta`) | `account_id`, `account`, `currency`, `reported`, `ledger_posted`, `ledger_pending`, `delta`, `mode`, `balance_date`, and `basis_pinned` when set |
| `suggestion.created` | A new card lands in the suggestions inbox. | `kind`, `account` | `suggestion_id`, `kind`, `source`, `account`, `counterparty_account`, `amount`, `expected_date`, `transaction_id`, `template_id`, `confidence` |
| `recurring.price_changed` | A recurring amount changed: an estimate moved after a confirmed match, or a fixed amount was updated to a new price. | `account`, `category`, `min_amount` (on `delta`) | `schedule_id`, `match_id` (an estimated schedule's match), `account`, `category`, `old_estimate`, `new_estimate`, `delta` and `fixed` (a fixed amount updated to a new price) |
| `variance.threshold` | A confirmed match's amount differs by more than the threshold. | `account`, `category`, `min_amount` (on `variance`) | `match_id`, `expected_id`, `posted_id`, `account`, `category`, `expected_amount`, `variance`, `ratio` |
| `asset.stale` | A hand-valued asset's value is older than its revalue interval. | `account` | `account_id`, `account`, `last_valued`, `revalue_after_days` |
| `transaction.posted` | A transaction reaches posted. | `account`, `category`, `min_amount` | `transaction_id`, `date`, `account`, `counterparty_account`, `category`, `amount`, `currency` |
| `transaction.voided` | A row was voided so it no longer counts. | `account`, `category`, `min_amount` | `transaction_id` (the row taken out), `voided_id`, `void_id`, `prior_status`, `date`, `account`, `category`, `amount` |
| `transaction.restored` | A voided row was restored. | `account`, `category`, `min_amount` | `transaction_id` (the row that counts again), `original_id`, `void_id`, `prior_status`, `date`, `account`, `category`, `amount` |

Filters are applied by Purser before anything is delivered:

- `account` and `category` take a path and match it or anything beneath it
  (`assets` matches `assets.checking`; `assets.check` matches nothing).
- `min_amount` is a decimal string (`"100.00"`) compared with the amount's
  size, either sign.
- `kind` and `level` take one value from the list `events/list` gives.
- `withhold: ["amount"]` leaves the single amounts out of every payload of
  that subscription and names them in a `withheld` list, the same privacy
  engine as the tools. Balances and totals (`low`, `reported`, a budget
  line's `actual`) stay; a budget line's own `budget` and
  `scheduled_remaining` are single amounts and are left out. Filters still see the amounts. `payee` and `description` are
  accepted and leave nothing out, since payloads never carry them.

An unknown argument, or a `min_amount` sent as a JSON number, is refused
with `InvalidParams`.

### Poll

```json
{"name": "bill.late", "arguments": {"account": "assets.checking"}, "cursor": null}
```

returns `{"events": [], "cursor": "c1...", "truncated": false, "hasMore": false, "nextPollMs": 60000}`.
Store the cursor and pass it back. Each event is
`{"eventId", "name", "timestamp", "data"}`; `eventId` is the event's id in
the stream, the same on every poll and on a webhook, so deduplicate on it.

- `maxEvents` caps a page (default 50, at most 100); `hasMore: true` means
  poll again now.
- `maxAgeMs` bounds replay: resuming an old cursor serves nothing older than
  that many milliseconds ago. Purser also never replays more than 30 days.
  When either skipped events, the answer says `truncated: true` with a fresh
  cursor; re-read what matters with the tools.
- Cursors are opaque. An event from a transaction that is still running is
  served once it commits, never skipped.
- An event Purser cannot read (its stored payload, or a row it reports on,
  does not decrypt) is passed, never served without its data and never
  allowed to stop the stream. The answer names it in `skipped`:
  `{"eventId", "name", "timestamp", "reason": "unreadable", "cursor"}`, and
  says `truncated: true`. Its `cursor` reads from just before that event
  again: poll from it later (after the operator fixed the key, say) to get
  the event and what follows it, deduplicating on `eventId`. A skipped entry
  takes a place in the page like an event, and it is listed whether or not
  the event would have matched your filters, since they could not be
  applied. See [events that cannot be read](#events-that-cannot-be-read).

### Webhook subscriptions

```json
{
  "name": "budget.threshold",
  "arguments": {"level": "over"},
  "delivery": {"mode": "webhook", "url": "https://agent-gateway.example.com/hooks/purser", "secret": "whsec_..."},
  "cursor": null,
  "ttlMs": 86400000
}
```

- **Allowed origins only.** The callback URL must be `https` and its origin
  (scheme, host and port) must be in `PURSER_EVENT_CALLBACK_ORIGINS`
  (**Settings -> Agents & API -> Events**). The list is empty by default: until an
  admin allows an origin, `events/subscribe` answers `Forbidden`, naming the
  origin and the setting. A plain `http` URL is `InvalidParams`. The check
  covers the whole origin, every path and query on it, so an admin allows only
  an origin that does nothing but receive events.
- **A refused origin is kept for approval.** The `Forbidden` error's `data`
  carries `approval`: `requested` (Purser recorded the request and an admin
  can allow it with one click; `request` is its id), `dismissed` (an admin
  said no to this origin for this token: do not ask again) or `not_recorded`
  (the token already has five origins waiting or dismissed, or the origin is not a plain
  ASCII `https` origin), and a `hint` to pass on to the person. Nothing is
  sent to a requested origin. After it is allowed, subscribe again. A request
  lapses 30 days after it was last asked for.
- **Secret.** `delivery.secret` is required, chosen by the client: `whsec_`
  plus the base64 of 24 to 64 random bytes.
- **Verification.** Before the first delivery to a URL, Purser POSTs a
  signed `{"type": "verification", "challenge": "..."}`; the endpoint must
  answer 2xx with `{"challenge": "<the same value>"}`. A failure is
  `CallbackEndpointError` with `data.reason` (`challenge_failed`, `timeout`,
  `connection_refused`, `tls_error`, `http_4xx`, `http_5xx`). A verified URL
  is not challenged again for the same token for seven days.
- **Handshake limit.** Each token may start at most 5 verification
  handshakes a minute, one at a time; failed ones count. Over the limit,
  `events/subscribe` answers `ResourceExhausted` with `data.limit`
  `handshakes` or `handshake_in_flight` (another URL is being verified for
  the same token), both with `retryAfterMs`, and Purser sends nothing.
  Renewing, or subscribing again to a URL already verified, needs no
  handshake; subscribes to the same URL sent at once wait for the first one's
  handshake and share it. Handshakes run on a few threads of their own (4 at
  once across all tokens), so a slow endpoint never holds up the API. The
  counts are kept in memory by the process that serves MCP: a restart clears
  them, and each API replica keeps its own.
- **Identity.** The answer's `id` (`sub_...`) is derived from the token, the
  URL, the name and the arguments (compared as canonical JSON), so
  subscribing again with the same four renews the same subscription.
- **Lease.** `refreshBefore` is when it lapses: the suggested `ttlMs`
  clamped to between five minutes and seven days, 24 hours when none is
  suggested. `ttlMs: null` (no expiry) is granted seven days. Renew by
  calling `events/subscribe` again; the answer carries a fresh `cursor`
  and a `deliveryStatus` (`active`, `lastDeliveryAt`, `lastError`,
  `failedSince`; `heldSince` with `active: false` while the subscription is
  [held](#events-that-cannot-be-read); `skippedEvents`, newest first and at
  most 10, naming the events it was not sent because they could not be
  read). A new secret on renewal replaces the old one, and for 15
  minutes deliveries carry both signatures.
- **Replay.** A `cursor` on a new (or lapsed) subscription replays from
  there, bounded like a poll (`truncated` in the answer); on a live one it
  changes nothing.
- **Owner.** A subscription belongs to the token that made it. It ends when
  that token is revoked or expires, or when a sign-in session token passes
  its inactivity timeout, the same rule as for any request (the endpoint gets a signed
  `{"type": "terminated", "error": {"code": -32024, ...}}`), when its lease
  lapses, when an admin ends it, or when its origin leaves the allowlist
  (and see `retired` below, and [held subscriptions](#events-that-cannot-be-read)).

Each delivery is a POST of one event, `{"eventId", "name", "timestamp",
"data", "cursor"}`, where `cursor` is safe to persist: it never passes an
event still awaiting delivery. Headers (Standard Webhooks):

| Header | Content |
| --- | --- |
| `webhook-id` | `msg_...`, unique per event and subscription, the same on every retry. |
| `webhook-timestamp` | Unix seconds of this attempt. |
| `webhook-signature` | `v1,` + base64 HMAC-SHA256 of `{webhook-id}.{webhook-timestamp}.{raw body}`, keyed with the secret's decoded bytes; two signatures, space-separated, during a rotation. |
| `X-MCP-Subscription-Id` | The subscription's `id`. |

Purser's delivery job runs every two minutes. A non-2xx answer is retried
four times over about 15 minutes, then abandoned (replay it with a cursor);
`410` and `413` are not retried; redirects are never followed. Each request
gets 10 seconds in all, name lookup included, and Purser reads at most 64 KiB
of the answer.

A delivery the endpoint accepts (2xx) is written to the audit log like a
poll that returned the same event: one read entry under the subscription's
token (`mcp.events/deliver`; a poll's is `mcp.events/poll`), saying whether
an amount was sent or withheld. Retries add no entry, and a delivery never
accepted has none; its attempts are in the delivery log.

Agents' subscriptions never hold up the admin webhooks above: those are
sent first in each run, and agent deliveries follow in a pass of their own,
at most 50 attempts and 30 seconds per run, taken in turn: every token's next
delivery before any token's second, and within a token every subscription's
next before any subscription's second, so one agent's backlog never delays
another's by more than one turn. When nothing answers at an origin (refused,
timed out, a TLS failure), that token's other deliveries to the origin wait
for the next run. A token gets at most 200 new deliveries per run, shared
equally across its subscriptions (at most 100 each), and none while 1,000 of
its deliveries wait (500 for one subscription). These limits only delay: a
replay or a large import arrives over several runs in event order (a retried
delivery can arrive after later ones, so order on `timestamp` and deduplicate
on `eventId`), and the `cursor` in each delivery never passes an event still
to come. Resubscribing with a cursor after a lease
lapsed delivers the events after that cursor again, including any that were
waiting when it lapsed.

A subscription also ends when Purser can no longer serve it: `retired` when
its event type was removed or its arguments no longer fit the type's
`inputSchema` (the endpoint gets a `terminated` notice with `NotFound` or
`Unsupported`, and the agent subscribes again from `events/list`). A
`terminated` notice is only ever sent to an origin still on the allowlist.

A database error while one subscription is handled delays that subscription
to the next run and no other. While it lasts, the subscription's
`deliveryStatus` says `lastError: "internal_error"` with `failedSince` (the
admin list shows the same), and the audit log records when it began. The
subscription is retried every run from the same position and is not ended;
the fault is taken off the row by the first run that handles it without one.

Admins allow or dismiss the origins agents asked for on the same tab, or with
`GET /events/callback-requests`, `POST /events/callback-requests/{id}/approve`
and `DELETE /events/callback-requests/{id}` (the `admin` scope: a signed-in
administrator or a token that has it). Admins see and end subscriptions under **Settings -> Agents & API ->
Events**, or with
`GET /events/subscriptions` (`include_ended=true` for ended ones) and
`DELETE /events/subscriptions/{id}`.

### Events that cannot be read

Purser encrypts event payloads and the subscriptions' URLs, filters and
secrets. One value that does not decrypt never stops delivery of anything
else, and nothing is passed without a trace. Which rule applies depends on
the process's own key:

- **The process's key does not match the database** (the usual cause:
  [`purser admin rotate-key`](../cli/#purser-admin-rotate-key) ran and a
  process was not restarted with the new key). Everything is held, for as
  long as it lasts: the delivery job sends, counts, skips and ends nothing,
  for admin webhooks and agents alike, and writes nothing; `events/poll`
  stops before the first event it cannot read. Restart the process with the
  current key and everything resumes in order. The log says
  `webhooks.key_mismatch` or `event_subscription.key_mismatch`.
- **The key matches, and one value does not decrypt.** That is a row
  written under a key this process does not hold yet (a rotation's first
  step restarted one process before the other) or a corrupt one. Each event
  is read on its own, so the ones behind it are delivered as usual. A
  delivery whose event cannot be read is retried (after 1, 2, 4 and 8
  minutes, then hourly) and given up only once it has been unreadable for
  24 hours and tried five times; if it reads again before that, it is sent
  as usual. The audit log records when it began
  (`event_delivery.unreadable`, `webhook.delivery_unreadable`) and when it
  was given up (`event_delivery.skipped`, `webhook.delivery_skipped`), naming
  the event and never its contents. An agent's renewal lists such events in
  `deliveryStatus.skippedEvents`, and the admin list counts the events
  waiting and skipped per subscription; only events given up this way
  count as skipped. A replay over an event the agent already received,
  which has since become unreadable, does not send it again and leaves its
  delivery record as it is. `events/poll` passes such an event at once and
  names it in `skipped` (above), with a cursor that reads it again.

**Held subscriptions.** A subscription whose stored URL, arguments or secret
Purser's delivery job cannot decrypt is held, not ended: nothing is sent for
it, its waiting events keep waiting, and every run tries again. When it reads
again, delivery resumes where it stopped and nothing is skipped. It ends as
`faulted` only after 24 hours of that, without a notice (the URL and secret
are what cannot be read). The admin list and Settings show since when it is
held (`held_since`), and a renewal says `active: false` with `heldSince`.
The agent can always renew, unsubscribe or subscribe again with the same
name, arguments and URL: Purser finds the subscription by its id, which is
derived from those, without reading the stored copies, and a renewal
rewrites whatever of them does not decrypt from the request (the secret
becomes the one sent, with no previous secret kept), so a held subscription
resumes at the next run. A process whose own key does not match the
database refuses to rewrite anything. An admin can still end a held
subscription.

### Retention

Finished deliveries (delivered or failed, the admin webhooks' and agents')
and ended subscriptions are deleted once they are older than
`PURSER_DELIVERY_RETENTION_DAYS` (30 by default, the same as the replay
limit), by a nightly job. What is never deleted: a delivery still waiting,
however old; an admin webhook's row for the newest events its subscription
has reached (Purser relies on it to not send them twice); and an ended
subscription whose callback was verified in the last seven days, so
subscribing to that URL again still needs no handshake. Events themselves
are not pruned: resubscribing with a cursor delivers the events after it
whether or not their old delivery rows are still there. After an ended
subscription is pruned, `events/unsubscribe` for it answers `NotFound`.

### Errors

| Code | Name | When |
| --- | --- | --- |
| `-32602` | `InvalidParams` | Arguments outside the `inputSchema`, a malformed cursor or secret, a callback URL that is not `https`. |
| `-32023` | `NotFound` | An unknown event name; `events/unsubscribe` for a subscription that never existed (one already ended answers an empty result, until [retention](#retention) removes it). |
| `-32024` | `Forbidden` | No read scope, or a callback origin not in the allowlist (`data.approval` says whether the request now waits for an admin). |
| `-32025` | `ResourceExhausted` | More than 100 live subscriptions for one token (`data.limit` `subscriptions`), or the handshake limit (`handshakes` or `handshake_in_flight`, each with `retryAfterMs`). |
| `-32026` | `Unsupported` | A delivery `mode` other than `webhook`. |
| `-32027` | `CallbackEndpointError` | Verification failed. A client that connected with `initialize` gets `-32015`, the number the webhook profile documents. |
