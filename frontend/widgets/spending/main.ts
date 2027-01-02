/* Spending widget (issue #76): boots the host bridge and the demo fixture; the
 * rows are drawn by ./view.ts. */

import type { SpendingBaselineResult, SpendingResult } from "../lib/contracts";
import { initWidget } from "../lib/host";
import "../lib/theme.css";
import { render } from "./view";

const DEMO: SpendingBaselineResult = {
  group_by: "category",
  period: "2026-07",
  baseline: "avg_3mo",
  grand_total: "2232.00",
  baseline_total: "1984.00",
  rows: [
    { key: "expenses.dining", amount: "642.00", baseline: "402.00", delta: "240.00", top_payee_mover: { payee: "DoorDash", delta: "198.00", count: 6, baseline_count: 2 } },
    { key: "expenses.groceries", amount: "580.00", baseline: "615.00", delta: "-35.00", top_payee_mover: null },
    { key: "expenses.subscriptions", amount: "412.00", baseline: "407.00", delta: "5.00", top_payee_mover: null },
    { key: "expenses.shopping", amount: "388.00", baseline: "292.00", delta: "96.00", top_payee_mover: { payee: "Amazon", delta: "88.00", count: 5, baseline_count: 3 } },
    { key: "expenses.transport", amount: "210.00", baseline: "198.00", delta: "12.00", top_payee_mover: null },
  ],
  truncated: false,
};

initWidget<SpendingResult>({ name: "spending", demo: DEMO, render });
