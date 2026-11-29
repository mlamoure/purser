/* The attention widget's synthetic fixture (#720): every kind of card, an
 * action that needs a category, one that needs a bank row, and a kind the
 * widget does not know. Decimal strings only; nothing real (guardrail 1/7). */

import type { NeedsAttentionResult } from "../lib/contracts";

const BASE = "https://purser.example.com";
const id = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const card = (group: string, n: number) => `${BASE}/?attention=${group}&card=${id(n)}`;
const decide = (n: number, label: string, decision: string, scope?: string) => ({
  label,
  tool: "decide_suggestion",
  arguments: { suggestion_id: id(n), decision, ...(scope ? { reject_scope: scope } : {}) },
});

export const DEMO: NeedsAttentionResult = {
  total: 7,
  agent_pending: 0,
  groups: [
    {
      key: "late_bills",
      title: "Scheduled transactions not seen",
      count: 1,
      url: `${BASE}/?attention=late_bills`,
      items: [
        {
          id: id(1),
          payee: "Example Water Co",
          account: "Checking",
          amount: "-64.00",
          date: "2026-11-24",
          aging_days: 4,
          url: card("late_bills", 1),
          actions: [
            { label: "Mark paid", tool: "match", arguments: { expected_id: id(1) }, needs: ["posted_id"] },
            { label: "Skip", tool: "skip_instance", arguments: { transaction_id: id(1) } },
          ],
        },
      ],
    },
    {
      key: "match",
      title: "Confirm scheduled transactions",
      count: 1,
      url: `${BASE}/?attention=match`,
      items: [
        {
          id: id(2),
          headline: "Example Power: -95.00 on 2026-11-25 against -88.00 scheduled 2026-11-22 on Checking — 7.00 more than scheduled",
          url: card("match", 2),
          actions: [decide(2, "Confirm", "accept"), decide(2, "Not this one", "reject")],
        },
      ],
    },
    {
      key: "schedule",
      title: "Suggested scheduled transactions",
      count: 2,
      url: `${BASE}/?attention=schedule`,
      items: [
        {
          id: id(3),
          headline: "Example Streaming: monthly -15.99 on Checking",
          url: card("schedule", 3),
          actions: [
            decide(3, "Create scheduled transaction", "accept"),
            decide(3, "Snooze 30d", "snooze"),
            decide(3, "Reject this one", "reject"),
            decide(3, "Never for this payee", "reject", "counterparty"),
          ],
        },
      ],
      more: { tool: "list_suggestions", arguments: { kind: "schedule", sort: "oldest", offset: 1 } },
    },
    {
      key: "loyalty_offer",
      title: "Loyalty offer",
      count: 1,
      url: `${BASE}/?attention=loyalty_offer`,
      items: [
        { id: id(4), headline: "A kind this widget does not know yet, on Card", url: card("loyalty_offer", 4), actions: [] },
      ],
    },
    {
      key: "review",
      title: "Transactions that need review",
      count: 2,
      url: `${BASE}/?attention=review`,
      items: [
        {
          id: id(5),
          reason: "uncategorized",
          account: "Card",
          date: "2026-11-26",
          payee: "Example Market",
          amount: "-42.18",
          category: "expenses.uncategorized",
          url: `${BASE}/?attention=review&account=${id(9)}&transaction=${id(5)}`,
          actions: [
            { label: "Set category", tool: "update_transaction", arguments: { transaction_id: id(5) }, needs: ["category"] },
          ],
        },
        {
          id: id(6),
          reason: "reconciliation_adjustment",
          account: "Savings",
          date: "2026-11-27",
          description: "Reconciliation adjustment",
          amount: "12.34",
          category: "expenses.reconciliation_adjustments",
          url: `${BASE}/?attention=review&account=${id(8)}&transaction=${id(6)}`,
          actions: [
            { label: "Accept", tool: "accept_reconciliation_adjustment", arguments: { transaction_id: id(6) } },
            { label: "Set category", tool: "update_transaction", arguments: { transaction_id: id(6) }, needs: ["category"] },
          ],
        },
      ],
      by_reason: { uncategorized: 1, reconciliation_adjustments: 1 },
      agent_pending: 0,
      accounts: [],
    },
  ],
  truncated: false,
};
