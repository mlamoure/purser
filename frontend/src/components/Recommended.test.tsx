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
    ).toBe("A transfer to Savings, its date Dec 19, 2026, bank text DEPOSIT REF 8812, +$300.00");
  });
});

type Match = Parameters<typeof matchWords>[0];
type Line = components["schemas"]["RecordedLineOut"];

const TAXES: Line = { target: "expenses.taxes", amount: "-1400.0000" };
const SAVINGS: Line = { target: "[assets.savings]", amount: "-400.0000" };
const PLACED: components["schemas"]["DifferencePlacementOut"] = {
  amount: "-6.4000",
  more: false,
  against: "scheduled",
  goes: "line",
  target: "income.salary",
  scheduled_amount: "5000.0000",
  new_amount: "4993.6000",
  can_change: true,
  can_keep: true,
};
const paycheck = (over: Partial<Match> = {}): Match => ({
  schedule_name: "Paycheck",
  expected_payee: "Example Payroll",
  expected_description: null,
  expected_date: "2026-12-21",
  expected_row_amount: "3200.0000",
  variance: "-6.4000",
  recorded_category: null,
  recorded_lines: [
    { target: "income.salary", amount: "4993.6000", difference: "-6.4000", scheduled_amount: "5000.0000" },
    TAXES,
    SAVINGS,
  ],
  asks_first: false,
  difference_placement: PLACED,
  ...over,
});

function show(match: Match, amount = "3193.6000") {
  const { container } = render(<RecommendedMatchBody match={match} amount={amount} currency="USD" pathName={name} />);
  return container.firstElementChild as HTMLElement;
}

describe("Recommended match card (#1573, #1836)", () => {
  it("says first where the difference goes, then its line, then how many lines are unchanged", () => {
    const card = show(paycheck());
    expect(card).toHaveTextContent(
      /^Recommended matchPaycheck · scheduled Dec 21, 2026\$6\.40 less than scheduled\. Goes to: SalaryScheduled\+\$3,200\.00This deposit\+\$3,193\.60Difference−\$6\.40Salary\+\$4,993\.60scheduled \+\$5,000\.002 unchanged linesTotal · this deposit\+\$3,193\.60$/,
    );
    // A Detail card holds no controls.
    expect(within(card).queryByRole("button")).toBeNull();
  });

  it("marks a line added for the difference, in its own category or uncategorized", () => {
    const lines = [{ target: "income.salary", amount: "5000.0000" }, TAXES, SAVINGS];
    const added = (target: string) =>
      paycheck({
        recorded_lines: [...lines, { target, amount: "-6.4000", difference: "-6.4000", scheduled_amount: null }],
        difference_placement: { ...PLACED, goes: "added", target, scheduled_amount: null, new_amount: "-6.4000" },
      });
    const { unmount } = render(
      <RecommendedMatchBody match={added("expenses.paycheck_difference")} amount="3193.6000" currency="USD" pathName={name} />,
    );
    expect(screen.getByTestId("changed-line")).toHaveTextContent(/^expenses\.paycheck_difference−\$6\.40Added$/);
    expect(screen.getByText("3 unchanged lines")).toBeInTheDocument();
    unmount();
    const card = show(added("income.uncategorized"));
    expect(card).toHaveTextContent("Goes to: Uncategorized");
    expect(card).not.toHaveTextContent("from —");
  });

  it("still names a line that falls to zero", () => {
    show(
      paycheck({
        recorded_lines: [TAXES, SAVINGS],
        difference_placement: { ...PLACED, scheduled_amount: "6.4000", new_amount: "0.0000" },
      }),
    );
    expect(screen.getByTestId("changed-line")).toHaveTextContent("Salary$0.00scheduled +$6.40");
  });

  it("says a figure from the lines where it is not the scheduled difference", () => {
    const card = show(
      paycheck({
        expected_row_amount: "4700.00",
        variance: "380.00",
        difference_placement: {
          ...PLACED, amount: "480.0000", more: true, against: "lines", goes: "added", target: "income.salary",
          scheduled_amount: null, new_amount: "480.0000",
        },
      }),
      "5080.0000",
    );
    expect(card).toHaveTextContent("$480.00 more than the lines. Goes to: Salary");
    expect(card).toHaveTextContent("Difference+$380.00");
  });

  it("shows no effect and changes no line when the amounts are the same", () => {
    const card = show(
      paycheck({
        variance: "0.0000",
        recorded_lines: [{ target: "income.salary", amount: "5000.0000" }, TAXES, SAVINGS],
        difference_placement: null,
      }),
      "3200.0000",
    );
    expect(card).not.toHaveTextContent(/difference|Goes to/i);
    expect(screen.queryByTestId("changed-line")).toBeNull();
    expect(card).toHaveTextContent(/3 unchanged linesTotal · this deposit\+\$3,200\.00$/);
  });

  it("keeps the short form for one category, for an entry of money out", () => {
    const entry = paycheck({
      schedule_name: null,
      expected_payee: "City Power",
      expected_row_amount: "-90.00",
      variance: "-6.40",
      recorded_category: "expenses.taxes",
      recorded_lines: [],
      difference_placement: {
        ...PLACED, amount: "-6.4000", more: true, goes: "category", target: "expenses.taxes",
        scheduled_amount: null, new_amount: null, can_change: false, can_keep: false,
      },
    });
    const card = show(entry, "-96.40");
    expect(card).toHaveTextContent(
      /^Recommended matchCity Power · Dec 21, 2026\$6\.40 more than expected\.Expected−\$90\.00This payment−\$96\.40Difference−\$6\.40CategoryTaxes$/,
    );
    expect(matchWords(entry, "-96.40", name)).toBe(
      "City Power · Dec 21, 2026. $6.40 more than expected. Expected −$90.00, This payment −$96.40, Difference −$6.40. Category Taxes",
    );
  });

  it("says a schedule that asks will ask", () => {
    const match = paycheck({
      asks_first: true,
      recorded_category: "income.salary",
      difference_placement: { ...PLACED, goes: "ask" },
    });
    const card = show(match);
    expect(card).toHaveTextContent("$6.40 less than scheduled. Asks you where it goes");
    expect(screen.getByTestId("changed-line")).toHaveTextContent("asks you first · scheduled +$5,000.00");
    expect(card).not.toHaveTextContent("Category");
  });

  it("names what the lines leave of the bank amount", () => {
    // Only account lines: no category line can take the difference.
    const match = paycheck({
      asks_first: true,
      recorded_lines: [{ ...SAVINGS, amount: "3200.0000" }],
      difference_placement: { ...PLACED, goes: "left", target: null, scheduled_amount: null, new_amount: null },
    });
    expect(show(match)).toHaveTextContent("Left to place−$6.401 unchanged lineTotal · this deposit+$3,193.60");
  });

  it("says the same to a screen reader, in the same order", () => {
    expect(matchWords(paycheck(), "3193.6000", name)).toBe(
      "Paycheck · scheduled Dec 21, 2026. $6.40 less than scheduled. Goes to: Salary. " +
        "Scheduled +$3,200.00, This deposit +$3,193.60, Difference −$6.40. " +
        "Salary +$4,993.60, scheduled +$5,000.00. 2 unchanged lines. Total +$3,193.60",
    );
  });
});
