import { describe, expect, it, vi } from "vitest";
import { balanceHistoryOut } from "../test/fixtures";
import { forecastOut } from "../test/overview";
import { chartDefaults, invalidateBalanceChart, joinSeries, lowestAhead, readRanges, writeRanges } from "./accountChart";

const checking = { type: "checking", closed_at: null };
const brokerage = { type: "brokerage", closed_at: null };

describe("chartDefaults (#1144)", () => {
  it("opens cash-flow accounts at 3M and 30d, every other type at 1Y with the forecast off", () => {
    for (const type of ["checking", "savings", "cash", "credit_card"])
      expect(chartDefaults({ type })).toEqual({ history: "3m", forecast: "30" });
    for (const type of ["brokerage", "loan", "property", "retirement"])
      expect(chartDefaults({ type })).toEqual({ history: "1y", forecast: "off" });
  });

  it("never forecasts a closed account", () => {
    expect(chartDefaults({ type: "checking", closed_at: "2026-10-01T00:00:00Z" })).toEqual({
      history: "3m",
      forecast: "off",
    });
  });
});

describe("the ranges in the query string (#1144)", () => {
  it("reads the defaults when absent or unknown", () => {
    expect(readRanges(new URLSearchParams(""), checking)).toEqual({ history: "3m", forecast: "30" });
    expect(readRanges(new URLSearchParams("history=2w&forecast=7"), brokerage)).toEqual({
      history: "1y",
      forecast: "off",
    });
  });

  it("round-trips a choice, absent at the default, the register's own parameters kept", () => {
    const start = new URLSearchParams("status=expected&start=2026-12-10&end=2026-12-10");
    const written = writeRanges(start, { history: "6m", forecast: "90" }, checking);
    expect(written.toString()).toBe("status=expected&start=2026-12-10&end=2026-12-10&history=6m&forecast=90");
    expect(readRanges(written, checking)).toEqual({ history: "6m", forecast: "90" });

    const back = writeRanges(written, { history: "3m", forecast: "30" }, checking);
    expect(back.toString()).toBe("status=expected&start=2026-12-10&end=2026-12-10");
    // A non-cash account's forecast=30 is not its default, so it stays.
    expect(writeRanges(new URLSearchParams(), { history: "1y", forecast: "30" }, brokerage).toString()).toBe(
      "forecast=30",
    );
  });

  it("keeps a closed account's forecast off whatever the address says", () => {
    expect(readRanges(new URLSearchParams("forecast=90"), { type: "checking", closed_at: "2026-10-01" }).forecast).toBe(
      "off",
    );
  });
});

const history = balanceHistoryOut({
  start: "2026-11-15",
  end: "2026-11-17",
  points: [
    { date: "2026-11-15", balance: "100.0000" },
    { date: "2026-11-16", balance: "250.0000" },
    { date: "2026-11-17", balance: "200.0000" },
  ],
});

describe("joinSeries (#1144)", () => {
  it("is the history alone with the forecast off", () => {
    const joined = joinSeries(history, null, false);
    expect(joined.joinIndex).toBe(-1);
    expect(joined.points.map((p) => p.balance)).toEqual(["100.0000", "250.0000", "200.0000"]);
  });

  it("starts the forecast from start_balance when it differs from the history's today", () => {
    // A future-dated pending row: the header's live balance is 180, the
    // history's as-of-today 200.
    const forecast = forecastOut("a-1", "180.0000", [
      ["2026-11-17", "180.0000"],
      ["2026-11-18", "120.0000"],
    ]);
    const { points, joinIndex } = joinSeries(history, forecast, false);
    expect(points.map((p) => [p.date, p.balance, p.ahead])).toEqual([
      ["2026-11-15", "100.0000", false],
      ["2026-11-16", "250.0000", false],
      ["2026-11-17", "180.0000", false],
      ["2026-11-17", "180.0000", true],
      ["2026-11-18", "120.0000", true],
    ]);
    // Today's point is start_balance, so the line is continuous and agrees with the header.
    expect(joinIndex).toBe(2);
  });

  it("steps at Today for the events due today or overdue (day 0)", () => {
    const forecast = forecastOut("a-1", "200.0000", [
      ["2026-11-17", "140.0000"],
      ["2026-11-18", "140.0000"],
    ]);
    forecast.days[0].events = [
      { label: "Phone", amount: "-60.0000", overdue: true, projected: false, basis: null, certainty: null, range: null, transaction_id: null },
    ];
    const { points, joinIndex } = joinSeries(history, forecast, false);
    expect(points[joinIndex]).toMatchObject({ date: "2026-11-17", balance: "200.0000", ahead: false });
    expect(points[joinIndex + 1]).toMatchObject({ date: "2026-11-17", balance: "140.0000", ahead: true });
    expect(points[joinIndex + 1].day?.events).toHaveLength(1);
  });

  it("appends today after sampled history that ends earlier", () => {
    const sampled = balanceHistoryOut({ points: [{ date: "2026-11-01", balance: "1.0000" }, { date: "2026-11-08", balance: "2.0000" }] });
    const { points, joinIndex } = joinSeries(sampled, forecastOut("a-1", "3.0000", [["2026-11-17", "3.0000"]]), false);
    expect(points.map((p) => p.date)).toEqual(["2026-11-01", "2026-11-08", "2026-11-17", "2026-11-17"]);
    expect(joinIndex).toBe(2);
  });

  it("charts what is owed: balances negated, the band's low and high swapped", () => {
    const card = balanceHistoryOut({ points: [{ date: "2026-11-16", balance: "-300.0000" }, { date: "2026-11-17", balance: "-320.0000" }] });
    const forecast = forecastOut("a-1", "-320.0000", [["2026-11-17", "-320.0000"], ["2026-11-18", "-400.0000"]]);
    forecast.days[1].low = "-450.0000";
    forecast.days[1].high = "-380.0000";
    const { points } = joinSeries(card, forecast, true);
    expect(points.map((p) => p.balance)).toEqual(["300.0000", "320.0000", "320.0000", "400.0000"]);
    expect(points[3].band).toEqual({ low: "380.0000", high: "450.0000" });
  });
});

describe("lowestAhead", () => {
  it("is the first day at the lowest balance, by exact decimal comparison", () => {
    const forecast = forecastOut("a-1", "10.00", [
      ["2026-11-17", "10.00"],
      ["2026-11-18", "-0.01"],
      ["2026-11-19", "-0.0100"],
      ["2026-11-20", "5.00"],
    ]);
    expect(lowestAhead(forecast)?.date).toBe("2026-11-18");
  });
});

describe("what refreshes the Balance card (#1144)", () => {
  it("a merge and the other register changes invalidate the history and the forecast", async () => {
    const { QueryClient } = await import("@tanstack/react-query");
    const { refreshAfterMerge } = await import("../components/register/Merge");
    const qc = new QueryClient();
    const spy = vi.spyOn(qc, "invalidateQueries");
    refreshAfterMerge(qc);
    const keys = spy.mock.calls.map(([filters]) => filters?.queryKey?.[0]);
    expect(keys).toEqual(expect.arrayContaining(["register", "balance-history", "forecast"]));

    spy.mockClear();
    invalidateBalanceChart(qc);
    expect(spy.mock.calls.map(([filters]) => filters?.queryKey)).toEqual([["balance-history"], ["forecast"]]);
  });
});
