---
title: Events and webhooks
description: The durable event stream, every event type, HMAC-signed webhook delivery, and the MCP Events extension agents subscribe through.
---

Every notable state change appends a row to a durable `events` stream in the
same transaction as the change itself. Consume it three ways: poll
`GET /events` (read scope, cursor-paginated — the same stream the `whats_new`
MCP tool digests), register admin webhooks, or let an agent subscribe through
the [MCP Events extension](#mcp-events) (poll or signed webhooks, with
filters).

## Event types

| Type | Fires when |
| --- | --- |
| `account.balance_adjusted` | After a sync, Purser put a brokerage account's cash in step with the balance its broker reported, less the holdings from the same sync ([Mark brokerage buys and sells](../../how-to/brokerage-trades/#keep-the-accounts-cash-in-step-with-the-broker)). Once per account and sync. Payload: `account_id`, `path`, `currency`, `as_of` (the broker's balance date, the entry's date), `amount` (signed, ledger sign), `transaction_id`, `reported`, `holdings_value`, `postings_before` and `raw_fetch_id`. |
| `account.starting_balance_set` | An account's starting balance from the bank was set, changed or removed ([Start an account from the bank's balance](../../how-to/starting-balance/)). `reason` is `set`, `older_history` (rows arrived dated before the account's first feed transaction, and the entry gave way by their sum), `basis` (the bank's pending basis was learned) or `removed`; the payload carries `amount`, `previous_amount`, `date`, `basis`, `bank_balance` and `transaction_id`. |
| `account.closed` | An account is closed: its leftover balance posted (to an adjustment category, or for a hand-valued asset as its last change in value against `equity.revaluation`) and its feed unmapped. |
| `account.deleted` | A duplicate account is hard-deleted via the guarded CLI. |
| `account.feed_rows_purged` | An account's feed-origin rows are hard-deleted via the guarded `purge-feed-rows` CLI. |
| `account.moved` | An account moves to a new path (`PATCH /accounts/{id}` with `path`). The payload carries the new `path`, the `from_path`, and `accounts_moved` — the account plus every account beneath it. |
| `account.reconciled` | An account is reconciled to a statement balance (adjustment posted when needed, claim recorded). Payload below. |
| `account.reopened` | A closed account is reopened. |
| `account.retired_rows_purged` | Import rows with no source fetch are removed by creation batch via the guarded `purge-retired-rows` CLI; the payload names the `batches` and counts `transactions_voided` and `transactions_deleted`. |
| `balance.drift` | A synced account's feed-reported balance disagrees with the ledger (once per drift episode; cash and card accounts, plus a brokerage account whose holdings are entered in Purser and whose feed balance an admin marked as its cash); the payload's `mode` names the basis the delta is measured on, `posted_only` or `pending_inclusive`, and `basis_pinned: true` appears only when that basis is the account's admin-set pin rather than learned. |
| `budget.threshold` | A line of the **active** budget goes over, or is projected to (the daily check at 07:25 UTC; reading a budget's status never emits it). Expense lines only, sub-allocations included, judged as the budget's status judges them: a line counts spending only from when it has a target, and a yearly line inside a monthly one is judged on its own, so it never pushes the monthly line over. An income line that receives more than planned does not fire. Once per category, period and level: `level` is `projected_over` (spent so far plus the scheduled bills still to come exceeds the budget) or `over` (spent so far exceeds it), so a line that is projected over and later goes over fires twice, and making another budget active does not repeat a category already reported for that period and level. `period` is the line's own: `2026-11` for a monthly line, `2026` for a yearly one. For a week into a new month the previous month is checked again, so rows that post a few days late still count. Payload: `budget_id`, `category` (the path), `period`, `level`, and `budget`, `actual` and `scheduled_remaining` as decimal strings (`scheduled_remaining` is `"0.00"` for a month that has ended), for example `{"budget_id": "3f2a9c1e-7b4d-4e8a-9c0f-1d2e3f4a5b6c", "category": "expenses.dining", "period": "2026-11", "level": "over", "budget": "300.00", "actual": "342.18", "scheduled_remaining": "0.00"}`. `whats_new` lists them in `budget`: a count and up to three lines, largest overage first. |
| `bill.late` | An expected transaction (a schedule instance, a manual bill, or an uncleared imported row) passes its date unmatched. |
| `feed.account_failed` | A mapped SimpleFIN account reports an account-level error (`act.failed`, `act.missingdata`) on two syncs in a row. Once per episode: the payload carries `account` (the path), `institution`, `code` and `message`. Usually clears on its own; `feed.recovered` follows the first clean sync. |
| `feed.auth_required` | A SimpleFIN bank login reports a connection-level error (`con.auth`: log in to that bank again in SimpleFIN Bridge). Once per episode, from the first sync that reports it: the payload carries `institution` (the login's name), `conn_id`, `code` and `message`. |
| `feed.recovered` | A feed problem clears. The payload's `kind` says which: `auth` (with `institution`, `conn_id`), `account_failed` (with `account`, `institution`) or `stale` (with `account`, `institution`, the new `balance_date` and `stale_since`, the frozen date). |
| `feed.stale` | A mapped SimpleFIN account's bank balance date is more than `feed_stale_days` (default 4) days old: the bank has stopped updating, often because its login needs attention. Once per account and frozen date, so a bank that updates and freezes again fires again: the payload carries `account`, `institution`, `balance_date` and `stale_days` (its age). |
| `forecast.shortfall` | The nightly forecast scan (07:15 UTC) projects an account that has a floor (`min_balance`) below that floor within the next 30 days. Accounts without a floor are not scanned, even when projected below zero, and a `forecast_balance` call never emits it. The floor is set at creation or later through `PATCH /accounts/{id}`, MCP `update_account` or the app (write scope); the next scan uses the change, and clearing it stops the event. Once per account and first shortfall date: the payload carries `account` (the path), `date` (the first day below the floor), `low` (the 30-day projected minimum) and `min_balance`. |
| `match.proposed` | The matcher proposes an expected-vs-imported pair. |
| `match.confirmed` | A match is confirmed. |
| `pending.vanished` | A pending imported transaction disappears from the feed with no posted successor (none of the same amount on its account within 7 days), and is voided. `whats_new` counts these. |
| `position.updated` | A position entered in Purser changes: opened, renamed, an event recorded or reversed, closed, or reopened, or one of its lots voided or its basis corrected. The payload names the `account` path, `position_id`, `symbol` and `change` (`opened`, `renamed`, `recorded`, `reversed`, `closed`, `reopened`, `lot_voided`, `lot_basis`); a rename adds the new `name` (null when cleared), a recorded or reversed event adds `kind`, `occurred_on` and `quantity_held` (today's share count), a recorded trade that moved cash adds its cash row's `cash_transaction_id`, and a lot change adds `lot_id`. |
| `holdings.captured` | A lot or award capture is applied ([Track tax lots and equity awards](../../how-to/lots-and-awards/)). The payload carries `account` (the path), `kind` (`lots` or `awards`), `as_of`, `completeness`, `changes` (counts by kind), `repeat` (the same holdings as the previous capture: freshness only) and, for lots, `symbols` and `skipped_symbols`. An exact retry of an applied capture emits nothing. Never a lot or grant reference. |
| `award.updated` | An equity award changes: a vest recorded (`change` `vested`, with `vest_date`, `net_quantity` and `linked`), a vest forfeited or set back to scheduled (`forfeited`, `scheduled`), or its units corrected (`updated`). The payload carries `award_id` and `symbol`, never the grant reference. |
| `price.fetch_failed` | The price fetch (daily, or an admin's fetch-now) could not get or store some of a symbol's closes: the provider refused or failed a request, the store failed, or the answer carried closes out of range, which are dropped. Once per symbol per day for a failed request, and once more that day when closes were dropped, however often the fetch runs; the payload carries `provider`, `symbol`, `status` (the HTTP status, `200` for dropped closes, or null for a transport or store failure) and `reason` (a fixed phrase such as `refused` or `2 close(s) out of range dropped`, or an exception's class name). Never the API key or a provider message. |
| `price.stale` | A symbol held by a position entered in Purser has a newest close older than the staleness threshold, or no close at all. Once per symbol per stale close: the payload's `price_as_of` (null when there is none) and `stale_days`; a fresher close ends it, and a later stale close fires again. |
| `holding.unpriced` | A brokerage feed reports a held fund with no value (0 or none: a plan-only fund no provider prices) and no recorded price values it. Once per account and symbol when it turns unpriced, re-armed once the position was priced: the payload carries `account` (the path), `symbol`, `quantity`, `as_of` (the date of the set it sits in) and `unpriceable`. `record_price` under the fund's ticker values it; when `unpriceable` is true the feed sent a description instead of a ticker, and no recorded price can value it. |
| `holding.period_open` | A brokerage account switched back to the feed still counts the holdings entered in Purser because no sync of it has arrived since, for longer than the price staleness threshold. Once per account and switch: the payload carries `account` (the path), `since` (the day of the switch) and `stale_days`. Check the connection, or the account's mapping. |
| `recurring.price_changed` | A recurring charge posts at a new amount: an estimated schedule's estimate moved, or (payload `fixed: true`, with the `suggestion_id` of its `price_change` card) a fixed-amount schedule's latest charges agree on a new price. The payload names `schedule_id`, `payee`, `old_estimate`, `new_estimate` and `delta`. |
| `suggestion.created` | A new suggestion lands in the inbox (detected pattern, agent proposal, new-liability scan, a manual transfer confirm proposing a `transfer_link` rule, a match proposal's card — emitted beside `match.proposed` — a transfer candidate's card, emitted beside `transfer.candidate`, or a `trade_rule` rule proposed by marking a row a securities trade); `dedup_key` is its fingerprint. The payload carries `kind` and `source`; a `transfer_link` one also names `account`, `counterparty_account` and `payee`, a `match` one `account`, `label`, `expected_date` and `posted_amount`, a `transfer_pair` one `account` (where the money left), `counterparty_account` (where it arrived) and `amount`, a `split` one the `transaction_id` and the `template_id` it copies, a `trade_rule` one `account`. A repeat confirm or re-detection refreshes the open suggestion and emits nothing, and so does a card re-opened because its match was proposed again or its pair is a candidate again. "Not a transfer" on a pair that had no card writes its suggestion rejected, and emits this event and `suggestion.decided`. |
| `suggestion.decided` | A suggestion is accepted, rejected or snoozed; the payload names the `kind`, the decision and, for accepts, what was created: `result_entity_type` `schedule` (active), `rule` (a `transfer_link` rule or a `trade_rule`'s securities-trade rule, still a draft until you activate it), `match`, or `transaction` (a transfer pair's merged transfer, or a split suggestion's split row). A match card decided in the register (confirm, reject, or marking the bill paid with that row) emits it too, and so does a transfer pair confirmed or marked "not a transfer" in the register; a card Purser withdraws emits nothing. |
| `sync.failed` | A SimpleFIN sync attempt fails. |
| `transaction.posted` | A transaction reaches `posted`. |
| `transaction.split` | A row is split, or a split's lines change (`PUT /transactions/{id}/split`, MCP `split_transaction`, an accepted `split` suggestion). The payload names the `transaction_id` (the split row; for a posted row the replacement), `replaces_id`, the `account` and `amount`, each line's `target` and `amount` with the bank rows that back it (`backing`: id and the status it had), and `restored_ids` — the rows that backed it before and came back. |
| `transaction.unsplit` | A split is removed: the payload names the `transaction_id` of the row now, `replaces_id`, its `category` and `restored_ids`, the bank rows that backed its account lines, back as they were. |
| `transaction.split_backing_posted` | A bank pending that backed a split's account line posted under a new identity, and its posted row took the pending's place in the split (so the money still counts once). The payload names the split (`transaction_id`), the pending (`from_id`) and the posted row (`to_id`). |
| `transfer.candidate` | An amount+window pair looks like a transfer but carries no signal (name, `transfer_link` rule or transfer schedule). Emitted once per pair (`dedup_key` = the pair key of the two posted rows as they were before any correction) by the matching pass that runs after each import and in the nightly job, when both sides are posted and the newer is at most 60 days old — the pairs that get an inbox card; reading `GET /matching/transfer-candidates` emits nothing. Once per pair of bank lines: a later correction of either row, or the posted row that replaces a pending one, does not emit it again. A pair rejected as not a transfer, or unlinked, emits nothing. |
| `transfer.auto_linked` | The deterministic auto-linker merges a pair: exact opposite amounts within the window, plus a signal — a name signal, a `transfer_link` rule declaring the pair (whose `window_days` may set that pair's window, and whose payee scope, when it has one, a leg's payee must match), or a transfer schedule's instance covering it. The payload's `signal` names the first that applies: `rule:<rule id>`, `name` or `schedule:<schedule id>`. |
| `transfer.converted` | A row became a transfer through the `[account]` sugar — your edit, a categorize rule or the categorize pass — without merging with another row: converted in place (a pending row) or replaced by a transfer (a posted row). The payload names the `transfer_id`, the `account` the row was on and the `counterparty_account`; `dedup_key` is the id of the account the row was on. An `[account]` edit that merges two rows or absorbs one emits `transfer.confirmed` or `transfer.absorbed` instead. |
| `transfer.confirmed` | A transfer pair is merged by an explicit confirm. A split loan payment's payload also carries `remainder` (the interest/fee amount) and `remainder_category`; those keys are absent on an ordinary transfer. |
| `transfer.absorbed` | A late-arriving counterpart is absorbed into an existing transfer. |
| `transfer.unlinked` | A transfer link is undone. |
| `valuation.recorded` | A loan valuation is recorded through `POST /accounts/{id}/valuations` or MCP `record_valuation`. A loan balance a sync records does not emit it. |
| `asset.stale` | A hand-valued asset's value is older than its `revalue_after_days` (the daily check at 07:20 UTC). Once per stale value: payload `account` (path), `last_valued` (null when never valued), `revalue_after_days`. `whats_new` lists such assets in `stale_assets` on every call until a value is recorded. |
| `asset.value_changed` | A hand-valued asset's value changed: a value change recorded or reversed, or a feed-reported balance applied. Payload: `account_id`, `path`, `as_of`, `amount` (signed), `transaction_id`, and `reference` or `reverses`. A value set by reconciling emits `account.reconciled` instead. |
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
adjustment. `adjustment` is `"0.0000"` and `adjustment_tx_id` is null for a
clean reconcile. A reconciliation that later goes out of balance emits no
event; reads report it. See [Reconcile an account](../../how-to/reconcile-an-account/).

## Webhooks

Manage subscriptions with admin scope:

- `POST /webhooks` — subscribe a URL to event types (`*` subscribes to every
  event; otherwise list exact types); an
  optional per-subscription secret is encrypted at rest. A new subscription
  receives events from its creation onward — for history, replay
  `GET /events` instead.
- `GET /webhooks`, `DELETE /webhooks/{id}` — list and deactivate (the
  subscription stops receiving events; its row is kept).
- `GET /webhooks/{id}/deliveries` — delivery log with response codes.
- `POST /webhooks/deliver` — process due deliveries immediately (the worker
  also does this on schedule).

## Delivery contract

Each delivery is an HTTP POST of the event JSON with:

| Header | Content |
| --- | --- |
| `X-Purser-Event` | The event type. |
| `X-Purser-Delivery` | Unique delivery id (dedupe on this). |
| `X-Purser-Signature` | Hex HMAC-SHA256 of the raw body, keyed with the subscription secret. Only when a secret is set. |

Verify by recomputing the HMAC over the **raw request body**. Non-2xx
responses retry with exponential backoff — 1, 4, 16, and 64 minutes — then
the delivery is marked failed after 5 attempts. Replay missed events any
time from `GET /events` with your last cursor.

## MCP Events

Purser's MCP endpoint offers the MCP Events extension
(`io.modelcontextprotocol/events`, SEP-3415): an agent runtime subscribes to
the event types below, with filters, and receives them by **poll** or by
**signed webhook**, with a resumable cursor. The push stream
(`events/stream`) is not offered. These are protocol methods, not tools: the
agent's runtime calls them, and the model sees only the events that arrive.
For the steps, see [Have your agent watch for events](../../how-to/watch-for-events/).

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
| `bill.late` | An expected bill passes its date unmatched. | `account`, `category`, `min_amount` | `transaction_id`, `schedule_id`, `account`, `category`, `date`, `aging_days`, `amount` |
| `forecast.shortfall` | The nightly forecast projects an account below its floor. | `account` | `account_id`, `account`, `date`, `low`, `min_balance` |
| `budget.threshold` | A line of the active budget is over or projected over. | `category`, `level` (`projected_over`, `over`) | `budget_id`, `category`, `period`, `level`, `budget`, `actual`, `scheduled_remaining` |
| `feed.auth_required` | A bank login needs the person to sign in again in SimpleFIN Bridge. | none | `connection_id`, `institution`, `code` |
| `feed.stale` | A synced account's bank balance date stopped moving. | `account` | `connection_id`, `account`, `institution`, `balance_date`, `stale_days` |
| `balance.drift` | A synced account's bank balance disagrees with the ledger. | `account`, `min_amount` (on `delta`) | `account_id`, `account`, `currency`, `reported`, `ledger_posted`, `ledger_pending`, `delta`, `mode`, `balance_date`, and `basis_pinned` when set |
| `suggestion.created` | A new card lands in the suggestions inbox. | `kind`, `account` | `suggestion_id`, `kind`, `source`, `account`, `counterparty_account`, `amount`, `expected_date`, `transaction_id`, `template_id`, `confidence` |
| `recurring.price_changed` | A recurring charge posts at a new amount. | `account`, `category`, `min_amount` (on `delta`) | `schedule_id`, `match_id` (an estimated schedule's match), `account`, `category`, `old_estimate`, `new_estimate`, `delta`, `fixed` and `suggestion_id` (a fixed amount's new price and its `price_change` card) |
| `variance.threshold` | A confirmed match's amount differs by more than the threshold. | `account`, `category`, `min_amount` (on `variance`) | `match_id`, `expected_id`, `posted_id`, `account`, `category`, `expected_amount`, `variance`, `ratio` |
| `asset.stale` | A hand-valued asset's value is older than its revalue interval. | `account` | `account_id`, `account`, `last_valued`, `revalue_after_days` |
| `transaction.posted` | A transaction reaches posted. | `account`, `category`, `min_amount` | `transaction_id`, `date`, `account`, `counterparty_account`, `category`, `amount`, `currency` |

Filters are applied by Purser before anything is delivered:

- `account` and `category` take a path and match it or anything beneath it
  (`assets` matches `assets.checking`; `assets.check` matches nothing).
- `min_amount` is a decimal string (`"100.00"`) compared with the amount's
  size, either sign.
- `kind` and `level` take one value from the list `events/list` gives.
- `withhold: ["amount"]` leaves the single amounts out of every payload of
  that subscription and names them in a `withheld` list, the same privacy
  engine as the tools. Balances and totals (`low`, `budget`, `reported`)
  stay. Filters still see the amounts. `payee` and `description` are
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
  (**Settings -> Agents & API**). The list is empty by default: until an
  admin names an origin, `events/subscribe` answers `Forbidden`, naming the
  origin and the setting. A plain `http` URL is `InvalidParams`. The check
  covers the whole origin, every path and query on it, so an admin lists only
  an origin that does nothing but receive events.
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
  `failedSince`). A new secret on renewal replaces the old one, and for 15
  minutes deliveries carry both signatures.
- **Replay.** A `cursor` on a new (or lapsed) subscription replays from
  there, bounded like a poll (`truncated` in the answer); on a live one it
  changes nothing.
- **Owner.** A subscription belongs to the token that made it. It ends when
  that token is revoked or expires, or when a sign-in session token passes
  its inactivity timeout, the same rule as for any request (the endpoint gets a signed
  `{"type": "terminated", "error": {"code": -32024, ...}}`), when its lease
  lapses, when an admin ends it, or when its origin leaves the allowlist
  (and see `retired` and `faulted` below).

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
gets 10 seconds in all, and Purser reads at most 64 KiB of the answer.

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
`Unsupported`, and the agent subscribes again from `events/list`), and
`faulted` when its stored row cannot be read. A `terminated` notice is only
ever sent to an origin still on the allowlist.

Admins see and end subscriptions under **Settings -> Agents & API**, or with
`GET /events/subscriptions` (`include_ended=true` for ended ones) and
`DELETE /events/subscriptions/{id}`.

### Errors

| Code | Name | When |
| --- | --- | --- |
| `-32602` | `InvalidParams` | Arguments outside the `inputSchema`, a malformed cursor or secret, a callback URL that is not `https`. |
| `-32023` | `NotFound` | An unknown event name; `events/unsubscribe` for a subscription that never existed (one already ended answers an empty result). |
| `-32024` | `Forbidden` | No read scope, or a callback origin not in the allowlist. |
| `-32025` | `ResourceExhausted` | More than 100 live subscriptions for one token (`data.limit` `subscriptions`), or the handshake limit (`handshakes` or `handshake_in_flight`, each with `retryAfterMs`). |
| `-32026` | `Unsupported` | A delivery `mode` other than `webhook`. |
| `-32027` | `CallbackEndpointError` | Verification failed. A client that connected with `initialize` gets `-32015`, the number the webhook profile documents. |
