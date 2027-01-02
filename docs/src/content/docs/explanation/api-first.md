---
title: API-first design
description: One public API for the Purser apps and your AI agent, with calculations done on the server.
---

Purser is self-hosted personal finance software, built to work safely with
your own AI agent. Its apps are full clients: you can run your finances from
the web app alone, with no agent connected. Your agent is a second way in,
over MCP or REST. The apps use the same public API an agent does, and every
operation requires the corresponding scope; a normal agent token cannot manage
tokens or configuration.

Purser stores records, performs financial calculations and supplies tools and
context to an external agent. It is not an AI and requires no AI
subscription. Optional model integrations are described below.

An agent's `present` link opens selected records in full detail for a signed-in
person, without including those records in the tool response.

## Computation server-side, judgment client-side

Purser computes financial results; your agent interprets them. Aggregate tools
return answers without requiring the agent to retrieve and sum transactions:
`spending_summary`, `net_worth`,
`balance_history`, `forecast_balance`, `list_recurring`, `list_unmatched`. The
agent decides what to ask and how to narrate it.

The same calculations answer over REST. `GET /spending/summary` (read scope)
groups spending by `category`, `payee`, `month` or `tag` between `start` and `end`,
optionally under one `category` subtree, and returns the largest groups (at
most `limit`) with `grand_total` over every matching row, `group_count` and
`truncated`: the same groups and totals `spending_summary` reports for the same
arguments. Expense totals read positive for spending; `category=income` gives
money received for the same dates, which reads negative. A category group
carries its `path`, `name` and `has_children`; `rollup=true` groups by the
direct children of the subtree (top-level categories without one), so a
caller drills down by passing a group's `path` as `category`. Payee names honour
`withhold=payee` like the other read routes.

Every group carries `share_pct`, its whole percent of `grand_total` (null when
the total is not positive). Pass `previous_start` and `previous_end` to compare
categories or payees with an earlier period: each group then also has its
`previous` total and its `change`. `previous` is `"0"` for a group with nothing
in that period. Both are null when Purser cannot say: only the 200 largest
groups of the earlier period are compared, and this one was not among them.
For a comparison with the usual month, or with the same dates a year earlier,
use `spending_summary` with `baseline`.

`tag` (a tag's name or id) limits the whole report to what that tag covers: all
of a transaction that has it, or the one split line that does. Grouped by `tag`,
an amount with two tags counts under each, so the groups can add up to more than
`grand_total`. `no_tag` is what has no tag, and `overlap` says how many
transactions count under more than one and how much that adds.

Both interfaces accept `include_accounts` and `exclude_accounts` (account IDs
from `GET /accounts` or `list_accounts`) and `include_account_types` and
`exclude_account_types` (such as `checking`, `credit_card` and `brokerage`).
For example, `GET /spending/summary?exclude_account_types=brokerage` excludes
brokerage activity. A posting's owner must match each supplied inclusion and
no exclusion. Omit the filters to use all accounts. Pass an empty inclusion
array in MCP or a single empty query value in REST (`include_accounts=`) to
match no accounts. For multiple REST values, repeat the parameter.

The filters apply to the whole report, including current and baseline figures,
balance adjustments, and the grand total before the group limit. Refunds
reduce spending. A paycheck's income and deductions belong to the account the
paycheck was split on, even after transactions on its other accounts match
the split's transfer lines. In the Spending page, use **Account filters** to
keep the same selection while browsing periods, categories and transactions.

## Completing a payee

`GET /payees?q=map` (read scope) lists the payees your ledger already has whose
name, or a word in it, starts with what was typed, ignoring case, accents and
punctuation. It returns at most `limit` of them (8 unless you ask for more, 50
at most):

```json
{ "items": [
  { "payee": "Maple Market", "count": 41, "last_used": "2026-12-19", "category": "expenses.groceries" }
] }
```

Pass `account` (an id or path) to put the payees used in that account first and
to get `category`, the category last chosen for each payee there. `count` and
`last_used` cover every account; voided transactions and scheduled ones that
have not happened are not counted. Nor are the entries Purser makes itself, such
as a balance adjustment, a change in an asset's value or a starting balance, so
their names are not offered. A payee that a rename rule merged into
another appears once, under its new name. `withhold=payee` returns references
instead of names.

It is made to be called while someone types. Wait for a pause of about 150 ms,
and ignore an answer to text that has since changed.

## Optional model integrations

Purser can call a separately configured model to categorize transactions.
This integration is off by default and uses the provider, endpoint and
credentials you supply. It can use a local or hosted model; any provider
charges or subscription belong to that service. The finance engine works with
it disabled. See [Configuration](../../reference/configuration/).

## Token budgets

Tool responses are budgeted. Aggregate tools return **summaries, not row dumps**,
targeting well under 500 tokens for a typical answer, and no tool forces the
caller to do cross-row math. The 500 is a target, not a ceiling: a tool whose
complete answer is a short table of computed rows (a budget's lines, what needs
attention) may run past it, up to a limit set for that tool, and is not cut
short to reach the target. This keeps answers cheap enough to ask freely and
small enough to fit an agent's working context.

## Three-tier answers

Visualization-worthy tools answer in three tiers, so a caller takes exactly what
it can use:

1. a one-sentence **text headline** — enough to narrate;
2. compact **`structuredContent`** — a declared, validated shape sized to the
   token budget above;
3. a **`_meta.ui.resourceUri`** naming a self-contained widget for MCP Apps hosts.

Full-resolution series stay out of the structured payload behind `purser://`
resources, which share the same auth and are exempt from the budget. The
`read_series` tool returns the same series, byte for byte, to clients and
gateways that forward tools but not resources — it shares the exemption, so it
is read only when the compact answer is not enough. A host with no widget
support still gets a complete answer from tiers 1 and 2. Every other tool also
carries its answer as text, and an empty list arrives as `[]`, so a gateway that
rebuilds results from their text blocks never loses a "nothing found" answer.

## Describe first

In every fresh session an agent calls
[`describe`](../../how-to/connect-an-agent/#check-the-connection) first. One call returns the data model, amount conventions, the caller's token scopes,
the category tree, and the account list. The same guide is served unauthenticated
at `GET /llms.txt`, and the [`search_docs`](../../reference/mcp-tools/) tool answers
questions about operating Purser from this documentation.

## The Purser UI

The web UI is a full client: account registers (each account's page charts its
balance history and its forecast), bills, budgets and investments, along with
setup, connections, settings, tokens and auditing. Its sidebar lists **Overview**, **Needs attention**
(everything that waits for you, with how many on its link), **Transactions**
(every account at once, with the
[search syntax](../../how-to/search-transactions/)), **Spending**, **Bills &
income**, **Budgets**, **Investments** (every brokerage account's holdings
in one place, by account, holding or tax type), your accounts (each opens its register; **All accounts** lists
them), **Import**, and one **Settings**
area: Connections, Categories (with AI categorization as a tab), Rules (with
Categorize, Rename & tag and Transfers as its tabs), Market data, Agents & API (with
Tokens, Signed-in devices, Events, Ask me before and Agent Purser UI
integration as its tabs), Your account (Change password), General, Users, Security and Audit log. A member sees the sections their own
access works in; the admin-only ones (General, Users, Security, Audit log)
are hidden from them. First-party apps use the same roles and
[device permissions](../../explanation/security/#device-permissions).

### Favorite accounts

The star beside an account's name on its page makes it a favorite; click it
again to remove it. A group's favorites come first, in name order, in the
sidebar, on **All accounts** and on the Overview, each with a small star before
its name. Favorites are the household's: everyone who signs in sees the same
ones. Over REST, send `{"favorite": true}` to `PATCH /accounts/{id}`; an agent
calls `update_account(account, favorite=true)`. Both use the `write` scope. The
order of `GET /accounts` does not change.

### Other ways to work

You can do your day-to-day work here, through an agent you connect, or both.
[Grafana](../../how-to/grafana/) supplies broader dashboards over the stable read
schema. Both use the same underlying financial data and public interfaces.
