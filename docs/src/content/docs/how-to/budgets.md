---
title: Set and track a budget
description: Put monthly and yearly targets on your categories with your agent or in the Purser UI, then see spending and income against them for a month, a year or any range.
---

A budget in Purser is a set of **targets on the categories you already use**,
measured against your ledger: "600.00 a month on groceries", "1,200.00 a year
on gifts", "5,000.00 a month of salary". Purser compares each target with what
your categorized transactions actually show, and that is all it does.

- **Nothing is assigned or moved.** A budget never holds money, never writes
  a transaction and never changes a balance. Your accounts stay exactly as
  they are.
- **No new categories.** A line targets an existing category at any level of
  your category tree; budgeting creates none.
- **Envelope budgeting is not offered.** There is no "give every dollar a
  job", no category balances and no covering one category from another.
  Cumulative reports and yearly lines do the work rollover does elsewhere
  (see [How budgets are measured](../../explanation/budgets/)).

You can keep several budgets. At most one is the **active** budget, the one
your agent reports on by default and the daily over-budget check watches; the
others are **scenarios** you can compare, copy and make active.

## Build a budget with your agent

Your agent is the quickest way in, because Purser hands it the facts from
your history and the agent talks them through with you. A typical
conversation goes like this (the figures below are `purser seed-demo`'s demo
data):

1. **Ask for suggestions.** *"Help me set up a monthly budget from the last
   year of spending."* The agent calls `suggest_budget(lookback_months=12)`.
2. **Agree the amounts.** The agent proposes lines; you change what does not
   fit (*"make dining 80, and put utilities on a yearly line"*).
3. **Save it as a scenario.** The agent calls `save_budget` with the lines.
   A new budget is a scenario until you say otherwise.
4. **Review it.** *"How would that have looked last month?"* The agent calls
   `budget_status(budget="Household", period="2026-10")` and reads you the
   headline: `2026-10: 2187.80 of 2210.00 spent, 22.20 left; 1 line over.`
5. **Make it active** when you are happy: *"Use this as my budget."* The
   agent calls `save_budget(budget="Household", activate=true)`.

`suggest_budget` reads complete calendar months only (never the month in
progress) and returns one row per category, spending before income and each
largest first, with what your agent needs to propose a target:

```json
{ "category": "expenses.groceries", "months_active": 2, "median": "251.35",
  "suggested": { "period": "monthly", "amount": "251.35", "basis": "median_month" } }
```

A parent category whose figures equal its only child's (income with salary
as its only source, say) is not repeated; `omitted` says how many categories
did not fit in the answer, and the complete table behind its `table_uri`
adds each category's total, mean, lowest and highest month.

`suggested` is Purser's own rule. A category with activity in more than half
of the months is suggested as monthly at its **median** month; anything less
regular is suggested as yearly at its total for the last twelve complete
months. With less history than that, `trailing_months` says how many months
there were and the yearly figure is annualized (`basis`
`annualized_from_6_months`, say). The monthly cost of any active schedules in
the category is a floor, so a new subscription is never suggested below what
it costs, and a category with activity is never suggested at 0. History
starts with the first whole month after your first transaction; when no
month is complete yet, the answer's `note` says so. Your agent is free to
reason from the facts instead; the suggestion is a starting point.

Saving takes the agreed lines in one call. Amounts are positive decimal
strings: spending for an expense category, money received for an income
category.

```json
{ "name": "Household", "starts_on": "2026-09-01",
  "lines": [
    { "category": "expenses.groceries", "amount": "280.00" },
    { "category": "expenses.dining", "amount": "80.00" },
    { "category": "expenses.housing", "amount": "1850.00" },
    { "category": "expenses.utilities", "amount": "1500.00", "period": "yearly" },
    { "category": "income.salary", "amount": "4800.00" } ] }
```

**Choose the start when you create the budget: it never changes.** It
defaults to the current month, and a month before the start has no targets,
so "how would last month have gone?" has no answer for a budget started this
month. To review past months, start the budget at the first of them, as
above. Lines given when a budget is created start at the budget's start (a
yearly line on January 1 of that year, even when the budget starts later in
it), so a budget started two months back is judged on both months. The
answer gives the budget's id, `state` (`scenario`, `active` or `archived`),
`line_count`, `monthly_equivalent` (the income, expense and net targets for
a month with a yearly line counted as a twelfth) and `changes`, what each
line now is and from when:

```json
{ "name": "Household", "is_active": false, "starts_on": "2026-09-01",
  "line_count": 5, "state": "scenario", "lines_changed": 5,
  "monthly_equivalent": { "income": "4800.00", "expense": "2335.00", "net": "2465.00" },
  "warnings": [], "warning_count": 0,
  "changes": [
    { "category": "expenses.groceries", "period": "monthly", "amount": "280.00",
      "effective_from": "2026-09-01", "action": "added" } ] }
```

That last
figure is what `list_budgets` shows for every budget, so two scenarios
compare at a glance (*"what's the difference between Household and
Lean?"*). The call is atomic: one invalid line (an unknown category, a
negative amount) refuses the whole call and names the line.

More asks your agent can answer from the same tools:

- *"Am I on budget this month?"*
- *"Which categories are going over, counting the bills still to come?"*
- *"How did we do against the budget for the first half of the year?"*
- *"Copy my budget as 'Lean' with dining at 60 and compare the two."*

## Build one in the Purser UI

Open **Budgets** in the sidebar. With no budget yet, the page explains
what a budget is and offers **New budget**. A new budget takes a name, the
month it starts and a starting point:

- **Spending history**: typical amounts from the last 3, 6 or 12 months,
  prefilled from Purser's suggestions. Untick a category to leave it out and
  change any amount before saving.
- **A copy of another budget**: its lines as they stand at the new start,
  which is the copied budget's start unless you choose another month.
- **Blank**: add categories afterwards.

Tick **Make it the active budget** to start tracking it at once. The top of
the page then holds the budget picker (the active budget carries an **Active** badge;
archived budgets appear with **Show archived**), the Month or Year view with
its stepper, and the actions **New**, **Copy**, **Make active**, **Rename**,
**Archive** and **Delete**.

Below the summary (income and spending against budget, scheduled bills to
come and what is left to spend) a chart draws one bar per top-most line: the
budget as the track, what was spent as the fill, the scheduled bills still to
come as a lighter segment and a tick where an even pace would be today. The
lines table under it is the same information as text: select an amount to
change it, use a line's options for its seasonal amounts or to remove it, and
add a category at the bottom.

## Monthly and yearly lines

Each line is **monthly** or **yearly**, on calendar months and calendar years.

- **Monthly** suits what you spend most months: groceries, dining, fuel,
  rent. Each month is judged on its own target.
- **Yearly** suits what comes in lumps: insurance premiums, gifts, travel,
  car repairs. A yearly line is one amount for the whole calendar year, judged
  year to date, so a 900.00 premium in March is not "over" for March. A yearly
  line counts its whole calendar year, even when the budget starts partway
  through it.

A monthly line can also carry **seasonal amounts**: twelve per-month figures,
January first, for a category that moves with the calendar (heating in
winter, gifts in December). A month left empty uses the line's usual amount.
In the Purser UI they live in the line's options; your agent passes
`month_amounts`.

A line switches between monthly and yearly only from a January 1.

## Lines on a parent and its children

A line on a parent category covers everything under it: a line on
`expenses.food` counts groceries, restaurants and coffee together, and the
demo's `expenses.dining` line counts its coffee.

A line on a child of a budgeted parent, with the same period, is a
**sub-allocation**: the demo budget has `expenses.dining` at 75.00 a month and
`expenses.dining.coffee` at 10.00. The report shows the coffee line on its own
(its `parent` is dining) and an **everything else** row on the dining line:
65.00 of budget against 80.20 of dining outside coffee. Totals count only the
top-most line, so nothing is counted twice. When the children's targets add
up to more than the parent's, the budget is saved anyway with an
`over_allocated` warning.

**A yearly line under a monthly one** (or the reverse) is judged separately:
it is **carved out** of its ancestor. Put coffee on a yearly line of 60.00
under a monthly dining line of 80.00, and the coffee line is judged on the
year (`carved_from: "expenses.dining"`), while dining covers the rest of
dining (`carved_out: ["expenses.dining.coffee"]`): 80.20 of 80.00 in the
demo's October, its coffee left out. A once-a-year purchase never pushes the
monthly line over. Both lines count in the totals, and the monthly target
stays exactly what you set.

## Income lines

A line on an income category is a target for money received, read positive.
With income and expense lines in one budget, the report's totals carry
income, expenses and **net** (income less expenses), for the budget and for
what happened: your planned and your actual savings.

Receiving more than planned is never a problem, so an income line is either
`on_track` or `above_plan` (received more than the target). `above_plan` is
information only: it has its own count (`counts.above_plan`), is never counted
or ranked as over, never coloured as a warning and never raises an alert.

## Scenarios and the active budget

Every budget other than the active one is a scenario. Copy a budget to try a
variation (`save_budget(name="Lean", copy_from="Household")`, or **Copy** in
the app). A copy starts when the budget it copies does, unless you choose
another start, so the two compare on past months as well as this one.
Compare them at a glance with `list_budgets` (each budget's
`monthly_equivalent`), then in detail with `budget_status` on each for the
same period. Making a budget active leaves the previous active budget as a
scenario. Archiving the active budget leaves none active until you activate
another; an archived budget is hidden from the list and can be restored.
Names are unique among budgets that are not archived, so an archived
budget's name can be used again; restoring a budget whose name is now taken
is refused until you give it a new name (the Purser UI offers **Rename and
restore**; an agent passes `name` with `archive=false`).
Deleting a budget is possible in the Purser UI and over REST
(`DELETE /budgets/{id}`), never from an agent, and is refused for the active
budget.

## Read the report

`budget_status` (and `GET /budgets/{id}/status`, where `{id}` may be
`active`) reports a budget against actual for three kinds of period:

| Ask for | You get |
| --- | --- |
| A month (`period="2026-11"`; the default is the current month) | Monthly lines judged on the month, each with its year-to-date variance; yearly lines listed separately, judged on the year to date |
| A year (`period="2026"`) | Every line over the year |
| Any range (`start="2026-07-01"`, `end="2026-09-15"`) | Every target prorated by days to the range, marked `prorated`, with no pacing |

The answer opens with a headline your agent can read out. The demo budget on
November 10, with nothing spent yet and the rent still to come:

```text
2026-11: 0.00 of 2175.00 spent, 1850.00 in scheduled bills to come, 325.00 left (15.48 a day for 21 days); no lines over, 1 projected to go over.
```

Balance adjustments (the category `expenses.reconciliation_adjustments`: a
reconciliation's difference, an import's balance-only lines) are never
spending: no line, total or unbudgeted figure counts them, a line on that
category is refused, and the report shows their total for the period as
`balance_adjustments`, under the table in the Purser UI. A ledger that
reconciled with a difference sees those periods' actuals change by that much
from 2026.12.0 on.

Each line reports its `budget`, what was spent (`actual`), what is `left`
and its `state`. Your agent's answer keeps each row to those figures and the
markers that apply (an income line, a sub-allocation's `parent`, a shorter
window), so a typical budget of up to about twenty lines fits in one answer;
lines that are over or projected over also carry their pace and year to
date while there is room. Every figure of every line is in the complete
table behind the answer's `status_uri`. When the period is the current one
a line also reports pace:

- `scheduled_remaining`: what your active [schedules](../../how-to/schedules-and-bills/)
  in that category still expect this period, the same occurrences the
  forecast counts.
- `left`: budget less actual less what is still scheduled.
- `per_day`: what is left per remaining day, for monthly lines in the month
  view.
- `vs_expected`: actual less an even pace's share of the budget by today;
  positive means you have spent more than an even pace would have (on an
  income line, received more). It is for you and your agent to interpret and
  never changes the state. An income line with nothing received yet stays
  `on_track` until the period ends: a monthly salary is not late before
  payday.
- `state`: `over` (spent more than the budget), `projected_over` (what was
  spent plus what is still scheduled is more than the budget) or `on_track`;
  income lines are `on_track` or `above_plan`. `counts` totals each state.

Refunds reduce their category, and transfers between your accounts never
count. A line's spending counts only for the time it has a target: a
groceries line added in November judges November onwards, and the year to
date starts there too, with earlier grocery spending reported as unbudgeted.
A row judged on less of the view than the whole says so with `covered_from`
and `covered_to` (the year view of a budget started in September shows
`"covered_from": "2026-09-01"`), and in the month view the year to date
carries its own (`ytd_covered_from` in your agent's answer), so the agent can
say "since September".

Asking about one category (`category="expenses.dining.coffee"`) when the
line is on its parent returns that parent as `covering_line`: the coffee
spending inside it (`actual`) against the whole dining line's `budget`, with
the line's own `line_actual`, `left` and `state`. That budget is the parent's
target, not one for coffee, and the coffee spending is covered, never
unbudgeted.

Three figures can each be called "the monthly budget", and they differ when
a budget has yearly lines:

- `list_budgets`' `monthly_equivalent` counts the current top-most lines,
  a yearly line at one twelfth.
- The month report's `totals` count monthly lines only; yearly lines have
  their own `yearly_totals`, judged on the year.
- The history behind `history_uri` gives each month's targets, a yearly
  line prorated by that month's days.

A parent's **everything else** row is information only: it has no state, so
a small overrun in the part of the parent outside its sub-allocations is
never flagged.

**Unbudgeted spending** is the expense activity outside every line: a total
and its largest categories, so "what am I not budgeting for?" has an answer.
Totals are the sums of the rows as shown, rounded, and count top-most lines
once, so neither you nor your agent ever needs to add rows up. When a budget
has many lines, the agent's answer lists over and projected-over lines first,
up to three `over_allocated` warnings with `warning_count`, and says when it
left rows out (`truncated`); the complete table and a monthly
budget-against-actual history sit behind the `status_uri` and `history_uri`
it returns (`read_series`).

## Over-budget alerts

Each morning Purser checks the active budget. When an expense line goes
over, or is projected to go over once the scheduled bills land, it emits a
`budget.threshold` event, once per line, period and level. It reaches you
three ways: the `budget` section of your agent's `whats_new` digest (a count
and the largest overages), any [webhook](../../reference/events-webhooks/)
you subscribed to it, and the event stream. Reading a budget never raises an
alert, scenarios are not checked, and income lines never alert. An agent or
an integration that asks to withhold amounts gets the line's category,
period, level and actual spending, without its budget, what is still
scheduled or the overage, as `budget_status` leaves out a line's own
figures.

## Edit a budget

Budgets change, and an edit never rewrites the past. Every save answers
with `changes` (`PUT /budgets/{id}/lines` too): for each line, the amount now
set, the date it applies from and whether the line was `added`, `changed`,
`ended` or `removed`, so your agent can confirm "dining is 110.00 from
December" without another call. **A change applies from
the current month** (a yearly line from January 1 of this year), so last
month is still judged on last month's target and the year to date keeps
every earlier month as it was. In the Purser UI, **Changes apply from**
offers the month you are viewing (this month by default, with the amounts in
effect then when you view a past month) or the budget's start; your agent
passes `effective_from` (the first of a month, January 1 for a yearly line)
to date a change otherwise, an earlier date only to restate history on
purpose.

- Changing a line's amount keeps its seasonal amounts. Pass new
  `month_amounts` to replace them, or `null` to clear them.
- Lines given when a budget is created start at the budget's start, so a
  budget started in January from a year of history is judged from January.
- A line dated to start later (a travel line from next January 1) is
  **upcoming**: it is not counted in `line_count` or `monthly_equivalent`,
  `save_budget` lists it under `upcoming` with its start, `GET /budgets/{id}`
  under `upcoming_lines`, and an undated edit changes it where it starts.
- Renaming a budget or changing its notes changes nothing else.

## Remove a line

Removing a line ends its target from the month the removal applies to:

- A **monthly** line removed this month keeps its targets for earlier months
  and has none from this month on.
- A **yearly** line removed this year loses this year's target. To keep this
  year and stop next year, remove it from next January 1
  (`{"category": "expenses.utilities", "remove": true, "effective_from": "2027-01-01"}`).
- A line removed on or before its first month is deleted outright.

Spending in a removed line's category is unbudgeted from then on. A category
that has a line in any budget cannot be deleted; the refusal names the budget.

## Charts in Grafana

For your own dashboards, the read-only view `readmodel.v1_budget_month` holds
the target per budget, category and month; see
[Budget against actual](../../how-to/grafana/#budget-against-actual).

The design and the full semantics are in
[`DESIGN.md`](https://github.com/mlamoure/purser/blob/main/DESIGN.md)
section 3.8; the [MCP tool catalog](../../reference/mcp-tools/) lists
`list_budgets`, `budget_status`, `suggest_budget` and `save_budget` with every
argument.
