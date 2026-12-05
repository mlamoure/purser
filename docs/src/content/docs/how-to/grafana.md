---
title: Visualize with Grafana
description: Point Grafana at Purser's stable read schema, import the shipped dashboards, and enable deep links on tool responses.
---

Purser draws each account's balance history and forecast on the account's page,
and offers widgets for compatible MCP clients. Grafana provides broader reporting over a stable read
schema, so your data remains available to dashboards outside the app. Three dashboards ship in the repository under
[`grafana/dashboards/`](https://github.com/mlamoure/purser/tree/main/grafana/dashboards):

- **Purser · Monthly cash flow by category** (`purser-cash-flow`)
- **Purser · Net worth over time** (`purser-net-worth`)
- **Purser · Upcoming bills & forecast** (`purser-upcoming-bills`)

## The stable read schema

The dashboards query a versioned `readmodel` schema — the query contract you can
build your own panels against:

| View | Feeds |
| --- | --- |
| `readmodel.v1_net_worth_daily` | Net worth, assets vs liabilities over time. |
| `readmodel.v1_spending_by_category_month` | Cash flow by category and month. |
| `readmodel.v1_forecast_daily` | Projected balances. |
| `readmodel.v1_holdings_latest` | Latest brokerage holdings. |
| `readmodel.v2_transactions_flat` | The flat transaction view. |
| `readmodel.v1_budget_month` | Budget against actual: the amount each budget sets per category and month. |

`net_worth_daily` is materialized and watermark-driven, so these read fast and
stay current as new data lands.

### Budget against actual

`readmodel.v1_budget_month` has one row per budget, budgeted category and
month: `budget_id`, `budget_name`, `is_active`, `month` (`YYYY-MM`),
`category_path`, `kind` (`expense` or `income`), `period` (`monthly` or
`yearly`) and `amount`, the budget in effect that month. A monthly line shows
its amount for the month, a seasonal amount included; a yearly line shows its
amount spread over the year by days (31/365 of it in January). Months run
from January of the budget's start year through December of next year, and
archived budgets are listed too, so filter on `is_active` for the budget in
use. A budget line covers its category and everything below it, so join the
spending view on the month and the category subtree:

```sql
SELECT b.month,
       b.category_path,
       b.amount AS budget,
       COALESCE(SUM(s.total), 0) AS actual
FROM readmodel.v1_budget_month b
LEFT JOIN readmodel.v1_spending_by_category_month s
  ON s.month = b.month
 AND s.category_path::ltree <@ b.category_path::ltree
WHERE b.is_active AND b.kind = 'expense'
GROUP BY b.month, b.category_path, b.amount
ORDER BY b.month, b.category_path;
```

A month with a 300.00 dining line and 75.00 spent on dining and coffee
returns `expenses.dining`, `300.0000`, `75.0000`. When a budget also has lines
on a category's children, the parent's row already includes their spending:
sum only the top-most lines for a household total.

This join compares each target with all the spending in its category, so it
ignores the [budget report's](../../how-to/budgets/) coverage rule (a line's
spending counts only while it has a target) and its carve-outs (a yearly line
under a monthly one is judged apart from it). Its figures can therefore differ
from `budget_status` and the Budgets page; the report is the authority.

## Add a datasource and import

1. Enable the **read-only** PostgreSQL role Purser created, `purser_read` (it
   reads the `readmodel` schema only, and starts without a login):
   `ALTER ROLE purser_read LOGIN PASSWORD 'CHANGE_ME';`.
   A role you create yourself lacks its grants. Reporting should never hold
   write access to the ledger.
2. In Grafana, add a **PostgreSQL** datasource pointing at the Purser database
   with that role.
3. Import each JSON file from `grafana/dashboards/`. On import Grafana prompts
   for the **`DS_PURSER`** datasource input (labeled "Purser (PostgreSQL)") —
   select the datasource from step 2.

The dashboards carry only `grafana` and `postgres` requirements, so no plugins
are needed.

## Deep links from tool responses

Set `PURSER_GRAFANA_URL` to your Grafana base URL and Purser decorates tool
responses with `links.grafana` deep links into the matching dashboard — so an
agent's answer about net worth can offer the chart. When it is unset, links are
omitted entirely. `PURSER_GRAFANA_URL` is runtime-editable in **Settings ->
General**; see [Configuration](../../reference/configuration/).

The design rationale for a shared read schema, built-in visualizations and
external dashboard templates is
[`DESIGN.md`](https://github.com/mlamoure/purser/blob/main/DESIGN.md)
principle 7 and section 8 (net worth).
