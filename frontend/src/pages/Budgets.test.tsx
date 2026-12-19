import { screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { formatMoney } from "../lib/money";
import { apiMock, fail, mockApi, ok, type CallInit } from "../test/api";
import { accountOut, budgetChartOut, budgetDetail, budgetLineOut, budgetOut, budgetStatus, statusLine } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import { closeTip, focusTip, hoverTip } from "../test/tooltip";
import Budgets from "./Budgets";

const category = (path: string, name: string, type = "category_expense") =>
  accountOut({ id: `c-${path}`, path, name, type, is_virtual: true });

const CATEGORIES = [
  category("expenses", "Expenses"),
  category("expenses.food", "Food & drink"),
  category("expenses.food.groceries", "Groceries"),
  category("expenses.food.dining", "Dining out"),
  category("expenses.utilities", "Utilities"),
  category("expenses.insurance", "Insurance"),
  category("income", "Income", "category_income"),
  category("income.salary", "Salary", "category_income"),
];

const HOUSEHOLD = budgetOut({ id: "b-1", name: "Household", is_active: true });
const TIGHT = budgetOut({ id: "b-2", name: "Tight", is_active: false });

const STATUS = budgetStatus({
  lines: [
    statusLine(),
    statusLine({ category: "expenses.food.dining", budget: "200.00", actual: "260.00", left: "-60.00", state: "over", per_day: null }),
    statusLine({
      category: "expenses.utilities",
      budget: "300.00",
      actual: "180.00",
      scheduled_remaining: "150.00",
      left: "-30.00",
      state: "projected_over",
      per_day: null,
    }),
    statusLine({ category: "income.salary", kind: "income", budget: "5000.00", actual: "2500.00", left: "2500.00", per_day: null }),
  ],
  yearly_lines: [
    statusLine({ category: "expenses.insurance", period: "yearly", budget: "1200.00", actual: "900.00", left: "300.00", per_day: null }),
  ],
  expense: { budget: "1100.00", actual: "690.00", scheduled_remaining: "150.00", left: "260.00", per_day: "18.57", days_remaining: 14 },
  income: { budget: "5000.00", actual: "2500.00", left: "2500.00" },
});

const DETAIL = budgetDetail({
  lines: [
    budgetLineOut(),
    budgetLineOut({ category: "expenses.food.dining", amount: "200.0000" }),
    budgetLineOut({ category: "expenses.utilities", amount: "300.0000" }),
    budgetLineOut({ category: "income.salary", kind: "income", amount: "5000.0000" }),
    budgetLineOut({ category: "expenses.insurance", period: "yearly", amount: "1200.0000" }),
  ],
});

/** The status the server answers for the budget a call names. */
function statusFor(init: CallInit, list: BudgetOutT[], status: BudgetStatusT): BudgetStatusT {
  const id = init.params?.path?.budget_id as string;
  const header = list.find((b) => b.id === id)!;
  return {
    ...(id === "b-1" ? status : budgetStatus()),
    budget: { id, name: header.name, is_active: header.is_active, starts_on: header.starts_on },
  };
}

type BudgetOutT = ReturnType<typeof budgetOut>;
type BudgetStatusT = ReturnType<typeof budgetStatus>;

function mockBudgets(list = [HOUSEHOLD, TIGHT], status = STATUS) {
  mockApi({
    "GET /categories": ok(CATEGORIES),
    "GET /budgets": (init: CallInit) => ok(init.params?.query?.include_archived ? list : list.filter((b) => !b.archived_at)),
    "GET /budgets/{budget_id}": (init: CallInit) => {
      const id = init.params?.path?.budget_id as string;
      return ok({ ...DETAIL, ...list.find((b) => b.id === id), lines: id === "b-1" ? DETAIL.lines : [] });
    },
    "GET /budgets/{budget_id}/status": (init: CallInit) => ok(statusFor(init, list, status)),
    "GET /budgets/{budget_id}/charts/actual": (init: CallInit) =>
      ok(budgetChartOut(statusFor(init, list, status), (path) => CATEGORIES.find((c) => c.path === path)?.name ?? path)),
  });
}

afterEach(() => vi.restoreAllMocks());

const statusCalls = () =>
  apiMock.GET.mock.calls.filter(([path]) => path === "/budgets/{budget_id}/status").map(([, init]) => init);

describe("Budgets page", () => {
  it("explains budgets and offers to create one when there are none", async () => {
    mockApi({
      "GET /categories": ok(CATEGORIES),
      "GET /budgets": ok([]),
      "GET /budgets/suggest": ok({ lookback_months: 12, months: 0, start: null, end: null, category: null, rows: [] }),
    });
    const { user } = renderWithProviders(<Budgets />);
    expect(await screen.findByRole("heading", { name: "No budgets yet" })).toBeInTheDocument();
    expect(screen.getByText(/it never moves money/)).toBeInTheDocument();
    expect(screen.getByText(/Your agent can also build one with you from your spending history/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "New budget" }));
    expect(screen.getByRole("region", { name: "New budget" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "No budgets yet" })).not.toBeInTheDocument();
  });

  it("shows a failed load, not an empty page", async () => {
    mockApi({ "GET /categories": ok(CATEGORIES), "GET /budgets": fail(500, "database unavailable") });
    renderWithProviders(<Budgets />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load budgets: database unavailable");
    expect(screen.queryByRole("heading", { name: "No budgets yet" })).not.toBeInTheDocument();
  });

  it("opens on the active budget for the current month with its summary", async () => {
    mockBudgets([TIGHT, HOUSEHOLD]);
    renderWithProviders(<Budgets />);
    expect(await screen.findByRole("combobox", { name: "Budget" })).toHaveValue("b-1");
    expect(screen.getByText("Active")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "November 2026" })).toBeInTheDocument();
    const summary = await screen.findByText("Left to spend");
    const strip = summary.closest("section")!;
    expect(strip).toHaveAccessibleName("Summary");
    expect(strip).toHaveTextContent("Spent$690.00of $1,100.00 budgeted");
    expect(strip).toHaveTextContent("Income$2,500.00of $5,000.00 planned");
    expect(strip).toHaveTextContent("Scheduled bills to come$150.00");
    expect(strip).toHaveTextContent("Left to spend$260.00$18.57 a day for 14 days");
    expect(statusCalls()[0]).toEqual({ params: { path: { budget_id: "b-1" }, query: { period: "2026-11" } } });
  });

  it("draws no chart for another period than the table's, and says when the chart fails", async () => {
    mockBudgets();
    // A chart read for the month before (a placeholder that outlived its period).
    const stale = budgetChartOut({ ...STATUS, start: "2026-10-01", end: "2026-10-31", period: "2026-10" });
    mockApi({ "GET /budgets/{budget_id}/charts/actual": ok(stale) });
    const { unmount } = renderWithProviders(<Budgets />);
    await screen.findByRole("row", { name: /Dining out/ });
    expect(document.querySelector('[data-testid="budget-bar"]')).toBeNull();
    unmount();

    mockBudgets();
    mockApi({ "GET /budgets/{budget_id}/charts/actual": fail(500, "database unavailable") });
    renderWithProviders(<Budgets />);
    expect(await screen.findByText("Could not load the chart: database unavailable")).toBeInTheDocument();
    expect(await screen.findByRole("row", { name: /Dining out/ })).toBeInTheDocument();
  });

  it("draws the same amounts in the chart as the table lists", async () => {
    mockBudgets();
    renderWithProviders(<Budgets />);
    await screen.findByRole("img", { name: /Budget against actual, November 2026/ });
    const bars = [...document.querySelectorAll<SVGGElement>('[data-testid="budget-bar"]')];
    // One bar per top-most line: four monthly lines and the yearly one.
    expect(bars.map((b) => b.dataset.category)).toEqual([
      "expenses.food.groceries",
      "expenses.food.dining",
      "expenses.utilities",
      "income.salary",
      "expenses.insurance",
    ]);
    for (const bar of bars) {
      const line = [...STATUS.lines, ...STATUS.yearly_lines].find((l) => l.category === bar.dataset.category)!;
      const row = document.querySelector(`[data-testid="budget-line"][data-category="${line.category}"]`)!;
      expect(row.querySelector('[data-col="budget"]')).toHaveTextContent(formatMoney(line.budget));
      expect(row.querySelector('[data-col="actual"]')).toHaveTextContent(formatMoney(line.actual));
      const tip = await hoverTip(bar);
      expect(tip.textContent).toContain(`${formatMoney(line.actual)} `);
      expect(tip.textContent).toContain(`of ${formatMoney(line.budget)}`);
      await closeTip();
      expect(bar.dataset.state).toBe(line.state);
    }
  });

  it("marks over and projected-over lines in the chart and the table", async () => {
    mockBudgets();
    renderWithProviders(<Budgets />);
    const dining = await screen.findByRole("row", { name: /Dining out/ });
    expect(within(dining).getByText("Over")).toBeInTheDocument();
    expect(within(screen.getByRole("row", { name: /Utilities/ })).getByText("Projected over")).toBeInTheDocument();
    const overBar = document.querySelector('[data-testid="budget-bar"][data-category="expenses.food.dining"]')!;
    expect(overBar.querySelector('[data-part="actual"]')).toHaveAttribute("fill", "var(--color-destructive)");
    const projected = document.querySelector('[data-testid="budget-bar"][data-category="expenses.utilities"]')!;
    expect(projected.querySelector('[data-part="scheduled"]')).toHaveAttribute("fill", "var(--color-warning)");
    expect(screen.getByRole("img", { name: /5 lines, 1 over, 1 projected to go over/ })).toBeInTheDocument();
  });

  it("steps through months and switches to the year", async () => {
    mockBudgets();
    const { user } = renderWithProviders(<Budgets />);
    await screen.findByRole("heading", { name: "November 2026" });
    await user.click(screen.getByRole("button", { name: "Previous month" }));
    expect(screen.getByRole("heading", { name: "October 2026" })).toBeInTheDocument();
    await vi.waitFor(() => expect(statusCalls().at(-1)?.params?.query).toEqual({ period: "2026-10" }));
    await user.click(screen.getByRole("button", { name: "This month" }));
    await user.click(screen.getByRole("button", { name: "Year" }));
    expect(screen.getByRole("heading", { name: "2026" })).toBeInTheDocument();
    await vi.waitFor(() => expect(statusCalls().at(-1)?.params?.query).toEqual({ period: "2026" }));
    await user.click(screen.getByRole("button", { name: "Next year" }));
    await vi.waitFor(() => expect(statusCalls().at(-1)?.params?.query).toEqual({ period: "2027" }));
  });

  it("makes a scenario the active budget", async () => {
    mockBudgets();
    mockApi({ "PATCH /budgets/{budget_id}": ok(DETAIL) });
    const { user } = renderWithProviders(<Budgets />);
    await screen.findByRole("heading", { name: "November 2026" });
    // The active budget offers no "Make active".
    expect(screen.queryByRole("button", { name: "Make active" })).not.toBeInTheDocument();
    await user.selectOptions(screen.getByRole("combobox", { name: "Budget" }), "b-2");
    await user.click(screen.getByRole("button", { name: "Make active" }));
    expect(apiMock.PATCH).toHaveBeenCalledWith("/budgets/{budget_id}", {
      params: { path: { budget_id: "b-2" } },
      body: { active: true },
    });
  });

  it("archives a budget after confirming", async () => {
    mockBudgets();
    mockApi({ "PATCH /budgets/{budget_id}": ok(DETAIL) });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user } = renderWithProviders(<Budgets />);
    await screen.findByRole("heading", { name: "November 2026" });
    await user.click(screen.getByRole("button", { name: "Archive" }));
    expect(confirm.mock.calls[0][0]).toMatch(/^Archive Household\? .*No budget will be active/);
    expect(apiMock.PATCH).toHaveBeenCalledWith("/budgets/{budget_id}", {
      params: { path: { budget_id: "b-1" } },
      body: { archived: true },
    });
  });

  it("restores an archived budget shown behind the toggle", async () => {
    const archived = budgetOut({ id: "b-3", name: "Old", is_active: false, archived_at: "2026-06-01T00:00:00Z" });
    mockBudgets([HOUSEHOLD, archived]);
    mockApi({ "PATCH /budgets/{budget_id}": ok(DETAIL) });
    const { user } = renderWithProviders(<Budgets />);
    const picker = await screen.findByRole("combobox", { name: "Budget" });
    expect(within(picker).queryByRole("option", { name: /Old/ })).not.toBeInTheDocument();
    await user.click(screen.getByRole("checkbox", { name: "Show archived" }));
    await user.selectOptions(picker, await within(picker).findByRole("option", { name: "Old (archived)" }));
    expect(screen.getByText("Archived")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Make active" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Restore" }));
    expect(apiMock.PATCH).toHaveBeenCalledWith("/budgets/{budget_id}", {
      params: { path: { budget_id: "b-3" } },
      body: { archived: false },
    });
  });

  it("offers a rename when restoring into a name another budget took", async () => {
    const archived = budgetOut({ id: "b-3", name: "Household", is_active: false, archived_at: "2026-06-01T00:00:00Z" });
    mockBudgets([HOUSEHOLD, archived]);
    let calls = 0;
    mockApi({
      "PATCH /budgets/{budget_id}": () =>
        ++calls === 1
          ? fail(409, "cannot restore: the name 'Household' is taken by another budget; rename this one first")
          : ok(DETAIL),
    });
    const { user } = renderWithProviders(<Budgets />);
    const picker = await screen.findByRole("combobox", { name: "Budget" });
    await user.click(screen.getByRole("checkbox", { name: "Show archived" }));
    await user.selectOptions(picker, await within(picker).findByRole("option", { name: "Household (archived)" }));
    await user.click(screen.getByRole("button", { name: "Restore" }));
    expect(await screen.findByText(/Another budget is called Household/)).toBeInTheDocument();
    const field = screen.getByRole("textbox", { name: "Budget name" });
    await user.clear(field);
    await user.type(field, "Household 2025");
    await user.click(screen.getByRole("button", { name: "Rename and restore" }));
    await vi.waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenLastCalledWith("/budgets/{budget_id}", {
        params: { path: { budget_id: "b-3" } },
        body: { name: "Household 2025", archived: false },
      }),
    );
  });

  it("deletes a scenario after confirming, never the active budget", async () => {
    mockBudgets();
    mockApi({ "DELETE /budgets/{budget_id}": ok(undefined, 204) });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user } = renderWithProviders(<Budgets />);
    await screen.findByRole("heading", { name: "November 2026" });
    // The active budget's Delete is switched off and says why (#1114).
    const del = screen.getByRole("button", { name: "Delete" });
    expect(del).toHaveAttribute("aria-disabled", "true");
    expect(await focusTip(del)).toHaveTextContent(
      "The active budget cannot be deleted. Archive it or make another budget active first.",
    );
    await user.click(del);
    expect(confirm).not.toHaveBeenCalled();
    await user.selectOptions(screen.getByRole("combobox", { name: "Budget" }), "b-2");
    await user.click(screen.getByRole("button", { name: "Delete" }));
    expect(confirm).toHaveBeenCalledWith("Delete Tight and all its lines? This cannot be undone.");
    expect(apiMock.DELETE).toHaveBeenCalledWith("/budgets/{budget_id}", { params: { path: { budget_id: "b-2" } } });
  });

  it("renames in place and shows a taken name there", async () => {
    mockBudgets();
    mockApi({ "PATCH /budgets/{budget_id}": fail(409, "a budget named 'Tight' already exists") });
    const { user } = renderWithProviders(<Budgets />);
    await screen.findByRole("heading", { name: "November 2026" });
    await user.click(screen.getByRole("button", { name: "Rename" }));
    const input = screen.getByRole("textbox", { name: "Budget name" });
    expect(input).toHaveValue("Household");
    await user.clear(input);
    await user.type(input, "Tight{Enter}");
    expect(apiMock.PATCH).toHaveBeenCalledWith("/budgets/{budget_id}", {
      params: { path: { budget_id: "b-1" } },
      body: { name: "Tight" },
    });
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("a budget named 'Tight' already exists");
    expect(input.closest("form")).toContainElement(alert);
  });

  it("opens New budget as a copy of the shown budget", async () => {
    mockBudgets();
    const { user } = renderWithProviders(<Budgets />);
    await screen.findByRole("heading", { name: "November 2026" });
    await user.click(screen.getByRole("button", { name: "Copy" }));
    const panel = screen.getByRole("region", { name: "New budget" });
    expect(within(panel).getByRole("radio", { name: "A copy of another budget" })).toBeChecked();
    expect(within(panel).getByLabelText("Copy")).toHaveValue("b-1");
  });

  it("switches edits to apply from the budget's start", async () => {
    mockBudgets();
    mockApi({ "PUT /budgets/{budget_id}/lines": ok(DETAIL) });
    const { user } = renderWithProviders(<Budgets />);
    await screen.findByRole("heading", { name: "November 2026" });
    expect(await screen.findByText(/earlier months keep their budget/)).toBeInTheDocument();
    await user.click(screen.getByRole("radio", { name: "the budget's start (January 2026)" }));
    await user.click(await screen.findByRole("button", { name: "Edit the budget for Groceries: $600.00" }));
    await user.clear(screen.getByRole("textbox", { name: "Monthly budget for Groceries" }));
    await user.type(screen.getByRole("textbox", { name: "Monthly budget for Groceries" }), "640{Enter}");
    expect(apiMock.PUT).toHaveBeenCalledWith("/budgets/{budget_id}/lines", {
      params: { path: { budget_id: "b-1" } },
      body: {
        lines: [
          { category: "expenses.food.groceries", period: "monthly", amount: "640", effective_from: "2026-01-01", remove: false },
        ],
      },
    });
  });

  it("says when the month is before the budget starts", async () => {
    mockBudgets([budgetOut({ id: "b-1", name: "Household", starts_on: "2026-12-01" })], budgetStatus());
    renderWithProviders(<Budgets />);
    expect(await screen.findByText("This budget starts in December 2026.")).toBeInTheDocument();
  });
});
