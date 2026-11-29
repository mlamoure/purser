import { screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { components } from "../../api/schema";
import { apiMock, fail, mockApi, ok, type CallInit } from "../../test/api";
import { budgetDetail, budgetOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { historyDrafts, NewBudgetPanel, type StartingPoint } from "./NewBudgetPanel";

type Row = components["schemas"]["BudgetSuggestionRowOut"];

const NAMES: Record<string, string> = {
  expenses: "Expenses",
  "expenses.food": "Food & drink",
  "expenses.food.groceries": "Groceries",
  "expenses.food.dining": "Dining out",
  "expenses.insurance": "Insurance",
  "income.salary": "Salary",
};
const name = (p: string | null | undefined) => (p ? (NAMES[p] ?? p) : "—");

const row = (category: string, over: Partial<Row> = {}): Row => ({
  category,
  category_id: `c-${category}`,
  kind: "expense",
  depth: category.split(".").length,
  parent: null,
  rollup: false,
  months_active: 12,
  total: "1200.00",
  mean: "100.00",
  median: "95.00",
  low: "60.00",
  high: "180.00",
  trailing_12_total: "1200.00",
  trailing_months: 12,
  scheduled_monthly: "0.00",
  suggested: { period: "monthly", amount: "95.00", basis: "median_month" },
  ...over,
});

const SUGGEST = (lookback: number) => ({
  lookback_months: lookback,
  months: lookback,
  start: "2025-11-01",
  end: "2026-10-31",
  category: null,
  rows: [
    row("expenses.food", { rollup: true, suggested: { period: "monthly", amount: "700.00", basis: "median_month" } }),
    row("expenses.food.groceries", { suggested: { period: "monthly", amount: lookback === 3 ? "610.00" : "580.00", basis: "median_month" } }),
    row("expenses.food.dining", { suggested: { period: "monthly", amount: "120.00", basis: "median_month" } }),
    row("expenses.insurance", { months_active: 1, suggested: { period: "yearly", amount: "1400.00", basis: "trailing_12_months" } }),
    row("income.salary", { kind: "income", suggested: { period: "monthly", amount: "5000.00", basis: "median_month" } }),
    row("expenses.misc", { suggested: null }),
  ],
});

function renderPanel({
  budgets = [budgetOut({ id: "b-1", name: "Household", is_active: true })],
  start = "history",
  copyFrom,
}: { budgets?: ReturnType<typeof budgetOut>[]; start?: StartingPoint; copyFrom?: string } = {}) {
  mockApi({
    "GET /budgets/suggest": (init: CallInit) => ok(SUGGEST(Number(init.params?.query?.lookback_months))),
    "POST /budgets": ok(budgetDetail({ id: "b-new", name: "Lean" }), 201),
  });
  const onCreated = vi.fn();
  const onCancel = vi.fn();
  const view = renderWithProviders(
    <NewBudgetPanel
      budgets={budgets}
      ledgerToday="2026-11-17"
      initialStart={start}
      initialCopyFrom={copyFrom}
      name={name}
      onCreated={onCreated}
      onCancel={onCancel}
    />,
  );
  return { ...view, onCreated, onCancel };
}

const postBody = () => (apiMock.POST.mock.calls.find(([path]) => path === "/budgets")![1] as { body: unknown }).body;

describe("historyDrafts", () => {
  it("ticks the categories straight under a root, children's spending included", () => {
    const drafts = historyDrafts(SUGGEST(12).rows);
    expect(drafts["expenses.food"]).toEqual({ include: true, period: "monthly", amount: "700.00" });
    expect(drafts["expenses.food.groceries"]).toEqual({ include: false, period: "monthly", amount: "580.00" });
    expect(drafts["expenses.insurance"]).toEqual({ include: true, period: "yearly", amount: "1400.00" });
    expect(drafts["expenses.misc"]).toBeUndefined();
    // A root is ticked only when nothing under it has activity.
    const roots = historyDrafts([
      row("expenses", { depth: 1, rollup: true }),
      row("income", { depth: 1, rollup: false, kind: "income" }),
    ]);
    expect(roots.expenses.include).toBe(false);
    expect(roots.income.include).toBe(true);
  });
});

describe("NewBudgetPanel", () => {
  it("creates a budget from spending history, edited before saving", async () => {
    const { user, onCreated } = renderPanel();
    await user.type(screen.getByLabelText("Name"), "Lean");
    expect(screen.getByLabelText("Starts")).toHaveValue("2026-11");
    await user.clear(screen.getByLabelText("Starts"));
    await user.type(screen.getByLabelText("Starts"), "2026-09");
    const amount = await screen.findByRole("textbox", { name: "Amount for Groceries" });
    expect(amount).toHaveValue("580.00");
    expect(screen.getByRole("checkbox", { name: "Include Food & drink" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Include Groceries" })).not.toBeChecked();
    expect(screen.getByText("3 of 5 categories ticked.", { exact: false })).toBeInTheDocument();
    // The basis reads in words, with the range of months behind a median.
    expect(screen.getAllByText("a typical month (months ranged $60.00 to $180.00)").length).toBeGreaterThan(0);
    expect(screen.getByText("the last 12 months")).toBeInTheDocument();

    // Groceries as a sub-allocation of Food & drink, at an edited amount.
    await user.click(screen.getByRole("checkbox", { name: "Include Groceries" }));
    await user.clear(amount);
    await user.type(amount, "550");
    await user.selectOptions(screen.getByRole("combobox", { name: "Period for Dining out" }), "yearly");
    await user.click(screen.getByRole("checkbox", { name: "Include Dining out" }));
    await user.click(screen.getByRole("button", { name: "Create budget" }));

    await vi.waitFor(() => expect(onCreated).toHaveBeenCalled());
    expect(postBody()).toEqual({
      name: "Lean",
      starts_on: "2026-09-01",
      // A budget already is active: the new one is a scenario unless asked.
      activate: false,
      lines: [
        // Every line counts from the budget's start.
        { category: "expenses.food", period: "monthly", amount: "700.00", effective_from: "2026-09-01", remove: false },
        // A yearly line counts from January 1 of the start's year.
        { category: "expenses.food.dining", period: "yearly", amount: "120.00", effective_from: "2026-01-01", remove: false },
        { category: "expenses.food.groceries", period: "monthly", amount: "550", effective_from: "2026-09-01", remove: false },
        { category: "expenses.insurance", period: "yearly", amount: "1400.00", effective_from: "2026-01-01", remove: false },
        { category: "income.salary", period: "monthly", amount: "5000.00", effective_from: "2026-09-01", remove: false },
      ],
    });
  });

  it("reads another lookback and prefills from it", async () => {
    const { user } = renderPanel();
    expect(await screen.findByRole("textbox", { name: "Amount for Groceries" })).toHaveValue("580.00");
    await user.selectOptions(screen.getByLabelText("Typical amounts from the last"), "3");
    await vi.waitFor(() => expect(screen.getByRole("textbox", { name: "Amount for Groceries" })).toHaveValue("610.00"));
    expect(apiMock.GET).toHaveBeenCalledWith("/budgets/suggest", { params: { query: { lookback_months: 3 } } });
  });

  it("creates a copy of another budget", async () => {
    const budgets = [
      budgetOut({ id: "b-1", name: "Household", is_active: true }),
      budgetOut({ id: "b-2", name: "Tight", is_active: false }),
    ];
    const { user, onCreated } = renderPanel({ budgets, start: "copy", copyFrom: "b-2" });
    expect(screen.getByLabelText("Copy")).toHaveValue("b-2");
    await user.type(screen.getByLabelText("Name"), "Tight 2027");
    await user.clear(screen.getByLabelText("Starts"));
    await user.type(screen.getByLabelText("Starts"), "2027-01");
    await user.click(screen.getByRole("button", { name: "Create budget" }));

    await vi.waitFor(() => expect(onCreated).toHaveBeenCalled());
    expect(postBody()).toEqual({ name: "Tight 2027", starts_on: "2027-01-01", activate: false, copy_from: "b-2" });
    // A copy reads no history.
    expect(apiMock.GET).not.toHaveBeenCalledWith("/budgets/suggest", expect.anything());
  });

  it("starts a copy when its source does unless another month is chosen", async () => {
    const budgets = [
      budgetOut({ id: "b-1", name: "Household", is_active: true, starts_on: "2026-09-01" }),
      budgetOut({ id: "b-2", name: "Tight", is_active: false, starts_on: "2026-07-01" }),
    ];
    const { user, onCreated } = renderPanel({ budgets, start: "copy", copyFrom: "b-1" });
    expect(screen.getByLabelText("Starts")).toHaveValue("2026-09");
    await user.selectOptions(screen.getByLabelText("Copy"), "b-2");
    expect(screen.getByLabelText("Starts")).toHaveValue("2026-07");
    await user.type(screen.getByLabelText("Name"), "Dining cut");
    await user.click(screen.getByRole("button", { name: "Create budget" }));
    await vi.waitFor(() => expect(onCreated).toHaveBeenCalled());
    expect(postBody()).toEqual({ name: "Dining cut", starts_on: "2026-07-01", activate: false, copy_from: "b-2" });
  });

  it("creates a blank budget, active when none is", async () => {
    const { user, onCreated } = renderPanel({ budgets: [] });
    expect(screen.getByRole("radio", { name: "A copy of another budget" })).toBeDisabled();
    await user.click(screen.getByRole("radio", { name: "Blank" }));
    expect(screen.getByRole("checkbox", { name: "Make it the active budget" })).toBeChecked();
    await user.type(screen.getByLabelText("Name"), "First");
    await user.click(screen.getByRole("button", { name: "Create budget" }));

    await vi.waitFor(() => expect(onCreated).toHaveBeenCalled());
    expect(postBody()).toEqual({ name: "First", starts_on: "2026-11-01", activate: true });
  });

  it("shows a taken name under the name field", async () => {
    const { user, onCreated } = renderPanel({ start: "blank" });
    mockApi({ "POST /budgets": fail(409, "a budget named 'Household' already exists") });
    await user.type(screen.getByLabelText("Name"), "Household");
    await user.click(screen.getByRole("button", { name: "Create budget" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("a budget named 'Household' already exists");
    expect(screen.getByLabelText("Name").parentElement).toContainElement(alert);
    expect(screen.getByLabelText("Name")).toHaveAttribute("aria-invalid", "true");
    expect(onCreated).not.toHaveBeenCalled();
  });

  it("names the refused line by its category", async () => {
    const { user } = renderPanel();
    mockApi({ "POST /budgets": fail(422, "line 1 (expenses.food.groceries): amount must be 0 or more") });
    await user.type(screen.getByLabelText("Name"), "Lean");
    await screen.findByRole("textbox", { name: "Amount for Groceries" });
    await user.click(screen.getByRole("button", { name: "Create budget" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Groceries: amount must be 0 or more");
  });

  it("asks for a name first and can be cancelled", async () => {
    const { user, onCancel } = renderPanel({ start: "blank" });
    await user.click(screen.getByRole("button", { name: "Create budget" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Give the budget a name.");
    expect(apiMock.POST).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onCancel).toHaveBeenCalled();
  });

  it("says when there is no history to suggest from", async () => {
    mockApi({ "GET /budgets/suggest": ok({ ...SUGGEST(12), months: 0, rows: [] }) });
    renderWithProviders(
      <NewBudgetPanel budgets={[]} ledgerToday="2026-11-17" name={name} onCreated={vi.fn()} onCancel={vi.fn()} />,
    );
    expect(await screen.findByText(/No complete months of spending yet/)).toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "New budget" })).queryByRole("table")).not.toBeInTheDocument();
  });
});
