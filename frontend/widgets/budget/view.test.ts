/* Budget widget view (#706): bars of budget against actual, the over state
 * in the destructive colour, the scheduled segment, the pace tick only while
 * the period holds today, withheld budgets, and reads only (the month
 * stepper re-calls budget_status; a truncated answer's full table is read
 * from status_uri). Rows are the compact inline shape (#706 polish round). */

import { fireEvent, getByText } from "@testing-library/dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { BudgetStatusResult } from "../lib/contracts";
import type { WidgetHost } from "../lib/host";
import { elapsedShare, render, stepMonth } from "./view";

function result(overrides: Partial<BudgetStatusResult> = {}): BudgetStatusResult {
  return {
    budget: { id: "b-1", name: "Household", is_active: true },
    view: "month",
    period: "2026-11",
    start: "2026-11-01",
    end: "2026-11-30",
    ledger_day: "2026-11-15",
    paced: true,
    totals: {
      income: { budget: "0.00", actual: "0.00" },
      expense: { budget: "800.00", actual: "620.00", scheduled_remaining: "100.00", left: "80.00", days_remaining: 16, per_day: "5.00" },
      net: { budget: "-800.00", actual: "-620.00" },
    },
    lines: [
      { category: "expenses.dining", budget: "300.00", actual: "360.00", left: "-60.00", state: "over" },
      { category: "expenses.utilities", budget: "500.00", actual: "260.00", scheduled_remaining: "100.00", left: "140.00", state: "on_track" },
    ],
    yearly_lines: [],
    unbudgeted: { total: "0.00", categories: [], category_count: 0 },
    counts: { lines: 2, over: 1, projected_over: 0 },
    truncated: false,
    status_uri: "purser://budget-status/b-1/2026-11",
    history_uri: "purser://budget-history/b-1/12m",
    ...overrides,
  };
}

function fakeHost(body: string | null = null) {
  const callTool = vi.fn(async (_name: string, _args: Record<string, unknown>) => null);
  const readResource = vi.fn(async (_uri: string) => body);
  const host: WidgetHost = {
    callTool: callTool as WidgetHost["callTool"],
    readResource,
    tellModel: vi.fn(),
    demo: false,
  };
  return { host, callTool, readResource };
}

let root: HTMLElement;

beforeEach(() => {
  root = document.createElement("div");
  root.id = "root";
  document.body.append(root);
});

afterEach(() => {
  root.remove();
});

/** A style length as a number ("52%" -> 52): jsdom normalizes "52.00%". */
function pct(value: string | undefined): number {
  return parseFloat(value ?? "NaN");
}

function line(category: string): HTMLElement {
  const found = root.querySelector<HTMLElement>(`[data-category="${category}"]`);
  expect(found, category).not.toBeNull();
  return found as HTMLElement;
}

describe("budget widget", () => {
  it("draws the budget as the track, the actual as the fill and the scheduled segment", () => {
    render(result(), fakeHost().host);
    const utilities = line("expenses.utilities");
    // domain = max(500, 260 + 100) = 500
    expect(pct(utilities.querySelector<HTMLElement>(".budget-track")?.style.width)).toBeCloseTo(100.00, 2);
    expect(pct(utilities.querySelector<HTMLElement>(".budget-fill")?.style.width)).toBeCloseTo(52.00, 2);
    const scheduled = utilities.querySelector<HTMLElement>(".budget-scheduled");
    expect(pct(scheduled?.style.left)).toBeCloseTo(52.00, 2);
    expect(pct(scheduled?.style.width)).toBeCloseTo(20.00, 2);
    expect(utilities.textContent).toContain("$260 of $500");
  });

  it("marks an over line in the destructive colour token", () => {
    render(result(), fakeHost().host);
    const dining = line("expenses.dining");
    expect(dining.querySelector<HTMLElement>(".budget-fill")?.getAttribute("style")).toContain("var(--text-danger)");
    expect(dining.querySelector("[data-state=over]")?.textContent).toBe("over");
    expect(dining.textContent).toContain("$60 over");
  });

  it("puts the tick at the elapsed share only while the period holds today", () => {
    render(result(), fakeHost().host);
    // Day 15 of 30: half the budget of 500.
    expect(pct(line("expenses.utilities").querySelector<HTMLElement>(".budget-tick")?.style.left)).toBeCloseTo(50, 2);
    render(result({ paced: false, ledger_day: "2026-12-02" }), fakeHost().host);
    expect(root.querySelector(".budget-tick")).toBeNull();
    expect(elapsedShare("2026-01-01", "2026-12-31", "2027-01-01")).toBeNull();
  });

  it("paces a yearly line on its year in the month view", () => {
    render(
      result({
        yearly_lines: [{ category: "expenses.travel", budget: "1200.00", actual: "100.00", left: "1100.00", state: "on_track" }],
      }),
      fakeHost().host,
    );
    const share = elapsedShare("2026-01-01", "2026-12-31", "2026-11-15") ?? 0;
    const left = line("expenses.travel").querySelector<HTMLElement>(".budget-tick")?.style.left;
    expect(pct(left)).toBeCloseTo(share * 100, 1);
  });

  it("renders a withheld budget without a track", () => {
    render(
      result({ lines: [{ category: "expenses.dining", actual: "360.00", state: "over" }], withheld: ["amount"] }),
      fakeHost().host,
    );
    const dining = line("expenses.dining");
    expect(dining.querySelector(".budget-track")).toBeNull();
    expect(dining.textContent).toContain("budget withheld");
  });

  it("steps months through budget_status and fetches the full table when rows were left out, never writing", async () => {
    const full = result({
      lines: [
        ...result().lines,
        { category: "expenses.travel", kind: "expense", period: "monthly", budget: "50.00", actual: "0.00", left: "50.00", state: "on_track" },
      ],
    });
    const { host, callTool, readResource } = fakeHost(JSON.stringify(full));
    render(result({ truncated: true, counts: { lines: 3, over: 1, projected_over: 0 } }), host);
    // The compact inline rows are drawn at once; the full table follows unasked.
    expect(line("expenses.dining")).toBeTruthy();
    await vi.waitFor(() => expect(root.querySelector('[data-category="expenses.travel"]')).not.toBeNull());
    expect(readResource).toHaveBeenCalledWith("purser://budget-status/b-1/2026-11");
    expect(readResource).toHaveBeenCalledTimes(1);
    expect(root.textContent).not.toContain("Show all lines");
    fireEvent.click(getByText(root, "‹"));
    expect(callTool).toHaveBeenCalledWith("budget_status", { budget: "b-1", period: "2026-10" });
    for (const [name] of callTool.mock.calls) expect(name).toBe("budget_status");
  });

  it("keeps the inline rows and the Show all lines button when the host cannot read the table", async () => {
    const { host, readResource } = fakeHost(null);
    render(result({ truncated: true, counts: { lines: 3, over: 1, projected_over: 0 } }), host);
    await vi.waitFor(() => expect(readResource).toHaveBeenCalled());
    expect(getByText(root, "Show all lines")).toBeTruthy();
    expect(line("expenses.utilities")).toBeTruthy();
  });

  it("reads nothing when every row is inline", () => {
    const { host, readResource } = fakeHost("{}");
    render(result(), host);
    expect(readResource).not.toHaveBeenCalled();
  });

  it("steps across a year boundary", () => {
    expect(stepMonth("2026-01", -1)).toBe("2025-12");
    expect(stepMonth("2026-12", 1)).toBe("2027-01");
  });

  it("shows income above plan in the success colour, never as an overage", () => {
    render(
      result({
        lines: [{ category: "income.salary", kind: "income", budget: "5000.00", actual: "5200.00", left: "-200.00", state: "above_plan" }],
        counts: { lines: 1, over: 0, projected_over: 0, above_plan: 1 },
      }),
      fakeHost().host,
    );
    const salary = line("income.salary");
    const badge = salary.querySelector<HTMLElement>(".badge")!;
    expect(badge.textContent).toBe("above plan");
    expect(badge.className).toContain("badge-success");
    expect(salary.querySelector<HTMLElement>(".budget-fill")!.style.background).toBe("var(--text-accent)");
  });

  it("explains its marks: projected over in the warning colour and where the budget ends", () => {
    render(
      result({
        lines: [
          { category: "expenses.dining", budget: "300.00", actual: "360.00", left: "-60.00", state: "over" },
          { category: "expenses.utilities", budget: "300.00", actual: "200.00", scheduled_remaining: "150.00", left: "-50.00", state: "projected_over" },
        ],
      }),
      fakeHost().host,
    );
    const legend = root.querySelector(".budget-legend")!.textContent;
    expect(legend).toContain("projected over");
    expect(legend).toContain("over budget");
    expect(legend).toContain("where the budget ends");
    expect(legend).toContain("where spending on pace would be");
    const scheduled = line("expenses.utilities").querySelector<HTMLElement>(".budget-scheduled")!;
    expect(scheduled.style.background).toBe("var(--text-warning)");
    expect(line("expenses.dining").querySelector(".budget-end")).not.toBeNull();
  });

  it("says once when a budget starts inside the view", () => {
    render(
      result({ view: "year", period: "2026", start: "2026-01-01", end: "2026-12-31", budget: { id: "b-1", name: "Household", is_active: true, starts_on: "2026-09-01" } }),
      fakeHost().host,
    );
    expect(root.textContent).toContain("Household · 2026 · counts from 2026-09-01");
  });

  it("names the covering line of a filtered view and a carve-out", () => {
    render(
      result({
        category: "expenses.dining.coffee",
        lines: [{ category: "expenses.home.insurance", carved_from: "expenses.home", budget: "1200.00", actual: "1200.00", left: "0.00", state: "on_track" }],
        covering_line: { category: "expenses.dining", period: "monthly", budget: "300.00", actual: "40.00", line_actual: "40.00", left: "260.00", state: "on_track" },
      }),
      fakeHost().host,
    );
    expect(root.textContent).toContain("Inside the");
    expect(line("expenses.home.insurance").textContent).toContain("apart from");
  });
});
