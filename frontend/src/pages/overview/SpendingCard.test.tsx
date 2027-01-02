import { screen, waitFor, within } from "@testing-library/react";
import { useLocation } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { apiMock, fail } from "../../test/api";
import { budgetOut, budgetStatus } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { routeOverview, spendingChartOut } from "../../test/overview";
import { SpendingCard } from "./SpendingCard";

// Every figure is the server's: the bars, their shares, the rest, income
// and what is left over.
const seven = spendingChartOut(
  [["Housing", "1850.00", 80], ["Groceries", "251.35", 11], ["Dining", "86.45", 4], ["Utilities", "60.10", 3], ["Transport", "40.00", 2]],
  { total: "2300.00", group_count: 7, everything_else: { total: "12.10", share_pct: 1 } },
  { spending: "2300.00", income: "4800.00", left_over: "2500.00", left_over_pct: 52 },
);

function chartCalls() {
  return apiMock.GET.mock.calls
    .filter(([path]) => path === "/charts/spending")
    .map(([, init]) => (init as { params: { query: Record<string, unknown> } }).params.query);
}

describe("SpendingCard", () => {
  it("shows month-to-date spending, five categories and everything else, and income against it", async () => {
    routeOverview({ spending: seven });
    renderWithProviders(<SpendingCard />);

    const card = await screen.findByRole("region", { name: "Spending this month" });
    expect(await within(card).findByRole("heading", { name: "Spending in November" })).toBeInTheDocument();
    const bars = await within(card).findByRole("list", { name: "Largest categories" });
    const items = within(bars).getAllByRole("listitem").map((li) => li.textContent);
    expect(items).toEqual([
      "Housing$1,850.00",
      "Groceries$251.35",
      "Dining$86.45",
      "Utilities$60.10",
      "Transport$40.00",
      "Everything else$12.10",
    ]);
    expect(within(card).getByText("Income").nextSibling).toHaveTextContent("$4,800.00");
    expect(within(card).getByText("Spending").nextSibling).toHaveTextContent("$2,300.00");
    const left = within(card).getByText("Left over").nextSibling as HTMLElement;
    expect(left).toHaveTextContent("+$2,500.00");
    expect(left).toHaveClass("text-success");
    expect(within(card).getByRole("link", { name: "Spending report" })).toHaveAttribute("href", "/spending");

    expect(chartCalls()).toEqual([{ start: "2026-11-01", end: "2026-11-17", limit: 5 }]);
    // A bar is as wide as the server's share.
    expect(within(bars).getAllByRole("listitem")[0].querySelector("[style]")).toHaveStyle({ width: "80%" });
    // No budget: no budget line and no status read.
    expect(screen.queryByTestId("budget-line")).not.toBeInTheDocument();
    expect(apiMock.GET).not.toHaveBeenCalledWith("/budgets/{budget_id}/status", expect.anything());
  });

  it("opens the selected category by keyboard and leaves Everything else as a plain bar", async () => {
    function Address() {
      const { pathname, search } = useLocation();
      return <output>{pathname + search}</output>;
    }
    routeOverview({ spending: seven });
    const { user } = renderWithProviders(<><SpendingCard /><Address /></>);
    const housing = await screen.findByRole("link", { name: "Housing, $1,850.00. Open Spending" });
    await user.tab();
    expect(screen.getByRole("link", { name: "Spending report" })).toHaveFocus();
    await user.tab();
    expect(housing).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(screen.getByRole("status")).toHaveTextContent("/spending?chart=expenses.housing");
    expect(screen.queryByRole("link", { name: /Everything else/ })).toBeNull();
  });

  it("adds no Everything else row when the top five are all there is", async () => {
    routeOverview({ spending: spendingChartOut([["Housing", "100.00", 100]], { total: "100.00" }) });
    renderWithProviders(<SpendingCard />);
    await screen.findByText("Housing");
    expect(screen.queryByText("Everything else")).not.toBeInTheDocument();
  });

  it("compares against the one active budget, over in red", async () => {
    routeOverview({
      spending: seven,
      budgets: [budgetOut({ id: "b-1", is_active: true }), budgetOut({ id: "b-old", is_active: false })],
      over: {
        "GET /budgets/{budget_id}/status": (init) => {
          expect(init.params?.path?.budget_id).toBe("b-1");
          return { data: budgetStatus({ expense: { budget: "2175.00", actual: "2187.80", variance: "-12.80" } }), status: 200 };
        },
      },
    });
    renderWithProviders(<SpendingCard />);
    const line = await screen.findByTestId("budget-line");
    // The headline is every category; the line compares the budgeted ones only.
    expect(within(screen.getByRole("region", { name: "Spending this month" })).getByText("$2,300.00", { selector: "span.text-2xl" })).toBeInTheDocument();
    expect(line).toHaveTextContent("Budget: $2,187.80 of $2,175.00, $12.80 over");
    expect(within(line).getByText("$12.80 over")).toHaveClass("text-destructive");
  });

  it("says what is left of the budget", async () => {
    routeOverview({
      spending: seven,
      budgets: [budgetOut({ id: "b-1", is_active: true })],
      over: {
        "GET /budgets/{budget_id}/status": {
          data: budgetStatus({ expense: { budget: "3000.00", actual: "2100.00", variance: "900.00" } }),
        },
      },
    });
    renderWithProviders(<SpendingCard />);
    expect(await screen.findByTestId("budget-line")).toHaveTextContent("Budget: $2,100.00 of $3,000.00, $900.00 left");
  });

  it("names no budget when more than one is active", async () => {
    routeOverview({
      spending: seven,
      budgets: [budgetOut({ id: "b-1", is_active: true }), budgetOut({ id: "b-2", is_active: true })],
    });
    renderWithProviders(<SpendingCard />);
    await screen.findByText("Housing");
    await waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/budgets", expect.anything()));
    expect(screen.queryByTestId("budget-line")).not.toBeInTheDocument();
    // An unrouted status read would fail the test.
  });

  it("shows an empty month as words, not empty bars", async () => {
    routeOverview();
    renderWithProviders(<SpendingCard />);
    expect(await screen.findByText("No spending yet this month.")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Largest categories" })).not.toBeInTheDocument();
  });

  it("shows a failed read as an error", async () => {
    routeOverview({ over: { "GET /charts/spending": fail(500, "database unavailable") } });
    renderWithProviders(<SpendingCard />);
    expect(await screen.findByText("Could not load spending: database unavailable")).toBeInTheDocument();
  });
});
