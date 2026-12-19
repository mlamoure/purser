/* The attention widget's synthetic fixture (#720, #750): a type at every
 * level, a merged type, an action that needs a category, a late bill with
 * its actions (#1188: one needs a bank row, one a date, two need nothing)
 * and an unmatched entry, split entries with a supported combination (#1186), a kind the
 * widget does not know and uncategorized rows with both numbers, by account.
 * Decimal strings only; nothing real (guardrail 1/7). */

import type { NeedsAttentionResult } from "../lib/contracts";

const BASE = "https://purser.example.com";
const id = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const page = (type: string) => `${BASE}/needs-attention?type=${type}`;
const card = (type: string, n: number) => `${page(type)}&card=${id(n)}`;
const decide = (n: number, label: string, decision: string, scope?: string) => ({
  label,
  tool: "decide_suggestion",
  arguments: { suggestion_id: id(n), decision, ...(scope ? { reject_scope: scope } : {}) },
});

export const DEMO: NeedsAttentionResult = {
  total: 7,
  levels: [
    { key: "problem", title: "Problems", help: "Something may be wrong. Check these first.", count: 3, counted: 3 },
    { key: "decide", title: "To decide", help: "Waiting for your decision. These count toward the total.", count: 7, counted: 4 },
    { key: "recommended", title: "Recommendations", help: "Optional. Things Purser could do for you from now on.", count: 2, counted: 0 },
  ],
  groups: [
    {
      key: "late_bills",
      title: "Late bills",
      help: "Planned payments, deposits and transfers past their date with nothing recorded for them yet. Find the payment or say what happened.",
      level: "problem",
      count: 1,
      counted: 1,
      url: page("late_bills"),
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
            { label: "Find payment", tool: "match", arguments: { expected_id: id(1) }, needs: ["posted_id"] },
            { label: "Change expected date", tool: "reschedule_expected", arguments: { transaction_id: id(1) }, needs: ["date"] },
            { label: "Skip this payment", tool: "skip_instance", arguments: { transaction_id: id(1) } },
            { label: "Remind me tomorrow", tool: "remind_tomorrow", arguments: { transaction_id: id(1) } },
          ],
        },
      ],
    },
    {
      key: "unmatched_entries",
      title: "Unmatched entries",
      help: "Entries you recorded that no bank transaction has matched, 2 days past the entry match window. Find the transaction or correct the entry.",
      level: "problem",
      count: 1,
      counted: 1,
      url: page("unmatched_entries"),
      items: [
        {
          id: id(14),
          payee: "Corner Hardware",
          account: "Checking",
          amount: "-23.40",
          date: "2026-11-19",
          aging_days: 9,
          url: card("unmatched_entries", 14),
          actions: [
            { label: "Find transaction", tool: "match", arguments: { expected_id: id(14) }, needs: ["posted_id"] },
          ],
        },
      ],
    },
    {
      key: "reconciliation_adjustments",
      title: "Reconciliation adjustments",
      help: "A reconcile posted a difference nobody has explained or accepted.",
      level: "problem",
      count: 1,
      counted: 1,
      url: page("reconciliation_adjustments"),
      items: [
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
      accounts: [{ id: id(8), name: "Savings", count: 1, url: `${BASE}/?attention=review&account=${id(8)}` }],
    },
    {
      key: "payment_variations",
      title: "Confirm matches",
      help: "A bank transaction may be a scheduled payment: check its amount, its date or its payee against the plan.",
      level: "decide",
      count: 1,
      counted: 1,
      url: page("payment_variations"),
      items: [
        {
          id: id(2),
          kind: "match",
          headline: "Example Power: -95.00 on 2026-11-25 against -88.00 scheduled 2026-11-22 on Checking — 7.00 more than scheduled",
          url: card("payment_variations", 2),
          actions: [decide(2, "Confirm match", "accept"), decide(2, "Not this one", "reject")],
        },
      ],
      kinds: { match: 1, price_change: 0 },
    },
    {
      key: "split_entries",
      title: "Split entries to merge",
      help: "A bank row that equals several split lines counted before it came. Review them and merge the row with the lines it covers.",
      level: "decide",
      count: 1,
      counted: 1,
      url: page("split_entries"),
      items: [
        {
          id: id(10),
          account: "Example 401(k)",
          combinations: [
            {
              row: {
                transaction_id: id(11),
                date: "2026-11-16",
                amount: "600.00",
                status: "posted",
                description: "EXAMPLE PLAN CONTRIBUTION",
              },
              entries: [
                { transaction_id: id(12), line: 1, date: "2026-11-14", payee: "EXAMPLE PAYROLL", amount: "400.00", days_from_row: -2 },
                { transaction_id: id(13), line: 2, date: "2026-11-14", payee: "EXAMPLE PAYROLL", memo: "Bonus", amount: "200.00", days_from_row: -2 },
              ],
              total: "600.00",
              difference: "0.00",
              same_payee: true,
            },
          ],
          url: card("split_entries", 10),
          actions: [
            { label: "Merge", tool: "merge_split_entries", arguments: { account: id(10) }, needs: ["entries", "row_ids"] },
          ],
        },
      ],
    },
    {
      key: "uncategorized",
      title: "Uncategorized transactions",
      help: "Bank transactions with no category. Only recent ones count toward the total; every one stays listed.",
      level: "decide",
      count: 4,
      counted: 1,
      days: 90,
      url: page("uncategorized"),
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
      ],
      more: { tool: "review_batch", arguments: { limit: 25 } },
      accounts: [{ id: id(9), name: "Card", count: 4, url: `${BASE}/?attention=review&account=${id(9)}` }],
    },
    {
      key: "loyalty_offer",
      title: "Loyalty offer",
      help: "Suggestions of a kind this version of Purser has no heading for yet.",
      level: "decide",
      count: 1,
      counted: 1,
      url: page("loyalty_offer"),
      items: [
        { id: id(4), kind: "loyalty_offer", headline: "A kind this widget does not know yet, on Card", url: card("loyalty_offer", 4), actions: [] },
      ],
      kinds: { loyalty_offer: 1 },
    },
    {
      key: "recommended_schedules",
      title: "Recommended scheduled transactions",
      help: "Repeating payments Purser found, to add to your forecast.",
      level: "recommended",
      count: 2,
      counted: 0,
      url: page("recommended_schedules"),
      items: [
        {
          id: id(3),
          kind: "schedule",
          headline: "Example Streaming: monthly -15.99 on Checking",
          url: card("recommended_schedules", 3),
          actions: [
            decide(3, "Create scheduled transaction", "accept"),
            decide(3, "Snooze 30d", "snooze"),
            decide(3, "Reject this one", "reject"),
            decide(3, "Never for this payee", "reject", "counterparty"),
          ],
        },
      ],
      kinds: { schedule: 2 },
      more: { tool: "list_suggestions", arguments: { kind: "schedule", sort: "oldest", offset: 1 } },
    },
  ],
  truncated: false,
};
