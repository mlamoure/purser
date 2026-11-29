/* Digest widget view (#77): the budget section (#706) draws one line per
 * over-budget line, the over state in the destructive colour, a count of
 * the lines the cap left out, and nothing for an older server without it. */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { WidgetHost } from "../lib/host";
import { render, type DigestBudgetLine, type WhatsNewResult } from "./view";

function quiet(overrides: Partial<WhatsNewResult> = {}): WhatsNewResult {
  return {
    cursor: null,
    transactions: { count: 0, total: "0.00", notable: [], truncated: false },
    matches: [],
    matches_truncated: false,
    price_changes: [],
    price_changes_truncated: false,
    forecast_flags: [],
    upcoming: { count: 0, total: "0.00", items: [], truncated: false },
    sync: { failures: 0 },
    budget: { count: 0, lines: [], truncated: false },
    events_truncated: false,
    ...overrides,
  };
}

function budgetLine(overrides: Partial<DigestBudgetLine> = {}): DigestBudgetLine {
  return {
    category: "expenses.dining",
    period: "2026-11",
    level: "over",
    budget: "300.00",
    actual: "342.18",
    scheduled_remaining: "0.00",
    overage: "42.18",
    budget_id: "b-1",
    ...overrides,
  };
}

const host: WidgetHost = {
  callTool: vi.fn() as unknown as WidgetHost["callTool"],
  readResource: vi.fn(async () => null),
  tellModel: vi.fn(),
  demo: false,
};

let root: HTMLElement;

beforeEach(() => {
  root = document.createElement("div");
  root.id = "root";
  document.body.append(root);
});

afterEach(() => {
  root.remove();
});

function budgetRow(category: string): HTMLElement {
  const found = root.querySelector<HTMLElement>(`[data-budget="${category}"]`);
  expect(found, category).not.toBeNull();
  return found as HTMLElement;
}

describe("digest widget budget section", () => {
  it("draws each over-budget line with its overage and period", () => {
    render(
      quiet({
        budget: {
          count: 2,
          lines: [
            budgetLine(),
            budgetLine({
              category: "expenses.utilities",
              level: "projected_over",
              budget: "200.00",
              actual: "150.00",
              scheduled_remaining: "80.00",
              overage: "30.00",
            }),
          ],
          truncated: false,
        },
      }),
      host,
    );
    const dining = budgetRow("expenses.dining");
    expect(dining.textContent).toContain("Dining over budget");
    expect(dining.textContent).toContain("$42.18 over $300.00 for 2026-11");
    expect(dining.querySelector("svg")?.getAttribute("stroke")).toBe("var(--text-danger)");
    const utilities = budgetRow("expenses.utilities");
    expect(utilities.textContent).toContain("Utilities projected over budget");
    expect(utilities.querySelector("svg")?.getAttribute("stroke")).toBe("var(--text-warning)");
    expect(root.textContent).not.toContain("Quiet since your last check.");
  });

  it("counts the lines the cap left out", () => {
    render(quiet({ budget: { count: 5, lines: [budgetLine()], truncated: true } }), host);
    expect(root.textContent).toContain("4 more budget lines over or projected over");
  });

  it("stays quiet with no budget lines or no budget section", () => {
    render(quiet(), host);
    expect(root.textContent).toContain("Quiet since your last check.");
    const { budget: _omitted, ...older } = quiet();
    render(older, host);
    expect(root.textContent).toContain("Quiet since your last check.");
    expect(root.querySelector("[data-budget]")).toBeNull();
  });
});
