import { describe, expect, it } from "vitest";
import { mainSplitLine, splitCard, splitLineGroup, splitLineName, splitSummary } from "./splits";

const NAMES: Record<string, string> = {
  "income.salary": "Salary & wages",
  "expenses.taxes": "Taxes",
  "expenses.groceries": "Groceries",
  "expenses.household": "Household",
  "assets.savings": "Example Savings",
  "assets.retirement": "Example 401(k)",
  "liabilities.loan": "Example Loan",
  "assets.checking": "Checking",
  "assets.hsa": "Example HSA",
  "expenses.clothing": "Clothing",
};
const name = (path: string | null | undefined) => NAMES[path ?? ""] ?? path ?? "";
const line = (target: string, amount: string, unbacked = false) => ({ target, amount, unbacked });

describe("the main line of a split (#1080)", () => {
  it("is the largest positive line on a deposit, however large the deductions", () => {
    const lines = [
      line("[assets.retirement]", "-5000.00"),
      line("income.salary", "4000.00"),
      line("expenses.taxes", "-900.00"),
      line("income.salary", "250.00"),
    ];
    expect(mainSplitLine(lines, "-1650.00")?.amount).toBe("-5000.00");
    expect(mainSplitLine(lines, "2500.00")).toEqual(line("income.salary", "4000.00"));
  });

  it("is the largest negative line on a payment", () => {
    const lines = [
      line("expenses.household", "-40.00"),
      line("expenses.groceries", "-120.50"),
      line("income.salary", "300.00"),
    ];
    expect(mainSplitLine(lines, "139.50")?.target).toBe("income.salary");
    expect(mainSplitLine(lines, "-139.50")?.target).toBe("expenses.groceries");
  });

  it("names an account line by the way the money goes, and reads only account lines alike", () => {
    const lines = [line("[assets.savings]", "-700.00"), line("[liabilities.loan]", "-300.00")];
    const main = mainSplitLine(lines, "-1000.00");
    expect(main?.target).toBe("[assets.savings]");
    expect(splitLineName(main!, name)).toBe("To Example Savings");
    expect(splitLineName(line("[assets.savings]", "50.00"), name)).toBe("From Example Savings");
    expect(splitSummary({ amount: "-1000.00", split_lines: 2, split_brief: lines }, name).label).toBe(
      "To Example Savings +1",
    );
  });

  it("is the largest line when no line runs the row's way", () => {
    const lines = [line("expenses.taxes", "-30.00"), line("expenses.groceries", "-80.00")];
    expect(mainSplitLine(lines, "10.00")?.target).toBe("expenses.groceries");
    expect(mainSplitLine(lines, "0.00")?.target).toBe("expenses.groceries");
  });

  it("labels the row by its main line and the count of the others, every line listed", () => {
    const summary = splitSummary(
      {
        amount: "2500.00",
        split_lines: 3,
        split_brief: [
          line("income.salary", "4000.00"),
          line("expenses.taxes", "-900.00"),
          line("[assets.retirement]", "-600.00"),
        ],
      },
      name,
    );
    expect(summary.label).toBe("Salary & wages +2");
    expect(summary.lines).toBe("Salary & wages $4,000.00; Taxes -$900.00; To Example 401(k) -$600.00");
  });

  it("reads Split (n) when the row came without its lines", () => {
    expect(splitSummary({ amount: "-10.00", split_lines: 2 }, name)).toEqual({ label: "Split (2)", lines: "" });
  });
});

describe("the split card (#1114)", () => {
  const paycheck = [
    line("income.salary", "4000.0000"),
    line("expenses.taxes", "-900.0000"),
    line("[assets.retirement]", "-600.0000", true),
    line("expenses.household", "-250.0000"),
    line("[assets.hsa]", "-150.0000"),
  ];

  it("groups the lines Income, Expenses, Transfers by their target, other categories last", () => {
    expect(["income.salary", "expenses.taxes", "[assets.savings]", "equity.split_clearing"].map(splitLineGroup)).toEqual([
      "income",
      "expenses",
      "transfers",
      "other",
    ]);
    const card = splitCard({ split_brief: paycheck, split_account_path: "assets.checking" }, name)!;
    expect(card.count).toBe(5);
    expect(card.groups.map((g) => [g.title, g.subtotal])).toEqual([
      ["Income", "4000.0000"],
      ["Expenses", "-1150.0000"],
      ["Transfers", "-750.0000"],
    ]);
    // Largest first within a group, by size, whatever the sign.
    expect(card.groups[1].lines.map((l) => l.name)).toEqual(["Taxes", "Household"]);
    expect(card.groups[2].lines.map((l) => [l.name, l.waiting])).toEqual([
      ["To Example 401(k)", true],
      ["To Example HSA", false],
    ]);
    // Grouped: no shares.
    expect(card.groups.flatMap((g) => g.lines).every((l) => l.share === null)).toBe(true);
  });

  it("totals the lines exactly, as the bank amount on the split's own account", () => {
    const deposit = splitCard({ split_brief: paycheck, split_account_path: "assets.checking" }, name)!;
    expect(deposit.total).toBe("2100.0000");
    expect(deposit.totalLabel).toBe("Deposited to Checking");
    const payment = splitCard(
      { split_brief: [line("expenses.groceries", "-0.10"), line("expenses.household", "-0.20")], split_account_path: "assets.checking" },
      name,
    )!;
    // 0.1 + 0.2 on floats is 0.30000000000000004; the card's sum is exact.
    expect(payment.total).toBe("-0.30");
    expect(payment.totalLabel).toBe("Paid from Checking");
  });

  it("shows each line's share instead of groups when every line is of one kind", () => {
    const card = splitCard(
      {
        split_brief: [
          line("expenses.household", "-58.90"),
          line("expenses.groceries", "-132.48"),
          line("expenses.clothing", "-23.25"),
        ],
        split_account_path: "assets.checking",
      },
      name,
    )!;
    expect(card.groups).toHaveLength(1);
    expect(card.groups[0].lines.map((l) => [l.name, l.share])).toEqual([
      ["Groceries", 62],
      ["Household", 27],
      ["Clothing", 11],
    ]);
    // A line running against the total has no meaningful share.
    const refund = splitCard(
      { split_brief: [line("expenses.groceries", "-100.00"), line("expenses.household", "20.00")], split_account_path: "assets.checking" },
      name,
    )!;
    expect(refund.groups[0].lines.every((l) => l.share === null)).toBe(true);
  });

  it("marks the line of the account the row is seen from", () => {
    const card = splitCard({ split_brief: paycheck, split_account_path: "assets.checking" }, name, "assets.retirement")!;
    expect(card.groups.flatMap((g) => g.lines).filter((l) => l.thisAccount).map((l) => l.name)).toEqual([
      "To Example 401(k)",
    ]);
    expect(card.totalLabel).toBe("Deposited to Checking");
  });

  it("is null for a row whose lines did not come with it", () => {
    expect(splitCard({ split_account_path: "assets.checking" }, name)).toBeNull();
  });

  it("tells a screen reader which account line is still waiting for its bank transaction", () => {
    const summary = splitSummary({ amount: "2100.00", split_lines: 5, split_brief: paycheck }, name);
    expect(summary.lines).toContain("To Example 401(k) -$600.00 (waiting for its bank transaction)");
    expect(summary.lines).toMatch(/To Example HSA -\$150\.00$/);
  });
});

it("gives a split's card each line's own tags (#1728)", () => {
  const tags = [{ id: "t-1", name: "Gift", color: "pink" as const }];
  const split_brief = [{ ...line("expenses.household", "-40.00"), tags }, line("expenses.groceries", "-60.00")];
  const card = splitCard({ split_brief, split_account_path: "assets.checking" }, name)!;
  const lines = card.groups.flatMap((group) => group.lines);
  expect(lines.map((l) => [l.name, l.tags])).toEqual(expect.arrayContaining([["Household", tags], ["Groceries", []]]));
});
