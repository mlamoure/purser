import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it } from "vitest";
import { apiMock, mockApi, ok } from "../../test/api";
import { accountOut, brief, tagOut } from "../../test/fixtures";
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

const WORK = brief(tagOut("Work"));
const LAKE = tagOut("Lake house");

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
    expect(body().lines[0]).toEqual({ category: "income.salary", amount: "4000.00", memo: "Gross pay", tags: [] });
  });

  it("leaves a new split's difference uncategorized unless someone chooses (#1838)", async () => {
    names();
    const user = userEvent.setup();
    renderWithProviders(<Harness initial={{ ...PAYCHECK, on_difference: "" }} />);
    const rule = screen.getByLabelText("When the amount differs");
    expect(rule).toHaveDisplayValue("Leave it uncategorized");
    expect(within(rule).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "Leave it uncategorized",
      "Add it to a line",
      "Put it in its own category",
      "Ask me",
    ]);
    expect(screen.queryByRole("checkbox", { name: "Takes the difference" })).not.toBeInTheDocument();
    // Untouched, the server's default decides.
    expect(body()).not.toHaveProperty("on_difference");
    expect(body()).not.toHaveProperty("difference_target");
    await user.selectOptions(rule, "line");
    await user.selectOptions(rule, "uncategorized");
    expect(body()).toMatchObject({ on_difference: "uncategorized", difference_target: null });
  });

  it("keeps a new loan payment's difference on its interest line (#1838)", () => {
    names();
    renderWithProviders(
      <Harness
        initial={{
          lines: [
            { category: "[liabilities.example_loan]", amount: "-1200", memo: "", fromLoanTerms: true },
            { category: "expenses.interest", amount: "-300", memo: "", fromLoanTerms: true },
          ],
          on_difference: "",
          difference_target: "",
        }}
        amount="-1500"
      />,
    );
    expect(screen.getByLabelText("When the amount differs")).toHaveDisplayValue("Add it to a line");
    expect(screen.getByText(/The interest line takes the difference/)).toBeInTheDocument();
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
      { category: "[liabilities.example_loan]", amount: "-1200", memo: null, from_loan_terms: true, tags: [] },
      { category: "expenses.interest", amount: "-300", memo: null, from_loan_terms: true, tags: [] },
      { category: "expenses.escrow", amount: "-200", memo: null, tags: [] },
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
            { target: "expenses.taxes", amount: "-520.00", memo: "Federal", tags: [WORK] },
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
        { category: "income.salary", amount: "3000.00", memo: null, tags: [] },
        { category: "expenses.taxes", amount: "-520.00", memo: "Federal", tags: [WORK.id] },
      ]),
    );
    expect(apiMock.GET).toHaveBeenCalledWith("/transactions", {
      params: { query: { account: "assets.checking", payee: "Acme Payroll", limit: 50 } },
    });
  });

  it("gives each line its own tags, and keeps a typed one on its line when another goes (#1728)", async () => {
    names();
    mockApi({ "GET /tags": ok([LAKE, WORK]) });
    const user = userEvent.setup();
    const [salary, taxes, savings] = PAYCHECK.lines;
    renderWithProviders(
      <Harness
        initial={{ ...PAYCHECK, lines: [{ key: 1, ...salary, tags: [WORK] }, { key: 2, ...taxes }, { key: 3, ...savings }] }}
      />,
    );
    const field = (n: number) => screen.getByRole("combobox", { name: `Line ${n} tags` });
    await user.type(field(2), "lake");
    await user.click(await screen.findByRole("option", { name: "Lake house" }));
    expect(body().lines.map((l: { tags: string[] }) => l.tags)).toEqual([[WORK.id], [LAKE.id], []]);
    await user.type(field(3), "wor");
    await user.click(screen.getByRole("button", { name: "Remove line 1" }));
    expect(field(1)).toHaveValue("");
    expect(field(2)).toHaveValue("wor");
    await user.click(screen.getByRole("button", { name: "Remove Lake house" }));
    expect(body().lines.map((l: { tags: string[] }) => l.tags)).toEqual([[], []]);
  });

  it("checks what it sends", () => {
    expect(linesProblem({ ...PAYCHECK, lines: PAYCHECK.lines.slice(0, 1) })).toBe(
      "A split needs two or more lines.",
    );
    expect(linesProblem(PAYCHECK)).toBeNull();
    expect(linesProblem({ lines: [], on_difference: "category", difference_target: "" })).toBeNull();
  });
});
