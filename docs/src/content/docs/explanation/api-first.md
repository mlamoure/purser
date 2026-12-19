---
title: API-first design
description: Mostly headless operation through your AI agent, with server-side calculations and the Purser UI.
---

Purser is a privately hosted finance back-end designed for your personal AI
agent. It is mostly headless: day-to-day work happens through the agent over
MCP or REST. The Purser UI provides administrative controls and record inspection.
Its operations use the public API and require the corresponding scopes;
a normal agent token cannot manage tokens or configuration.

Purser is an AI enablement engine. It stores records, performs financial
calculations and supplies tools and context to an external agent. It is not
an AI and requires no AI subscription. Optional model integrations are
described below.

An agent's `present` link opens selected records in full detail for a signed-in
person, without including those records in the tool response.

## Computation server-side, judgment client-side

Purser computes financial results; your agent interprets them. Aggregate tools
return answers without requiring the agent to retrieve and sum transactions:
`spending_summary`, `net_worth`,
`balance_history`, `forecast_balance`, `list_recurring`, `list_unmatched`. The
agent decides what to ask and how to narrate it; Purser does the arithmetic.

The same calculations answer over REST. `GET /spending/summary` (read scope)
groups spending by `category`, `payee` or `month` between `start` and `end`,
optionally under one `category` subtree, and returns the largest groups (at
most `limit`) with `grand_total` over every matching row, `group_count` and
`truncated`: the same groups and totals `spending_summary` reports for the same
arguments. Expense totals read positive for spending; `category=income` gives
money received for the same dates, which reads negative. A category group
carries its `path`, `name` and `has_children`; `rollup=true` groups by the
direct children of the subtree (top-level categories without one), so a
caller drills down by passing a group's `path` as `category`. Payee names honour
`withhold=payee` like the other read routes.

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
paycheck was split on, even after transactions on its other accounts settle
the split's transfer lines. In the Spending page, use **Account filters** to
keep the same selection while browsing periods, categories and transactions.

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
[`describe`](../../how-to/connect-an-agent/) first. One call returns the data model, amount conventions, the caller's token scopes,
the category tree, and the account list. The same guide is served unauthenticated
at `GET /llms.txt`, and the [`search_docs`](../../reference/mcp-tools/) tool answers
questions about operating Purser from this documentation.

## The Purser UI

The web UI covers setup, connections, settings, tokens and auditing. It also
provides account registers (each account's page charts its balance history
and its forecast), schedules and positions for direct inspection. Its sidebar lists **Overview**, **Needs attention**
(everything that waits for you, with how many on its link), **Transactions**
(every account at once, with the
[search syntax](../../how-to/search-transactions/)), **Spending**, **Bills &
income**, **Budgets**, **Investments** (every brokerage account's holdings
in one place, by account, holding or tax type), your accounts (each opens its register; **All accounts** lists
them), **Import**, and one **Settings**
area: Connections, Categories (with Rules and AI categorization as
its tabs), Market data, Agents & API (with Tokens, Signed-in devices, Events and Ask me before as its tabs), General, Users, Security and Audit log. A member sees the sections their own
access works in; the admin-only ones (General, Users, Security, Audit log)
are hidden from them. Administration and creating API tokens happen only here,
in a browser: a signed-in Purser app reads and writes as you but cannot
administer
([What only the browser can do](../../explanation/security/#what-only-the-browser-can-do)).
Your agent is the intended interface for day-to-day work.
[Grafana](../../how-to/grafana/) supplies broader dashboards over the stable read
schema. Both use the same underlying financial data and public interfaces.

The authoritative spec is
[`DESIGN.md`](https://github.com/mlamoure/purser/blob/main/DESIGN.md)
sections 1 (principles) and 10 (the MCP toolset and presentation layer).
