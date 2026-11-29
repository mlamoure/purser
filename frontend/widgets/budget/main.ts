/* Budget widget (issue #706): boots the host bridge and the demo fixture;
 * the bar rows are drawn by ./view.ts. Synthetic numbers only. */

import type { BudgetStatusResult } from "../lib/contracts";
import { initWidget } from "../lib/host";
import "../lib/theme.css";
import { render } from "./view";

const DEMO: BudgetStatusResult = {
  budget: { id: "00000000-0000-4000-8000-000000000001", name: "Household", is_active: true },
  view: "month",
  period: "2026-11",
  start: "2026-11-01",
  end: "2026-11-30",
  ledger_day: "2026-11-13",
  paced: true,
  totals: {
    income: { budget: "6200.00", actual: "6350.00" },
    expense: {
      budget: "5400.00",
      actual: "3210.00",
      scheduled_remaining: "640.00",
      left: "1550.00",
      days_remaining: 18,
      per_day: "86.11",
      actual_with_unbudgeted: "3296.40",
    },
    net: { budget: "800.00", actual: "3140.00" },
  },
  yearly_totals: {
    expense: { budget: "1800.00", actual: "1240.00", left: "560.00" },
  },
  lines: [
    { category: "expenses.dining", budget: "450.00", actual: "512.30", left: "-62.30", state: "over", vs_expected: "317.30", ytd_variance: "-140.00" },
    { category: "expenses.utilities", budget: "320.00", actual: "110.00", scheduled_remaining: "240.00", left: "-30.00", state: "projected_over", vs_expected: "-28.67", per_day: "0.00", ytd_variance: "35.00" },
    { category: "expenses.housing", budget: "2400.00", actual: "2400.00", left: "0.00", state: "on_track" },
    { category: "expenses.groceries", budget: "900.00", actual: "187.70", left: "712.30", state: "on_track" },
    { category: "income.salary", kind: "income", budget: "6200.00", actual: "6350.00", left: "-150.00", state: "above_plan" },
  ],
  yearly_lines: [{ category: "expenses.travel", budget: "1800.00", actual: "1240.00", left: "560.00", state: "on_track" }],
  unbudgeted: { total: "86.40", categories: [{ category: "expenses.gifts", actual: "86.40" }], category_count: 1 },
  counts: { lines: 7, over: 1, projected_over: 1, above_plan: 1 },
  truncated: true,
  status_uri: "purser://budget-status/00000000-0000-4000-8000-000000000001/2026-11",
  history_uri: "purser://budget-history/00000000-0000-4000-8000-000000000001/12m",
};

initWidget<BudgetStatusResult>({ name: "budget", demo: DEMO, render });
