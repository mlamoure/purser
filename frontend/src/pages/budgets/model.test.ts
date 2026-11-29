import { describe, expect, it } from "vitest";
import { budgetLineOut, statusLine } from "../../test/fixtures";
import {
  addMonths,
  amountEntries,
  applyDate,
  applyLabel,
  basisLabel,
  chartBars,
  lineErrorText,
  monthLabel,
  periodLabel,
  periodParam,
  stateLabel,
  treeRows,
  varianceWord,
  versionOn,
} from "./model";

describe("periods", () => {
  it("steps months across years by digits", () => {
    expect(addMonths("2026-11", 1)).toBe("2026-12");
    expect(addMonths("2026-12", 1)).toBe("2027-01");
    expect(addMonths("2026-01", -1)).toBe("2025-12");
    expect(addMonths("2026-11", -12)).toBe("2025-11");
  });

  it("names months and years and builds the status period", () => {
    expect(monthLabel("2026-11")).toBe("November 2026");
    expect(monthLabel("2026-01-01")).toBe("January 2026");
    expect(periodLabel("year", "2026-11")).toBe("2026");
    expect(periodParam("month", "2026-11")).toBe("2026-11");
    expect(periodParam("year", "2026-11")).toBe("2026");
  });
});

describe("words", () => {
  it("reads income states the other way round", () => {
    expect(stateLabel({ kind: "expense", state: "over" })).toEqual({ text: "Over", tone: "red" });
    expect(stateLabel({ kind: "expense", state: "projected_over" })).toEqual({ text: "Projected over", tone: "amber" });
    expect(stateLabel({ kind: "expense", state: "on_track" })).toBeNull();
    expect(stateLabel({ kind: "income", state: "above_plan" })).toEqual({ text: "Above plan", tone: "green" });
    expect(stateLabel({ kind: "income", state: "projected_over" })).toBeNull();
  });

  it("names a variance by its sign", () => {
    expect(varianceWord("12.00", "expense")).toBe("under");
    expect(varianceWord("-12.00", "expense")).toBe("over");
    expect(varianceWord("0.00", "expense")).toBe("on budget");
    expect(varianceWord("12.00", "income")).toBe("below plan");
    expect(varianceWord("-12.00", "income")).toBe("above plan");
  });

  it("names the refused line by its category", () => {
    const name = (p: string) => (p === "expenses.dining" ? "Dining out" : p);
    expect(lineErrorText("line 2 (expenses.dining): amount must not be negative", name)).toBe(
      "Dining out: amount must not be negative",
    );
    expect(lineErrorText("something else", name)).toBe("something else");
  });
});

describe("treeRows", () => {
  it("orders by the category tree with headings, sub-allocations and everything else", () => {
    const rows = treeRows([
      statusLine({ category: "expenses.housing" }),
      statusLine({ category: "expenses.food.groceries.organic", parent: "expenses.food.groceries", top_most: false }),
      statusLine({
        category: "expenses.food.groceries",
        everything_else: { budget: "400.00", actual: "100.00", variance: "300.00" },
      }),
      statusLine({ category: "expenses.food.dining" }),
    ]);
    expect(rows.map((r) => `${r.type}:${r.type === "group" ? r.path : r.line.category}:${r.type === "group" ? "" : r.depth}`)).toEqual([
      "group:expenses.food:",
      "line:expenses.food.dining:1",
      "line:expenses.food.groceries:1",
      "line:expenses.food.groceries.organic:2",
      "rest:expenses.food.groceries:2",
      "line:expenses.housing:0",
    ]);
  });
});

describe("chartBars", () => {
  it("scales every bar to its own budget, with one scale for all", () => {
    const [onTrack, over] = chartBars(
      [
        statusLine({ category: "a", budget: "100.00", actual: "50.00", scheduled_remaining: "20.00", expected_to_date: "50.00" }),
        statusLine({ category: "b", budget: "200.00", actual: "250.00", scheduled_remaining: "0.00", expected_to_date: "100.00" }),
      ],
      500,
    );
    // The largest reach is 250/200 = 1.25, so a budget spans 500 / 1.25 = 400px.
    expect(onTrack.track).toBeCloseTo(400);
    expect(onTrack.actual).toBeCloseTo(200);
    expect(onTrack.scheduledEnd).toBeCloseTo(280);
    expect(onTrack.tick).toBeCloseTo(200);
    expect(over.track).toBeCloseTo(400);
    expect(over.actual).toBeCloseTo(500);
    expect(over.tick).toBeCloseTo(200);
  });

  it("caps the overhang at half a budget and draws no track or tick for a zero budget", () => {
    const [big, zero] = chartBars(
      [
        statusLine({ category: "a", budget: "100.00", actual: "900.00", expected_to_date: null }),
        statusLine({ category: "b", budget: "0.00", actual: "10.00", expected_to_date: "0.00" }),
      ],
      300,
    );
    expect(big.track).toBeCloseTo(200);
    expect(big.actual).toBeCloseTo(300);
    expect(big.tick).toBeNull();
    expect(zero.track).toBe(0);
    expect(zero.actual).toBeCloseTo(300);
    expect(zero.tick).toBeNull();
  });
});

describe("applyDate", () => {
  it("is the server's default for the current period and the viewed one otherwise", () => {
    expect(applyDate("monthly", "month", "2026-11", "2026-11", "2026-01-01")).toBeNull();
    expect(applyDate("monthly", "month", "2026-09", "2026-11", "2026-01-01")).toBe("2026-09-01");
    expect(applyDate("yearly", "month", "2026-09", "2026-11", "2026-01-01")).toBe("2026-01-01");
    expect(applyDate("monthly", "year", "2026-03", "2026-11", "2026-01-01")).toBeNull();
    expect(applyDate("monthly", "year", "2025-11", "2026-11", "2025-04-01")).toBe("2025-04-01");
    expect(applyDate("yearly", "year", "2027-01", "2026-11", "2025-04-01")).toBe("2027-01-01");
    expect(applyLabel("month", "2026-09", "2026-11", "2026-01-01")).toBe("September 2026");
    expect(applyLabel("month", "2026-11", "2026-11", "2026-01-01")).toBe("this month");
  });

  it("finds the version in effect on a day", () => {
    const line = budgetLineOut({
      versions: [
        { effective_from: "2026-01-01", period: "monthly", amount: "600.00", month_amounts: null },
        { effective_from: "2026-10-01", period: "monthly", amount: "650.00", month_amounts: null },
      ],
    });
    expect(versionOn(line, "2026-09-01")?.amount).toBe("600.00");
    expect(versionOn(line, "2026-10-01")?.amount).toBe("650.00");
    expect(versionOn(line, "2025-12-01")).toBeNull();
  });

  it("reads income above plan as good news and words an annualized basis", () => {
    expect(stateLabel({ kind: "income", state: "above_plan" })).toEqual({ text: "Above plan", tone: "green" });
    expect(stateLabel({ kind: "income", state: "on_track" })).toBeNull();
    expect(basisLabel("annualized_from_6_months")).toBe("6 months, as a year");
    expect(basisLabel("median_month")).toBe("a typical month");
  });
});

describe("amountEntries", () => {
  it("sends one undated entry from the current month; the server keeps seasonal amounts", () => {
    const seasonal = ["900.0000", ...Array(11).fill(null)];
    const line = budgetLineOut({ month_amounts: seasonal });
    expect(amountEntries(line, "2026-01-01", "current", "650.00")).toEqual([
      { category: "expenses.food.groceries", amount: "650.00", remove: false },
    ]);
    // An explicit null clears them; a viewed month dates the entry.
    expect(amountEntries(line, "2026-01-01", "current", "650.00", null, "2026-09-01")).toEqual([
      { category: "expenses.food.groceries", amount: "650.00", remove: false, effective_from: "2026-09-01", month_amounts: null },
    ]);
  });

  it("restates every version up to now, and the start, from the budget's start", () => {
    const line = budgetLineOut({
      effective_from: "2026-06-01",
      amount: "700.0000",
      versions: [
        { effective_from: "2026-03-01", period: "monthly", amount: "500.0000", month_amounts: null },
        { effective_from: "2026-06-01", period: "monthly", amount: "700.0000", month_amounts: null },
        { effective_from: "2026-12-01", period: "monthly", amount: "800.0000", month_amounts: null },
      ],
    });
    expect(amountEntries(line, "2026-01-01", "start", "650.00").map((e) => e.effective_from)).toEqual([
      "2026-01-01",
      "2026-03-01",
      "2026-06-01",
    ]);
  });

  it("leaves an ended stretch ended and an earlier period's versions alone", () => {
    const line = budgetLineOut({
      period: "yearly",
      effective_from: "2026-01-01",
      amount: "1200.0000",
      versions: [
        { effective_from: "2025-01-01", period: "monthly", amount: "100.0000", month_amounts: null },
        { effective_from: "2025-06-01", period: "monthly", amount: null, month_amounts: null },
        { effective_from: "2026-01-01", period: "yearly", amount: "1200.0000", month_amounts: null },
      ],
    });
    expect(amountEntries(line, "2025-01-01", "start", "1500.00")).toEqual([
      { category: "expenses.food.groceries", period: "yearly", amount: "1500.00", effective_from: "2026-01-01", remove: false },
    ]);
  });
});
