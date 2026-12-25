import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it } from "vitest";
import { apiMock, mockApi, ok } from "../../test/api";
import { accountOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import ScheduleLines, { type LinesState, linesBody, linesProblem } from "./ScheduleLines";

const category = (name: string, path: string, type = "category_expense") =>
  accountOut({ id: `c-${path}`, name, path, type, is_virtual: true });

function names() {
  mockApi({
    "GET /categories": ok([
      category("Salary", "income.salary", "category_income"),
      category("Taxes", "expenses.taxes"),
      category("Bonus", "income.bonus", "category_income"),
    ]),
    "GET /accounts": ok([
      accountOut({ id: "a-1", name: "Checking", path: "assets.checking" }),
      accountOut({ id: "a-2", name: "Savings", path: "assets.savings", type: "savings" }),
      accountOut({ id: "a-3", name: "Loan", path: "liabilities.example_loan", type: "loan" }),
    ]),
  });
}

const PAYCHECK: LinesState = {
  lines: [
    { category: "income.salary", amount: "4000.00", memo: "Gross pay" },
    { category: "expenses.taxes", amount: "-900.00", memo: "" },
    { category: "[assets.savings]", amount: "-600.00", memo: "" },
  ],
  on_difference: "line",
  difference_target: "",
};

function Harness({ initial, amount = "2500.00" }: { initial: LinesState; amount?: string }) {
  const [state, setState] = useState(initial);
  return (
    <>
      <ScheduleLines
        state={state}
        onChange={setState}
        account="assets.checking"
        payee="Acme Payroll"
        amount={amount}
        amountType="fixed"
      />
      <pre data-testid="body">{JSON.stringify(linesBody(state))}</pre>
    </>
  );
}

const body = () => JSON.parse(screen.getByTestId("body").textContent ?? "{}");

describe("ScheduleLines", () => {
  it("offers to split a schedule with no lines, two empty lines at a time", async () => {
    names();
    const user = userEvent.setup();
    renderWithProviders(<Harness initial={{ lines: [], on_difference: "line", difference_target: "" }} />);
    await user.click(screen.getByRole("button", { name: "Split…" }));
    expect(screen.getAllByRole("textbox", { name: /amount/ })).toHaveLength(2);
    expect(screen.getByText("Each line needs a category or account and an amount.")).toBeInTheDocument();
  });

  it("closes the box and drops the lines with Remove split", async () => {
    names();
    const user = userEvent.setup();
    renderWithProviders(<Harness initial={PAYCHECK} />);
    expect(screen.getByRole("group", { name: "Split" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Add a line" }));
    expect(screen.getAllByRole("textbox", { name: /amount/ })).toHaveLength(4);
    await user.click(screen.getByRole("button", { name: "Remove split" }));
    expect(screen.queryByRole("group", { name: "Split" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Split…" })).toHaveFocus();
    expect(body().lines).toEqual([]);
  });

  it("shows the lines, their total beside the schedule's amount, and the difference rule", async () => {
    names();
    const user = userEvent.setup();
    renderWithProviders(<Harness initial={PAYCHECK} amount="2400.00" />);
    expect(screen.getByRole("status")).toHaveTextContent(/add up to .*2,500\.00.*expects .*2,400\.00/);
    await user.selectOptions(screen.getByLabelText("When the amount differs"), "category");
    expect(screen.getByText("Choose the category the difference goes to.")).toBeInTheDocument();
    await user.selectOptions(screen.getByLabelText("When the amount differs"), "ask");
    expect(body()).toMatchObject({ on_difference: "ask", difference_target: null });
    expect(body().lines[0]).toEqual({ category: "income.salary", amount: "4000.00", memo: "Gross pay" });
  });

  it("names the line that takes the difference", async () => {
    names();
    const user = userEvent.setup();
    renderWithProviders(<Harness initial={PAYCHECK} />);
    const controls = screen.getAllByRole("checkbox", { name: "Takes the difference" });
    expect(controls).toHaveLength(2);
    await user.click(controls[1]);
    expect(body().lines[1]).toMatchObject({
      category: "expenses.taxes", takes_difference: true,
    });
  });

  it("marks the two payment lines while sending their original amounts", async () => {
    names();
    const user = userEvent.setup();
    const initial: LinesState = {
      lines: [
        { category: "[liabilities.example_loan]", amount: "-1200", memo: "" },
        { category: "expenses.interest", amount: "-300", memo: "" },
        { category: "expenses.escrow", amount: "-200", memo: "" },
      ],
      on_difference: "line",
      difference_target: "",
    };
    renderWithProviders(<Harness initial={initial} amount="-1700" />);
    await user.click(await screen.findByRole("checkbox", { name: "Line 1 from the loan's terms" }));
    expect(screen.getByText("Mark the loan account and its interest category.")).toBeInTheDocument();
    await user.click(screen.getByRole("checkbox", { name: "Line 2 from the loan's terms" }));
    expect(body().lines).toEqual([
      { category: "[liabilities.example_loan]", amount: "-1200", memo: null, from_loan_terms: true },
      { category: "expenses.interest", amount: "-300", memo: null, from_loan_terms: true },
      { category: "expenses.escrow", amount: "-200", memo: null },
    ]);
  });

  it("takes the lines of one of the payee's split transactions", async () => {
    names();
    mockApi({
      "GET /transactions": ok({
        items: [
          { id: "t-plain", date: "2026-11-15", amount: "2500.00", split_lines: 0 },
          { id: "t-split", date: "2026-11-01", amount: "2480.00", split_lines: 2 },
        ],
      }),
      "GET /transactions/{tx_id}": ok({
        split: {
          account_path: "assets.checking",
          lines: [
            { target: "income.salary", amount: "3000.00", memo: null },
            { target: "expenses.taxes", amount: "-520.00", memo: "Federal" },
          ],
        },
      }),
    });
    const user = userEvent.setup();
    renderWithProviders(<Harness initial={PAYCHECK} />);
    await user.click(screen.getByRole("button", { name: "Use a transaction's split…" }));
    const pick = await screen.findByRole("button", { name: /2 lines/ });
    expect(screen.queryByRole("button", { name: /0 lines/ })).not.toBeInTheDocument();
    await user.click(pick);
    await waitFor(() =>
      expect(body().lines).toEqual([
        { category: "income.salary", amount: "3000.00", memo: null },
        { category: "expenses.taxes", amount: "-520.00", memo: "Federal" },
      ]),
    );
    expect(apiMock.GET).toHaveBeenCalledWith("/transactions", {
      params: { query: { account: "assets.checking", payee: "Acme Payroll", limit: 50 } },
    });
  });

  it("checks what it sends", () => {
    expect(linesProblem({ ...PAYCHECK, lines: PAYCHECK.lines.slice(0, 1) })).toBe(
      "A split needs two or more lines.",
    );
    expect(linesProblem(PAYCHECK)).toBeNull();
    expect(linesProblem({ lines: [], on_difference: "category", difference_target: "" })).toBeNull();
  });
});
