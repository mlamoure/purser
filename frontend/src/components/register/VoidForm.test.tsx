import { describe, expect, it } from "vitest";
import type { components } from "../../api/schema";
import { canVoid } from "./VoidForm";

type TransactionOut = components["schemas"]["TransactionOut"];

const row = (over: Partial<TransactionOut> = {}): TransactionOut => ({
  id: "tx-1",
  date: "2026-11-12",
  payee: null,
  description: "Reconciliation adjustment",
  status: "posted",
  origin: "system",
  amount: "120.0000",
  balance: "220.0000",
  account_path: "assets.checking",
  category_path: "expenses.reconciliation_adjustments",
  transfer_account_path: null,
  is_transfer: false,
  has_linked_originals: false,
  transfer_editable: false,
  needs_review: false,
  schedule_id: null,
  schedule_pinned: false,
  split_lines: 0,
  split_unbacked: false,
  clearing_marked: false,
  securities_trade: false,
  securities_trade_locked: false,
  balance_adjustment: false,
  value_change: false,
  money_put_in: false,
  starting_balance: false,
  opening_balance: false,
  created_at: "2026-11-12T12:00:00Z",
  ...over,
});

describe("canVoid (#914, decision 198)", () => {
  it("offers Void on a reconciliation adjustment, accepted or still in review", () => {
    expect(canVoid(row({ needs_review: true, review_reason: "reconciliation_adjustment" }))).toBe(true);
    expect(canVoid(row())).toBe(true);
  });

  it("still leaves an asset's or a loan's adjustment to its own undo", () => {
    expect(canVoid(row({ value_change: true }))).toBe(false);
  });

  it("voids a pending row whoever entered it (#1186)", () => {
    for (const origin of ["import", "human", "agent"])
      expect(canVoid(row({ status: "pending", origin, category_path: "expenses.groceries" }))).toBe(true);
  });
});
