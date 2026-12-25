import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { components } from "../api/schema";
import { copiedFrom, matchWords, RecommendedMatchBody, splitWords, transferWords } from "./Recommended";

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

  it("reads a transfer's other side with its own amount", () => {
    expect(
      transferWords({ direction: "to", account: "Savings", date: "2026-12-19", text: "DEPOSIT REF 8812", amount: "300.00" }),
    ).toBe("A transfer to Savings, its row Dec 19, 2026, bank text DEPOSIT REF 8812, +$300.00");
  });
});

type Match = Parameters<typeof matchWords>[0];
type Line = components["schemas"]["RecordedLineOut"];

const TAXES: Line = { target: "expenses.taxes", amount: "-1400.0000" };
const SAVINGS: Line = { target: "[assets.savings]", amount: "-400.0000" };
const paycheck = (over: Partial<Match> = {}): Match => ({
  schedule_name: "Paycheck",
  expected_payee: "Example Payroll",
  expected_description: null,
  expected_date: "2026-12-21",
  expected_row_amount: "3200.0000",
  variance: "-5.2200",
  recorded_category: null,
  recorded_lines: [
    { target: "income.salary", amount: "4994.7800", difference: "-5.2200", scheduled_amount: "5000.0000" },
    TAXES,
    SAVINGS,
  ],
  asks_first: false,
  ...over,
});

function show(match: Match, amount = "3194.7800") {
  const { container } = render(<RecommendedMatchBody match={match} amount={amount} currency="USD" pathName={name} />);
  return container.firstElementChild as HTMLElement;
}

describe("Recommended match card (#1573)", () => {
  it("tints the line that takes the difference, with its scheduled amount struck through", () => {
    const card = show(paycheck());
    expect(card).toHaveTextContent("Recommended matchPaycheck · scheduled Dec 21, 2026");
    expect(card).toHaveTextContent("Scheduled+$3,200.00This deposit+$3,194.78Difference−$5.22");
    const line = screen.getByTestId("changed-line");
    expect(line).toHaveTextContent("Salary+$4,994.78difference −$5.22+$5,000.00");
    expect(within(line).getByText("+$5,000.00").tagName).toBe("S");
    expect(card).toHaveTextContent("Recorded asIncome+$4,994.78");
    expect(card).toHaveTextContent("Expenses−$1,400.00Taxes−$1,400.00Transfers−$400.00To Savings−$400.00");
    expect(card).toHaveTextContent(/Total · this deposit\+\$3,194\.78$/);
    // Figures and tags only: the split's own words stay off a match's card.
    expect(card).not.toHaveTextContent(/Recommended split|Copied from|asks you first|Left to place/);
  });

  it("tints a line added for the difference; the scheduled lines keep their amounts", () => {
    const card = show(
      paycheck({
        recorded_lines: [
          { target: "income.salary", amount: "5000.0000" },
          TAXES,
          SAVINGS,
          { target: "expenses.paycheck_difference", amount: "-5.2200", difference: "-5.2200", scheduled_amount: null },
        ],
      }),
    );
    expect(screen.getByTestId("changed-line")).toHaveTextContent("expenses.paycheck_difference−$5.22added line");
    expect(card).toHaveTextContent("Salary+$5,000.00");
    expect(card.querySelector("s")).toBeNull();
  });

  it("shows no difference and tints nothing when the amounts are the same", () => {
    const card = show(
      paycheck({
        variance: "0.0000",
        recorded_lines: [{ target: "income.salary", amount: "5000.0000" }, TAXES, SAVINGS],
      }),
      "3200.0000",
    );
    expect(card).not.toHaveTextContent(/difference/i);
    expect(screen.queryByTestId("changed-line")).toBeNull();
    expect(card).toHaveTextContent(/Total · this deposit\+\$3,200\.00$/);
  });

  it("shows one category under the figures, for an entry of money out", () => {
    const entry = paycheck({
      schedule_name: null,
      expected_payee: "City Power",
      expected_row_amount: "-90.00",
      variance: "-6.40",
      recorded_category: "expenses.taxes",
      recorded_lines: [],
    });
    const card = show(entry, "-96.40");
    expect(card).toHaveTextContent(
      /^Recommended matchCity Power · Dec 21, 2026Expected−\$90\.00This payment−\$96\.40Difference−\$6\.40CategoryTaxes$/,
    );
    expect(matchWords(entry, "-96.40", name)).toBe(
      "City Power · Dec 21, 2026. Expected −$90.00, This payment −$96.40, Difference −$6.40. Category Taxes",
    );
  });

  it("totals a payment as this payment", () => {
    const card = show(
      paycheck({
        expected_row_amount: "-1800.0000",
        variance: null,
        recorded_lines: [TAXES, SAVINGS],
      }),
      "-1800.0000",
    );
    expect(card).toHaveTextContent(/Total · this payment−\$1,800\.00$/);
  });

  it("tags the lines of a schedule that asks when the amount differs", () => {
    const match = paycheck({ asks_first: true, recorded_category: "income.salary" });
    const card = show(match);
    expect(card).toHaveTextContent("Recorded asasks you firstIncome");
    expect(card).not.toHaveTextContent("Category");
    expect(matchWords(match, "3194.7800", name)).toContain("Recorded as (asks you first): Salary");
  });

  it("names what the lines leave of the bank amount", () => {
    // Only account lines: no category line can take the difference.
    const match = paycheck({ asks_first: true, recorded_lines: [{ ...SAVINGS, amount: "3200.0000" }] });
    expect(show(match)).toHaveTextContent("Left to place−$5.22Total · this deposit+$3,194.78");
  });

  it("says the same to a screen reader", () => {
    expect(matchWords(paycheck(), "3194.7800", name)).toBe(
      "Paycheck · scheduled Dec 21, 2026. Scheduled +$3,200.00, This deposit +$3,194.78, Difference −$5.22. " +
        "Recorded as: Salary +$4,994.78 (difference −$5.22, scheduled +$5,000.00), Taxes −$1,400.00, " +
        "To Savings −$400.00. Total +$3,194.78",
    );
    expect(
      matchWords(paycheck({ recorded_lines: [{ ...TAXES, difference: "-1400.00", scheduled_amount: null }] }), "-1400.0000", name),
    ).toContain("Taxes −$1,400.00 (added line)");
  });
});
