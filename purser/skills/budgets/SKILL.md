---
name: budgets
description: >-
  Build, change and report on a budget in Purser: tracking targets on the
  user's existing categories, measured against the ledger. Set one up from
  the user's own history (suggest_budget, save_budget), check in on the month
  or the year (budget_status), compare what-if scenarios, and explain
  over-budget alerts. Use when the user says "help me make a budget", "am I on
  budget this month?", "what if we cut dining to 200?", or asks about an
  over-budget alert.
license: PolyForm-Noncommercial-1.0.0
---

# Purser: budgets

User-facing guide: https://mlamoure.github.io/purser/how-to/budgets/

A Purser budget is a set of **tracking targets on existing categories**,
measured against the ledger. It never moves money, holds a balance or creates
a category, and there is no envelope budgeting: do not offer to "assign"
money, carry balances or cover one category from another. At most one budget
is **active**; the others are **scenarios**. Amounts are decimal strings.

## The four tools

| Tool | Scope | Use it to |
| --- | --- | --- |
| `suggest_budget(lookback_months=12, category)` | read | Get the per-category facts from complete months of history (months active, median, scheduled monthly cost; total, mean, low and high behind `table_uri`) and Purser's `suggested {period, amount, basis}` before proposing a budget |
| `save_budget(budget, name, notes, starts_on, copy_from, lines, activate, archive)` | write | Create (omit `budget`), copy (`copy_from`), edit lines, rename, activate or archive |
| `budget_status(budget, period, start, end, category)` | read | Report budget against actual for a month (`YYYY-MM`, default this month), a year (`YYYY`) or a prorated range (`start`, `end`) |
| `list_budgets(include_archived=false)` | read | List budgets with `monthly_equivalent {income, expense, net}` to compare scenarios at headline level |

There is no delete tool. Deleting is for the person, in the Purser UI or over
REST.

## Build a budget with the user

1. `suggest_budget()` (12 months unless the user asks otherwise). Rows cover
   a category's whole subtree; `rollup: true` means its children are rows
   too, so never add a parent to its children. Spending comes first, then
   income, each largest first; a parent whose figures equal its only
   child's is left out (the child stands for it). `omitted` is how many
   categories did not fit: say so, and read `table_uri` (`read_series(uri)`)
   before leaving a category out of the budget. `months` is how many
   complete months were read; with none, `note` says so: tell the user there
   is not enough history yet. `basis` `annualized_from_N_months` means a
   yearly figure was annualized from fewer than twelve months: say it is an
   estimate.
2. Propose lines from the facts in plain words: a monthly target at about
   the median for regular spending, a yearly target for lumpy spending
   (insurance, gifts, travel). Purser's `suggested` follows that rule; you
   may reason differently, and say why.
3. Agree every amount with the user. Then
   `save_budget(name=..., starts_on=..., lines=[{category, amount, period}, ...])`.
   **Choose `starts_on` now: it never changes.** The default is this month,
   and `budget_status` for any earlier month then reports nothing. When the
   user wants to see how past months would have gone (they usually do, from
   history), pass the first month to review, such as the first month
   `suggest_budget` read. Lines given at creation start at the budget's
   start; a yearly line is dated January 1 of that year even when the budget
   starts later in it, and is judged on the whole year. The answer's
   `warnings` name sub-allocations above their parent's target (saved
   anyway): mention them.
4. Show it: `budget_status(budget=<id>, period=<last complete month>)` so the
   user sees how it would have looked (only months from `starts_on` on).
5. Only when the user asks for it to be the budget they track:
   `save_budget(budget=<id>, activate=true)`.

## Check in

1. `budget_status()` reports the active budget for the current month (pass
   `budget` for a scenario, `period="YYYY"` for the year, or `start` and `end`
   for a prorated range).
2. Lead with the headline and `totals`, then the lines whose `state` is
   `over` or `projected_over` (they come first in the answer). Read figures
   from the answer; never add rows up yourself.
3. Mention a yearly line by its year ("Gifts: 450.00 of 1,200.00 for the
   year"), and the largest `unbudgeted` category when one dominates: offer to
   add a line for it.
4. "What if we cut dining to 200?": compare scenarios (below). Leave the
   copy a scenario unless the user asks to track it.

## Compare scenarios

1. Copy: `save_budget(name="Dining cut", copy_from="active",
   lines=[{category, amount}])`. A copy starts when its source does (unless
   you pass `starts_on`), so the two compare on past months too.
2. Headline: `list_budgets()`, each budget's `monthly_equivalent`.
3. Detail: `budget_status(budget=<each>, period=<the same period>)`, and
   compare their `totals` and the lines that differ.

## Which monthly figure is which

The same budget shows three "monthly" expense figures; say which one you
quote:

- `list_budgets` `monthly_equivalent`: current top-most lines, a yearly line
  at one twelfth.
- `budget_status` `totals` (month view): monthly lines only; yearly lines
  are in `yearly_totals`, judged on the year.
- The history behind `history_uri`: each month's targets, a yearly line
  prorated by the month's days.

## Rules

- **A new budget is a scenario.** Never pass `activate=true` unless the user
  asked for this budget to be the active one. Activating leaves the previous
  active budget as a scenario. When it replaces an active budget and the
  person has turned on "Ask me before", Purser asks them first in your app; a
  declined call answers `{"declined": true, ...}` with nothing written: tell
  them, and do not retry.
- **Never invent categories.** Use paths from `describe` or `suggest_budget`.
  A line on a path that does not exist is refused; budgeting creates no
  categories. If the user wants one, it is created first, as its own step
  they agreed to.
- **Amounts are positive decimal strings**: spending for expense categories,
  money received for income categories. Never send a negative target.
- **Say which period a figure is judged on.** A monthly line is judged on the
  month; a yearly line on the calendar year, year to date, even in the month
  view (`yearly_lines`, `yearly_totals`). A range report is prorated by days.
  "Gifts: 450.00 of 1,200.00 for the year" is not a monthly overage.
- **Do not add up rows.** Use `totals` (income, expense, net), the headline
  and `counts`. Totals count top-most lines only; a sub-allocation (a row
  with `parent`) is already inside its parent. Rows may be truncated
  (`truncated: true`); totals never are. The complete table is behind
  `status_uri` (`read_series(uri)`).
- **Confirm edits from the answer.** `save_budget` returns `changes`: per
  line the category, period, the amount now set, `effective_from` and
  `action` (`added`, `changed`, `ended`, `removed`). Tell the user exactly
  that ("dining is 110.00 from December"); no second call is needed.
- **Edits apply from the current month** (a yearly line from January 1 of
  this year), so past months keep their targets. Pass `effective_from` only
  to date a change otherwise, and an earlier date only when the user means to
  restate history. An amount-only edit keeps the line's seasonal amounts;
  pass `month_amounts` to replace them or `null` to clear them. A line that
  starts later (listed in the answer's `upcoming` with its start) is not
  counted yet, and an undated edit changes it where it starts.
- **A batch is atomic.** One bad line refuses the whole call and names it:
  fix that line and send the batch again.

## Reading a status answer

- **Rows are compact**: `category`, `budget`, `actual`, `left`, `state`, plus
  `kind: income`, `parent` (a sub-allocation), `carved_from`,
  `covered_from`/`covered_to` (a shorter window) and `scheduled_remaining`
  when they apply. Over and projected-over rows add `vs_expected`,
  `per_day`, `ytd_variance` and `everything_else` while the answer has room;
  every field of every row is behind `status_uri`. About twenty lines fit
  inline: with more, `truncated` is true and the rest is behind `status_uri`.
- `state`: `over` (actual above budget), `projected_over` (actual plus
  `scheduled_remaining` above budget) or `on_track`. Income lines are
  `on_track` or `above_plan`; receiving more than planned is never "over"
  (`counts.above_plan`, not `counts.over`).
- `left` is budget less actual less what schedules still expect this period;
  `per_day` is what is left per remaining day (monthly expense lines, month
  view).
- `vs_expected` is the actual less an even pace's share of the budget by
  today: positive means more was spent than an even pace would have by now.
  On an income line it means more (or, negative, less) was received than an
  even pace would have; a salary paid once a month is "behind" until payday.
  An income line with nothing received stays `on_track` until the period
  ends. It never changes the state; interpret it, gently.
- A line counts spending only while it has a target. Spending before a line
  started, or after it was removed, is in `unbudgeted`. A row judged on less
  than the view carries `covered_from` / `covered_to` (when the budget itself
  started inside the view, `budget.starts_on` says so once instead, for every
  row without its own span), and a month-view row
  whose year to date is shorter carries `ytd_covered_from`: tell the user
  ("since November").
- A child line whose period differs from its parent's (a yearly line under a
  monthly one) is carved out: `carved_from` names the parent, the parent's
  `carved_out` lists it, the parent's actual leaves its subtree out, and both
  count in the totals. A row with `parent` is a sub-allocation (same period),
  already inside its parent. The parent's `everything_else` (its budget and
  actual less its sub-allocations') is informational and has no state: a
  small overrun there is never flagged, so mention it when it matters.
- With `category` set below a line, the line comes back as `covering_line`:
  `actual` is the spending inside the subtree, `budget` the whole line's
  target (never a target for the subtree), `line_actual`, `left` and `state`
  the whole line's. That spending is covered, never unbudgeted.
- `warnings` lists up to three `over_allocated` parents (sub-allocations of
  the same period above the parent's target); `warning_count` has them all.
  It is saved anyway; mention it.
- `unbudgeted` is expense activity outside every line: total, largest
  categories, count. Offer to add a line when one category dominates it.

## Over-budget alerts

A daily check of the **active** budget's expense lines emits a
`budget.threshold` event once per category, period and level: `projected_over`
(spent so far plus the scheduled bills still to come exceeds the target) or
`over` (spent so far exceeds it). Scenarios are not checked, income lines
never alert, and reading a status never raises one. The alerts arrive in
`whats_new` as its `budget` section (a count and the largest overages, each
with its period), and as webhooks to any endpoint subscribed to
`budget.threshold`. When the user asks about one, call
`budget_status(category=<its category>, period=<its period>)` and explain it
from that answer.

## Common mistakes

- Removing a yearly line with `remove: true` ends it from January 1 of this
  year, so this year's target goes. To keep this year and stop next year,
  pass `effective_from` = next January 1. A line removed on or before its
  first version is deleted outright.
- A change between monthly and yearly takes effect only on a January 1.
- `starts_on` is set at creation and never changes; `copy_from` applies only
  when creating. A budget made with the wrong start has to be made again.
- Creating with a name already in use is refused: to edit that budget, pass
  `budget='<name>'`. An unknown name is refused with the names that exist.
- An archived budget's name may be reused. Restoring an archived budget
  whose name is now taken is refused: pass a new `name` with
  `archive=false`.
- `save_budget(activate=false)` never deactivates anything; archiving the
  active budget leaves none active.
