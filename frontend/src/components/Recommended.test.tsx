import { describe, expect, it } from "vitest";
import { copiedFrom, matchWords, splitWords, transferWords } from "./Recommended";

const name = (path: string | null | undefined) =>
  ({ "income.salary": "Salary", "expenses.taxes": "Taxes", "assets.savings": "Savings" })[path ?? ""] ?? String(path);

describe("Recommended previews in words (#1486)", () => {
  it("says where a split was copied from", () => {
    expect(copiedFrom({ date: "2026-11-19", amount: "4198.10", payee: "Acme Payroll" })).toBe(
      "Copied from your Nov 19, 2026 split of Acme Payroll ($4,198.10)",
    );
    expect(copiedFrom({ schedule: "Acme Payroll", amount: "1.00" })).toBe("Copied from the schedule Acme Payroll");
  });

  it("reads a split's lines, its total and its source", () => {
    const lines = [
      { target: "income.salary", amount: "3000.00" },
      { target: "expenses.taxes", amount: "-450.00" },
      { target: "[assets.savings]", amount: "-100.00" },
    ];
    expect(splitWords(lines, { schedule: "Acme Payroll" }, name)).toBe(
      "Lines: Salary +$3,000.00, Taxes −$450.00, To Savings −$100.00. total +$2,450.00. Copied from the schedule Acme Payroll",
    );
  });

  it("reads a match: what it settles, the category and the difference", () => {
    expect(
      matchWords(
        {
          schedule_name: null,
          expected_payee: "City Power",
          expected_description: null,
          expected_date: "2026-11-10",
          expected_amount: "-90.00",
          variance: "0.0000",
          expected_category: "expenses.taxes",
          expected_lines: [],
        },
        name,
      ),
    ).toBe("Settles City Power, expected Nov 10, 2026, −$90.00, category Taxes");
  });

  it("reads a transfer's other side with its own amount", () => {
    expect(
      transferWords({ direction: "to", account: "Savings", date: "2026-12-19", text: "DEPOSIT REF 8812", amount: "300.00" }),
    ).toBe("A transfer to Savings, its row Dec 19, 2026, bank text DEPOSIT REF 8812, +$300.00");
  });
});
