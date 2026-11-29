---
title: How budgets are measured
description: Why a Purser budget tracks targets instead of moving money, how a target is prorated to any range, which spending a line counts, why suggestions use the median, and why there is no rollover.
---

A Purser budget is a **tracking** budget: a target per category, compared with
what the ledger shows. It never assigns money, holds a balance or writes a
transaction. That keeps a budget a pure reading of data you already have, so
it can never disagree with your accounts, and an agent can build, copy or
throw away a scenario without touching anything real. How to set one up is in
[Set and track a budget](../../how-to/budgets/); this page explains the
measuring.

## Actual is what your categories already say

A line's actual is the activity in its category and everything below it,
pending and posted, dated in the period: the same figures
`spending_summary` reports, from the same query, so the two cannot disagree.
Refunds reduce their category, and transfers between your own accounts are
not category activity, so a card payment or a savings transfer never counts.
Expense lines read spending as positive and income lines read money received
as positive, so every target is a positive amount.

## Targets prorate to any range

A target is defined on calendar months or calendar years, but a report can
ask about any dates. A monthly line contributes, for each month the range
touches, that month's amount times the share of the month's days inside the
range; a yearly line its amount times the share of the year's days. Whole
months and whole years come out exact, and two adjacent ranges add up to the
range that spans both. That is what lets "the first half of the year" or "the
six weeks of the renovation" be reported against the same budget, without a
separate setting.

## A line counts only while it has a target

A line's spending counts only for the time it has a target in effect: from
its first month (never before a monthly line's budget starts), until a
removal ends it. A yearly line covers its whole calendar years. Spending in
the category outside that window is **unbudgeted** for those days and is
reported as such, not charged to the line.

Without this rule, a groceries line added in November would carry January's
grocery spending in its year to date and report the year as wildly over. With
it, the year to date for that line starts in November, and the report says
so (`covered_from`, `covered_to`). Budget and actual are judged over the same
span, so covered plus unbudgeted is always all of the window's category
activity.

## Mixed periods are judged separately

A child line with the same period as its nearest budgeted parent is a
sub-allocation: part of the parent, which reports the "everything else"
remainder. A child line with a different period (a yearly line under a
monthly one, or the reverse) is **carved out** (`carved_from` on the child,
`carved_out` on the parent): judged on its own period, and removed from the
parent's actual, scheduled bills and remainder. Otherwise a once-a-year
premium would land in a monthly parent's month and turn it red. The parent's
target is never adjusted: it stays the amount you set, covering the rest of
its subtree, and a carved-out line never counts toward an `over_allocated`
warning.

A carve-out applies only in the months the carved line covers: before a
yearly line starts or after it ends, its category's spending counts in the
parent again. A same-period child that has a target in months its parent
does not (a dining line from January under a food line added in June, say)
is judged on its own for those months, since a sub-allocation's months must
lie inside its parent's for the totals to add up.

## Suggestions use the median

`suggest_budget` proposes a monthly target at the **median** month for a
category active in more than half the complete months. The median is
deliberate: one large purchase moves a mean a long way and leaves the median
where your usual month is. A category active in half the months or fewer is
better served by a yearly line, so it is suggested as yearly at its last
twelve complete months' total, whatever the lookback. With less history the
total is annualized (`trailing_months` says from how many months, and
`basis` reads `annualized_from_6_months`, say); when all of a category's
activity is older than the last twelve months, the lookback's total is
annualized instead, so a category with activity is never suggested at 0.
Only complete months count, from the first month that starts on or after
your first categorized activity; the month in progress never does, and with
no complete month yet the answer's `note` says so. The monthly cost of active
schedules is a floor, so a new subscription with little history is not
suggested below its price.

## Why there is no rollover

Many budgeting tools carry an unspent or overspent amount into the next
month. Purser does not, because its reports already answer the question
rollover exists for:

- **Cumulative reporting.** Every month view carries each line's year-to-date
  variance, and any range is a prorated report, so "am I ahead or behind
  since January?" is one call, not a balance you have to maintain.
- **Yearly lines.** Spending that is lumpy by nature (insurance, gifts,
  travel, repairs) gets a yearly target, judged year to date, instead of a
  monthly one that rolls forward.

No balance is ever stored, so nothing can drift out of step with the ledger
when you recategorize last month's transactions.

## Pace and state

When the period is the current one, Purser adds what your active schedules
still expect in the line's category (the same occurrences the
[forecast](../../explanation/forecasting/) counts), so a line can be
`projected_over` before the bill lands. The state is deterministic: `over`
when actual exceeds the target, `projected_over` when actual plus the
scheduled bills does, otherwise `on_track`. An income line is `on_track` or
`above_plan`, never over. How far you are from an even pace is reported
alongside for you or your agent to interpret; it never changes the state.

The full semantics are in
[`DESIGN.md`](https://github.com/mlamoure/purser/blob/main/DESIGN.md)
section 3.8.
