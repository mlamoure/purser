import { screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { accountOut, budgetDetail, budgetLineOut, budgetStatus, statusLine } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { closeTip, focusTip } from "../../test/tooltip";
import { LinesTable } from "./LinesTable";
import type { ApplyFrom, BudgetDetail, BudgetStatus, ViewMode } from "./model";

const NAMES: Record<string, string> = {
  "expenses.food": "Food & drink",
  "expenses.food.groceries": "Groceries",
  "expenses.food.groceries.organic": "Organic",
  "expenses.food.dining": "Dining out",
  "expenses.travel": "Travel",
  "expenses.gifts": "Gifts",
  "expenses.insurance": "Insurance",
  "income.salary": "Salary",
};
const name = (p: string | null | undefined) => (p ? (NAMES[p] ?? p) : "—");

const category = (path: string, n: string, type = "category_expense") =>
  accountOut({ id: `c-${path}`, path, name: n, type, is_virtual: true });

const STATUS = budgetStatus({
  lines: [
    statusLine({ everything_else: { budget: "450.00", actual: "200.00", variance: "250.00" } }),
    statusLine({
      category: "expenses.food.groceries.organic",
      parent: "expenses.food.groceries",
      top_most: false,
      budget: "150.00",
      actual: "50.00",
      left: "100.00",
    }),
    statusLine({ category: "expenses.food.dining", budget: "200.00", actual: "260.00", left: "-60.00", state: "over", per_day: null }),
    statusLine({ category: "income.salary", kind: "income", budget: "5000.00", actual: "5200.00", state: "above_plan", left: "-200.00", per_day: null }),
  ],
  yearly_lines: [
    statusLine({
      category: "expenses.insurance",
      period: "yearly",
      budget: "1200.00",
      actual: "900.00",
      left: "300.00",
      per_day: null,
      ytd: { budget: "1200.00", actual: "900.00", variance: "300.00" },
    }),
  ],
  expense: { budget: "800.00", actual: "510.00", left: "290.00" },
  income: { budget: "5000.00", actual: "5200.00", left: "-200.00" },
  unbudgeted: {
    total: "180.00",
    categories: [
      { category: "expenses.travel", actual: "120.00" },
      { category: "expenses.gifts", actual: "60.00" },
    ],
    category_count: 2,
    truncated: false,
  },
});

const DETAIL = budgetDetail({
  lines: [
    budgetLineOut(),
    budgetLineOut({ category: "expenses.food.groceries.organic", amount: "150.0000" }),
    budgetLineOut({ category: "expenses.food.dining", amount: "200.0000", effective_from: "2026-06-01" }),
    budgetLineOut({ category: "income.salary", kind: "income", amount: "5000.0000" }),
    budgetLineOut({ category: "expenses.insurance", period: "yearly", amount: "1200.0000" }),
  ],
});

function renderTable({
  status = STATUS,
  detail = DETAIL,
  mode = "month",
  month = "2026-11",
  applyFrom = "current",
}: { status?: BudgetStatus; detail?: BudgetDetail; mode?: ViewMode; month?: string; applyFrom?: ApplyFrom } = {}) {
  mockApi({
    "GET /categories": ok([
      category("expenses", "Expenses"),
      category("expenses.travel", "Travel"),
      category("expenses.gifts", "Gifts"),
      category("income", "Income", "category_income"),
    ]),
  });
  const onSaved = vi.fn();
  const view = renderWithProviders(
    <LinesTable
      budgetId="b-1"
      status={status}
      detail={detail}
      mode={mode}
      month={month}
      applyFrom={applyFrom}
      ledgerToday="2026-11-17"
      name={name}
      onSaved={onSaved}
    />,
  );
  return { ...view, onSaved };
}

const row = (category: string) =>
  document.querySelector<HTMLTableRowElement>(`[data-testid="budget-line"][data-category="${category}"]`)!;
const cell = (category: string, col: string) => row(category).querySelector(`[data-col="${col}"]`)!;

afterEach(() => vi.restoreAllMocks());

describe("LinesTable", () => {
  it("names balance adjustments under the table, in no line or total", () => {
    renderTable({
      status: {
        ...STATUS,
        balance_adjustments: { category: "expenses.reconciliation_adjustments", total: "12.34", transaction_count: 1 },
      },
    });
    expect(screen.getByTestId("budget-balance-adjustments")).toHaveTextContent(
      "Balance adjustments, never spending and in no line or total: $12.34 (1 transaction)",
    );
  });

  it("has no balance adjustments line without any", () => {
    renderTable();
    expect(screen.queryByTestId("budget-balance-adjustments")).not.toBeInTheDocument();
  });

  it("lists lines in category-tree order with everything else, the unbudgeted row and totals", () => {
    renderTable();
    const spending = screen.getByRole("rowgroup", { name: "Spending" });
    const text = within(spending)
      .getAllByRole("row")
      .map((r) => r.textContent);
    expect(text[0]).toBe("Spending");
    expect(text[1]).toBe("Food & drink");
    expect(text[2]).toContain("Dining out");
    expect(text[3]).toContain("Groceries");
    expect(text[4]).toContain("Organic");
    expect(text[5]).toContain("Everything else in Groceries");
    expect(text[5]).toContain("$450.00");
    expect(text[6]).toContain("Not in this budget");
    expect(text[6]).toContain("Travel $120.00, Gifts $60.00");
    expect(text[6]).toContain("$180.00");
    expect(text[7]).toContain("Total spending$800.00spent $510.00$510.00$290.00");

    expect(within(row("expenses.food.dining")).getByText("Over")).toBeInTheDocument();
    expect(cell("expenses.food.dining", "left")).toHaveTextContent("-$60.00");
    expect(cell("expenses.food.groceries", "left")).toHaveTextContent("$350.00$25.00 a day");
    expect(cell("expenses.food.groceries", "ytd")).toHaveTextContent("$500.00 under");
    expect(within(row("income.salary")).getByText("Above plan")).toBeInTheDocument();
    // More received than planned is never the danger colour.
    expect(cell("income.salary", "left").querySelector(".text-destructive")).toBeNull();

    const yearly = screen.getByRole("rowgroup", { name: "Yearly lines" });
    expect(within(yearly).getByText(/Judged on the whole year/)).toBeInTheDocument();
    expect(within(yearly).getByText("Insurance")).toBeInTheDocument();
  });

  it("explains Left and Year to date in their column headings (#1114)", async () => {
    renderTable();
    const left = screen.getByRole("columnheader", { name: "Left" });
    expect(left).not.toHaveAttribute("title");
    const tip = await focusTip(within(left).getByText("Left"));
    expect(tip).toHaveTextContent("LeftBudget less actual and scheduled bills still to come.");
    await closeTip();
    const ytd = screen.getByRole("columnheader", { name: "Year to date" });
    expect(await focusTip(within(ytd).getByText("Year to date"))).toHaveTextContent(
      "Budget against actual from January 1 to the end of this month.",
    );
  });

  it("hides the year-to-date column and the yearly section in year view", () => {
    renderTable({ mode: "year" });
    expect(screen.queryByRole("columnheader", { name: "Year to date" })).not.toBeInTheDocument();
    expect(screen.queryByRole("rowgroup", { name: "Yearly lines" })).not.toBeInTheDocument();
  });

  it("edits an amount in place, from the current month by default", async () => {
    mockApi({ "PUT /budgets/{budget_id}/lines": ok(DETAIL) });
    const { user, onSaved } = renderTable();
    await user.click(screen.getByRole("button", { name: "Edit the budget for Groceries: $600.00" }));
    const input = screen.getByRole("textbox", { name: "Monthly budget for Groceries" });
    expect(input).toHaveValue("600.00");
    await user.clear(input);
    await user.type(input, "650.00{Enter}");

    expect(apiMock.PUT).toHaveBeenCalledWith("/budgets/{budget_id}/lines", {
      params: { path: { budget_id: "b-1" } },
      body: { lines: [{ category: "expenses.food.groceries", amount: "650.00", remove: false }] },
    });
    await vi.waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(screen.queryByRole("textbox", { name: "Monthly budget for Groceries" })).not.toBeInTheDocument();
  });

  it("applies an edit from the budget's start when chosen", async () => {
    mockApi({ "PUT /budgets/{budget_id}/lines": ok(DETAIL) });
    const { user } = renderTable({ applyFrom: "start" });
    await user.click(screen.getByRole("button", { name: "Edit the budget for Dining out: $200.00" }));
    await user.clear(screen.getByRole("textbox", { name: "Monthly budget for Dining out" }));
    await user.type(screen.getByRole("textbox", { name: "Monthly budget for Dining out" }), "250");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(apiMock.PUT).toHaveBeenCalledWith("/budgets/{budget_id}/lines", {
      params: { path: { budget_id: "b-1" } },
      body: {
        lines: [
          { category: "expenses.food.dining", period: "monthly", amount: "250", effective_from: "2026-01-01", remove: false },
          { category: "expenses.food.dining", period: "monthly", amount: "250", effective_from: "2026-06-01", remove: false },
        ],
      },
    });
  });

  it("shows a refusal on the line that was edited, by its name", async () => {
    mockApi({
      "PUT /budgets/{budget_id}/lines": fail(422, "line 1 (expenses.food.groceries): amount must be 0 or more"),
    });
    const { user, onSaved } = renderTable();
    await user.click(screen.getByRole("button", { name: "Edit the budget for Groceries: $600.00" }));
    await user.clear(screen.getByRole("textbox", { name: "Monthly budget for Groceries" }));
    await user.type(screen.getByRole("textbox", { name: "Monthly budget for Groceries" }), "{Enter}");
    // An empty amount never reaches the server.
    expect(apiMock.PUT).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toHaveTextContent("Enter an amount (0 or more).");

    await user.type(screen.getByRole("textbox", { name: "Monthly budget for Groceries" }), "-5{Enter}");
    const alert = await screen.findByText("Groceries: amount must be 0 or more");
    // The message sits in the row right under the line.
    expect(alert.closest("tr")!.previousElementSibling).toBe(row("expenses.food.groceries"));
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("saves seasonal amounts from the line's expander", async () => {
    mockApi({ "PUT /budgets/{budget_id}/lines": ok(DETAIL) });
    const { user } = renderTable();
    // Yearly lines have no seasonal amounts.
    await user.click(screen.getByRole("button", { name: "Options for Insurance" }));
    expect(screen.queryByRole("group", { name: "Seasonal amounts for Insurance" })).not.toBeInTheDocument();
    expect(screen.getByText("A yearly line is one amount for the whole calendar year.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Options for Groceries" }));
    expect(screen.getByRole("button", { name: "Options for Groceries" })).toHaveAttribute("aria-expanded", "true");
    const editor = screen.getByRole("group", { name: "Seasonal amounts for Groceries" });
    expect(within(editor).getByText(/A blank month uses \$600\.00/)).toBeInTheDocument();
    await user.type(within(editor).getByRole("textbox", { name: "Dec" }), "900");
    await user.type(within(editor).getByRole("textbox", { name: "Nov" }), "750.50");
    await user.click(within(editor).getByRole("button", { name: "Save seasonal amounts" }));

    expect(apiMock.PUT).toHaveBeenCalledWith("/budgets/{budget_id}/lines", {
      params: { path: { budget_id: "b-1" } },
      body: {
        lines: [
          {
            category: "expenses.food.groceries",
            amount: "600.0000",
            remove: false,
            month_amounts: [null, null, null, null, null, null, null, null, null, null, "750.50", "900"],
          },
        ],
      },
    });
    await vi.waitFor(() => expect(screen.queryByRole("group", { name: "Seasonal amounts for Groceries" })).not.toBeInTheDocument());
  });

  it("offers to go back to one amount, and keeps seasonal amounts on a plain amount edit", async () => {
    const seasonal = Array(12).fill(null).map((_, i) => (i === 0 ? "800.0000" : null));
    const detail = budgetDetail({ lines: [budgetLineOut({ month_amounts: seasonal })] });
    mockApi({ "PUT /budgets/{budget_id}/lines": ok(detail) });
    const { user } = renderTable({ detail, status: budgetStatus({ lines: [statusLine()] }) });
    expect(within(row("expenses.food.groceries")).getByText(/seasonal/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Edit the budget for Groceries: $600.00" }));
    await user.clear(screen.getByRole("textbox", { name: "Monthly budget for Groceries" }));
    await user.type(screen.getByRole("textbox", { name: "Monthly budget for Groceries" }), "650{Enter}");
    // Left out, month_amounts stays as it is on the server (#706 fix round).
    expect(apiMock.PUT).toHaveBeenLastCalledWith("/budgets/{budget_id}/lines", {
      params: { path: { budget_id: "b-1" } },
      body: { lines: [{ category: "expenses.food.groceries", amount: "650", remove: false }] },
    });

    await user.click(screen.getByRole("button", { name: "Options for Groceries" }));
    expect(screen.getByRole("textbox", { name: "Jan" })).toHaveValue("800.00");
    await user.click(screen.getByRole("button", { name: "Use one amount every month" }));
    expect(apiMock.PUT).toHaveBeenLastCalledWith("/budgets/{budget_id}/lines", {
      params: { path: { budget_id: "b-1" } },
      body: { lines: [{ category: "expenses.food.groceries", amount: "600.0000", remove: false, month_amounts: null }] },
    });
  });

  it("removes a line after confirming, from this month on", async () => {
    mockApi({ "PUT /budgets/{budget_id}/lines": ok(DETAIL) });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user } = renderTable();
    await user.click(screen.getByRole("button", { name: "Options for Dining out" }));
    await user.click(screen.getByRole("button", { name: "Remove Dining out" }));
    expect(confirm).toHaveBeenCalledWith("Remove Dining out from this budget from November 2026 on? Earlier months keep it.");
    expect(apiMock.PUT).toHaveBeenCalledWith("/budgets/{budget_id}/lines", {
      params: { path: { budget_id: "b-1" } },
      body: { lines: [{ category: "expenses.food.dining", remove: true }] },
    });
  });

  it("removes a line from every month when edits apply from the budget's start", async () => {
    mockApi({ "PUT /budgets/{budget_id}/lines": ok(DETAIL) });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user, onSaved } = renderTable({ applyFrom: "start" });
    await user.click(screen.getByRole("button", { name: "Options for Insurance" }));
    await user.click(screen.getByRole("button", { name: "Remove Insurance" }));
    expect(confirm).toHaveBeenCalledWith("Remove Insurance from this budget? It goes from every month.");
    expect(apiMock.PUT).toHaveBeenCalledWith("/budgets/{budget_id}/lines", {
      params: { path: { budget_id: "b-1" } },
      body: { lines: [{ category: "expenses.insurance", remove: true, effective_from: "2026-01-01" }] },
    });
    await vi.waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(screen.queryByRole("button", { name: "Remove Insurance" })).not.toBeInTheDocument();
  });

  it("removes nothing when the confirmation is declined", async () => {
    vi.spyOn(window, "confirm").mockReturnValue(false);
    const { user } = renderTable();
    await user.click(screen.getByRole("button", { name: "Options for Dining out" }));
    await user.click(screen.getByRole("button", { name: "Remove Dining out" }));
    expect(apiMock.PUT).not.toHaveBeenCalled();
  });

  it("adds a line through the category picker", async () => {
    mockApi({ "PUT /budgets/{budget_id}/lines": ok(DETAIL) });
    const { user, onSaved } = renderTable();
    const picker = screen.getByRole("combobox", { name: "Category to add" });
    await within(picker).findByRole("option", { name: "Travel" });
    // Categories only: a budget line is never a transfer.
    expect(within(picker).queryByRole("group", { name: "Transfers" })).not.toBeInTheDocument();
    await user.selectOptions(picker, "expenses.travel");
    await user.selectOptions(screen.getByRole("combobox", { name: "Period" }), "yearly");
    expect(screen.getByText(/one amount for the whole calendar year/)).toBeInTheDocument();
    await user.type(screen.getByRole("textbox", { name: "Amount" }), "2400");
    await user.click(screen.getByRole("button", { name: "Add line" }));

    expect(apiMock.PUT).toHaveBeenCalledWith("/budgets/{budget_id}/lines", {
      params: { path: { budget_id: "b-1" } },
      body: { lines: [{ category: "expenses.travel", period: "yearly", amount: "2400", remove: false }] },
    });
    await vi.waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(screen.getByRole("textbox", { name: "Amount" })).toHaveValue("");
  });

  it("edits a past month from that month, prefilled with what was in effect then", async () => {
    mockApi({ "PUT /budgets/{budget_id}/lines": ok(DETAIL) });
    const detail = budgetDetail({
      lines: [
        budgetLineOut({
          amount: "650.00",
          effective_from: "2026-10-01",
          versions: [
            { effective_from: "2026-01-01", period: "monthly", amount: "600.00", month_amounts: null },
            { effective_from: "2026-10-01", period: "monthly", amount: "650.00", month_amounts: null },
          ],
        }),
      ],
    });
    const status = budgetStatus({ period: "2026-09", paced: false, lines: [statusLine({ budget: "600.00" })] });
    const { user } = renderTable({ detail, status, month: "2026-09" });
    await user.click(screen.getByRole("button", { name: "Edit the budget for Groceries: $600.00" }));
    const input = screen.getByRole("textbox", { name: "Monthly budget for Groceries" });
    expect(input).toHaveValue("600.00"); // September's, not today's 650.00
    await user.clear(input);
    await user.type(input, "610{Enter}");
    expect(apiMock.PUT).toHaveBeenCalledWith("/budgets/{budget_id}/lines", {
      params: { path: { budget_id: "b-1" } },
      body: { lines: [{ category: "expenses.food.groceries", amount: "610", remove: false, effective_from: "2026-09-01" }] },
    });
  });

  it("edits a line in a month it covered although it has ended since", async () => {
    mockApi({ "PUT /budgets/{budget_id}/lines": ok(DETAIL) });
    const detail = budgetDetail({
      lines: [
        budgetLineOut({
          amount: null,
          ended: true,
          effective_from: "2026-11-01",
          versions: [
            { effective_from: "2026-09-01", period: "monthly", amount: "300.00", month_amounts: null },
            { effective_from: "2026-11-01", period: "monthly", amount: null, month_amounts: null },
          ],
        }),
      ],
    });
    const status = budgetStatus({ period: "2026-09", paced: false, lines: [statusLine({ budget: "300.00" })] });
    const { user } = renderTable({ detail, status, month: "2026-09" });
    await user.click(screen.getByRole("button", { name: "Edit the budget for Groceries: $300.00" }));
    expect(screen.getByRole("textbox", { name: "Monthly budget for Groceries" })).toHaveValue("300.00");
  });

  it("in Year mode for another year, a monthly edit applies from its January", async () => {
    mockApi({ "PUT /budgets/{budget_id}/lines": ok(DETAIL) });
    const detail = budgetDetail({ starts_on: "2025-01-01", lines: [budgetLineOut({ effective_from: "2025-01-01" })] });
    const status = budgetStatus({ view: "year", period: "2025", paced: false, lines: [statusLine()] });
    const { user } = renderTable({ detail, status, mode: "year", month: "2025-11" });
    await user.click(screen.getByRole("button", { name: "Edit the budget for Groceries: $600.00" }));
    await user.type(screen.getByRole("textbox", { name: "Monthly budget for Groceries" }), "5{Enter}");
    expect(apiMock.PUT).toHaveBeenCalledWith("/budgets/{budget_id}/lines", {
      params: { path: { budget_id: "b-1" } },
      body: { lines: [{ category: "expenses.food.groceries", amount: "600.005", remove: false, effective_from: "2025-01-01" }] },
    });
  });

  it("removes a yearly line from this year or keeps this year's target", async () => {
    mockApi({ "PUT /budgets/{budget_id}/lines": ok(DETAIL) });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user } = renderTable();
    await user.click(screen.getByRole("button", { name: "Options for Insurance" }));
    expect(screen.getByText(/drops its 2026 target too; from next year keeps it/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Remove Insurance from 2027" }));
    expect(confirm).toHaveBeenLastCalledWith("Remove Insurance from this budget from 2027 on? It keeps its 2026 target.");
    expect(apiMock.PUT).toHaveBeenLastCalledWith("/budgets/{budget_id}/lines", {
      params: { path: { budget_id: "b-1" } },
      body: { lines: [{ category: "expenses.insurance", remove: true, effective_from: "2027-01-01" }] },
    });
    await user.click(screen.getByRole("button", { name: "Options for Insurance" }));
    await user.click(screen.getByRole("button", { name: "Remove Insurance from 2026" }));
    expect(confirm).toHaveBeenLastCalledWith(
      "Remove Insurance from this budget from 2026 on? Its 2026 target goes too; earlier years keep theirs.",
    );
    expect(apiMock.PUT).toHaveBeenLastCalledWith("/budgets/{budget_id}/lines", {
      params: { path: { budget_id: "b-1" } },
      body: { lines: [{ category: "expenses.insurance", remove: true }] },
    });
  });

  it("says when a line is carved out of its ancestor or counts part of the period", () => {
    const status = budgetStatus({
      view: "year",
      period: "2026",
      start: "2026-01-01",
      end: "2026-12-31",
      lines: [
        statusLine({ category: "expenses.food", carved_out: ["expenses.insurance"], per_day: null }),
        statusLine({ category: "expenses.insurance", period: "yearly", carved_from: "expenses.food", per_day: null }),
        statusLine({ category: "expenses.travel", covered_from: "2026-11-01", covered_to: "2026-12-31", per_day: null }),
      ],
    });
    renderTable({ status, mode: "year", month: "2026-11" });
    expect(within(row("expenses.food")).getByText("Leaves out Insurance")).toBeInTheDocument();
    expect(within(row("expenses.insurance")).getByText("Judged on its own, apart from Food & drink")).toBeInTheDocument();
    expect(within(row("expenses.travel")).getByText("Counts from November 2026 only")).toBeInTheDocument();
  });

  it("asks for a category and an amount before adding", async () => {
    const { user } = renderTable();
    await user.click(screen.getByRole("button", { name: "Add line" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Choose a category and enter an amount.");
    expect(apiMock.PUT).not.toHaveBeenCalled();
  });
});
