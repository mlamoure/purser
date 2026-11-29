/* Digest widget (issue #77): the compact receipt behind the agent's morning
 * brief — one icon line per material item. Entity drill goes through the
 * host (get_transaction / model context); no other interactivity. The lines
 * are drawn by ./view.ts. Synthetic numbers only. */

import { initWidget } from "../lib/host";
import "../lib/theme.css";
import { render, type WhatsNewResult } from "./view";

const DEMO: WhatsNewResult = {
  cursor: "evt-demo",
  transactions: {
    count: 2,
    total: "96.40",
    notable: [{ payee: "Whole Foods", amount: "-61.15", transaction_id: "t-1" }],
    truncated: false,
  },
  matches: [{ name: "Mortgage", amount: "-2400.00", variance: "0.00", match_id: "m-1" }],
  matches_truncated: false,
  price_changes: [{ payee: "YouTube Premium", delta: "2.00", schedule_id: "s-1" }],
  price_changes_truncated: false,
  forecast_flags: [{ account: "assets.checking", low: "-142.00", date: "2026-07-19" }],
  upcoming: { count: 3, total: "1042.39", items: [], truncated: false },
  sync: { failures: 0 },
  budget: {
    count: 1,
    lines: [
      {
        category: "expenses.dining",
        period: "2026-07",
        level: "over",
        budget: "300.00",
        actual: "342.18",
        scheduled_remaining: "0.00",
        overage: "42.18",
        budget_id: "00000000-0000-4000-8000-000000000001",
      },
    ],
    truncated: false,
  },
  events_truncated: false,
};

initWidget<WhatsNewResult>({ name: "digest", demo: DEMO, render });
