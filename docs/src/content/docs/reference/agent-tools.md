---
title: Agent tool conventions
description: How agents use amounts, paths and series, and what the hints in an approval prompt mean.
---

## Operating conventions

- Aggregate questions (spending, net worth, forecasts, unmatched) each have a
  dedicated tool — never page transactions and sum them in-context.
- Amounts are decimal strings. Negative means money out of the account.
  `spending_summary` totals are positive-for-spend.
- Accounts and categories accept a UUID or an ltree path like
  `expenses.dining.coffee`: dot-separated labels of letters, digits, `_`
  and `-`. A malformed path comes back as an error naming the bad segment.
- Bill emails: parse them agent-side and call `create_schedule` or
  `create_transaction` — Purser never parses email server-side.
- `trigger_sync` when the user asks for fresh data, not on every question —
  SimpleFIN Bridge allows 24 fetches per day.
- Full series (`forecast_balance`'s `daily_uri`, `balance_history`'s and
  `net_worth`'s `series_uri`) are `purser://` resources. A gateway or client
  that forwards tools but not resources reads them with the `read_series(uri)`
  tool instead — same body, same auth, `read` scope.
- If the person turned on **Ask me before**, a few writes pause for their
  answer through MCP elicitation, and a declined one returns
  `{"declined": true, ...}` with nothing written. An agent that runs with
  nobody at the keyboard should not declare elicitation. See
  [Ask before an agent writes](../../how-to/ask-before-writes/).

## Tool titles and approval prompts

Every tool publishes a display title and the four MCP behaviour hints, which
clients use to decide which calls to run without asking and which to confirm
with you:

- **Read-only**: the tool changes nothing (Purser records the call in its
  audit log, nothing else). Every read tool is read-only.
- **Destructive**: a call can remove, void, reverse or replace something
  already recorded, such as `update_transaction` or `skip_instance`. A write
  that only adds, such as `create_transaction` or `propose_rule`, is not.
- **Idempotent**: repeating the call with the same arguments changes nothing
  more, so a client may retry it safely (`void_lot`, `upsert_lots`).
- **Open world**: the call reaches a system outside Purser. Four do:
  `trigger_sync` and `refetch_feed` fetch from SimpleFIN,
  `map_feed_accounts` checks the account with SimpleFIN, and
  `recategorize_with_ai` asks the AI provider you configured.

Many clients let you allow read-only tools once and keep asking before the
rest. The [MCP tools reference](../mcp-tools/) lists each tool's
title and hints. Hints describe behaviour. They grant nothing. The token's
scopes decide what a call may do.
