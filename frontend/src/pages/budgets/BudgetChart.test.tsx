import type { ReactElement } from "react";
import { render as rtlRender, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { components } from "../../api/schema";
import { pickedItem } from "../../agent-ui/Pickable";
import { TooltipProvider } from "../../components/Tooltip";
import { statusLine } from "../../test/fixtures";
import { hoverTip } from "../../test/tooltip";
import { BudgetChart } from "./BudgetChart";

const render = (ui: ReactElement) => rtlRender(ui, { wrapper: TooltipProvider });

const NAMES: Record<string, string> = {
  "expenses.food.groceries": "Groceries",
  "expenses.food.dining": "Dining out",
  "expenses.utilities": "Utilities",
  "income.salary": "Salary",
  "expenses.travel": "Travel",
};
type StatusLine = ReturnType<typeof statusLine>;
type Chart = components["schemas"]["BudgetChartOut"];

/** The budget chart read (#1333) for these lines, with the counts and
 * legend facts the server states. */
function chartOf(
  groups: { label: string; lines: StatusLine[] }[],
  { over = 0, projected = 0, scheduled = false, paced = true }: { over?: number; projected?: number; scheduled?: boolean; paced?: boolean } = {},
): Chart {
  const shown = groups.filter((g) => g.lines.length > 0);
  return {
    budget_id: "budget-1",
    view: "month",
    period: "2026-11",
    start: "2026-11-01",
    end: "2026-11-30",
    paced,
    groups: shown.map((g) => ({
      kind: g.label === "Income" ? "income" : "expense",
      label: g.label,
      bars: g.lines.map((l) => ({
        category: l.category,
        name: NAMES[l.category] ?? l.category,
        kind: l.kind,
        period: l.period,
        budget: l.budget,
        actual: l.actual,
        variance: l.variance,
        scheduled_remaining: l.scheduled_remaining ?? null,
        expected_to_date: l.expected_to_date ?? null,
        state: l.state,
      })),
    })),
    counts: { bars: shown.reduce((n, g) => n + g.lines.length, 0), over, projected_over: projected },
    legend: { scheduled, paced },
  };
}

const groceries = statusLine();
const dining = statusLine({
  category: "expenses.food.dining",
  budget: "200.00",
  actual: "260.00",
  left: "-60.00",
  state: "over",
});
const utilities = statusLine({
  category: "expenses.utilities",
  budget: "300.00",
  actual: "180.00",
  scheduled_remaining: "150.00",
  left: "-30.00",
  state: "projected_over",
});
const salary = statusLine({
  category: "income.salary",
  kind: "income",
  budget: "5000.00",
  actual: "5200.00",
  state: "above_plan",
});

const bar = (category: string) => document.querySelector<SVGGElement>(`[data-testid="budget-bar"][data-category="${category}"]`)!;
const part = (category: string, which: string) => bar(category).querySelector(`[data-part="${which}"]`);

describe("BudgetChart", () => {
  it("draws one bar per line with a summary for screen readers", () => {
    render(
      <BudgetChart
        period="November 2026"
        chart={chartOf(
          [
            { label: "Spending", lines: [groceries, dining, utilities] },
            { label: "Income", lines: [salary] },
          ],
          { over: 1, projected: 1 },
        )}
      />,
    );
    expect(document.querySelectorAll('[data-testid="budget-bar"]')).toHaveLength(4);
    expect(
      screen.getByRole("img", {
        name: "Budget against actual, November 2026: 4 lines, 1 over, 1 projected to go over. The table below lists every amount.",
      }),
    ).toBeInTheDocument();
    // Group headings only when there is more than one group.
    expect(screen.getByText("Spending")).toBeInTheDocument();
    expect(screen.getByText("Income")).toBeInTheDocument();
  });

  it("paints an over line in the destructive token and marks where the budget ends", async () => {
    render(<BudgetChart period="November 2026" chart={chartOf([{ label: "Spending", lines: [groceries, dining] }], { over: 1 })} />);
    expect(part("expenses.food.dining", "actual")).toHaveAttribute("fill", "var(--color-destructive)");
    expect(part("expenses.food.groceries", "actual")).toHaveAttribute("fill", "var(--color-primary)");
    expect(bar("expenses.food.dining")).toHaveAttribute("data-state", "over");
    // A bar's row shows its amounts as a Hint on hover (#1114), visual only:
    // the svg is one image to a screen reader, and the table lists them.
    const tip = await hoverTip(bar("expenses.food.dining"));
    expect(tip).toHaveTextContent("Dining out: $260.00 spent of $200.00, $320.00 expected by today, over");
    expect(tip).toHaveClass("bg-foreground");
    expect(tip).toHaveAttribute("aria-hidden", "true");
    expect(bar("expenses.food.dining").querySelector("title")).toBeNull();
    expect(bar("expenses.food.dining")).toHaveTextContent("$260 of $200");
  });

  it("shows bills still to come as a lighter segment, amber when they would take the line over", async () => {
    render(
      <BudgetChart
        period="November 2026"
        chart={chartOf([{ label: "Spending", lines: [groceries, utilities] }], { projected: 1, scheduled: true })}
      />,
    );
    const scheduled = part("expenses.utilities", "scheduled")!;
    expect(scheduled).toHaveAttribute("fill", "var(--color-warning)");
    expect(Number(scheduled.getAttribute("x"))).toBeCloseTo(Number(part("expenses.utilities", "actual")!.getAttribute("width")));
    expect(part("expenses.food.groceries", "scheduled")).toBeNull();
    expect(await hoverTip(bar("expenses.utilities"))).toHaveTextContent("$150.00 scheduled to come");
    expect(screen.getByText("Scheduled to come")).toBeInTheDocument();
  });

  it("puts the pace tick at the period's elapsed share, and none when not paced", () => {
    const past = statusLine({ category: "expenses.travel", expected_to_date: null, scheduled_remaining: null });
    render(<BudgetChart period="November 2026" chart={chartOf([{ label: "Spending", lines: [groceries, past] }])} />);
    // 320 of 600 expected, on a 720px chart whose scale is the budget (nothing over).
    expect(Number(part("expenses.food.groceries", "pace")!.getAttribute("x1"))).toBeCloseTo((320 / 600) * 720);
    expect(part("expenses.travel", "pace")).toBeNull();
  });

  it("never paints income received above plan as over budget", async () => {
    render(<BudgetChart period="November 2026" chart={chartOf([{ label: "Income", lines: [salary] }])} />);
    expect(part("income.salary", "actual")).toHaveAttribute("fill", "var(--color-primary)");
    expect(await hoverTip(bar("income.salary"))).toHaveTextContent("Salary: $5,200.00 received of $5,000.00");
    expect(screen.queryByText("Income")).not.toBeInTheDocument();
  });

  it("draws nothing without lines", () => {
    const { container } = render(<BudgetChart period="November 2026" chart={chartOf([{ label: "Spending", lines: [] }])} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("explains projected over and the budget's end in the legend", () => {
    render(
      <BudgetChart period="November 2026" chart={chartOf([{ label: "Spending", lines: [dining, utilities] }], { over: 1, projected: 1 })} />,
    );
    expect(screen.getByText(/Projected over: scheduled bills would take it past the budget/)).toBeInTheDocument();
    expect(screen.getByText("Where the budget ends, on a bar that runs past it")).toBeInTheDocument();
  });

  it("leaves the extra legend out when no bar needs it, and income above plan is never red", () => {
    render(
      <BudgetChart
        period="November 2026"
        chart={chartOf([{ label: "Income", lines: [salary] }, { label: "Spending", lines: [groceries] }])}
      />,
    );
    expect(screen.queryByText(/Projected over:/)).not.toBeInTheDocument();
    expect(part("income.salary", "actual")).toHaveAttribute("fill", "var(--color-primary)");
  });
});

it.each(["2026-11", "2026"])("anchors a bar to the displayed period %s", (period) => {
  render(
    <BudgetChart
      period={period}
      chart={chartOf([{ label: "Spending", lines: [groceries] }])}
      anchorContext={{ budgetId: "budget-1", period }}
    />,
  );
  expect(pickedItem(bar(groceries.category))?.anchor).toEqual({
    kind: "budget_line",
    budget_id: "budget-1",
    category: groceries.category,
    period,
  });
});
