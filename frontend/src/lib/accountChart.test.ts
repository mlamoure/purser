import { afterEach, describe, expect, it, vi } from "vitest";
import { balanceChartOut } from "../test/fixtures";
import { chartDefaults, chartPoints, invalidateBalanceChart, readRanges, rememberForecast, writeRanges } from "./accountChart";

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
  afterEach(() => window.localStorage.clear());

  it("remembers Off and lets a link override the choice only on open accounts", () => {
    rememberForecast("off");
    expect(readRanges(new URLSearchParams(), checking).forecast).toBe("off");
    expect(readRanges(new URLSearchParams("forecast=90"), checking).forecast).toBe("90");
    rememberForecast("365");
    expect(readRanges(new URLSearchParams(), { ...checking, closed_at: "2026-10-01" }).forecast).toBe("off");
  });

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

describe("chartPoints (#1333)", () => {
  it("takes the read's points as drawn, without working out any figure", () => {
    const points = chartPoints(balanceChartOut());
    expect(points.map((p) => [p.date, p.balance, p.ahead, p.scheduled])).toEqual([
      ["2026-11-01", "100.0000", false, 0],
      ["2026-11-02", "250.0000", false, 0],
      ["2026-11-03", "200.0000", false, 0],
      ["2026-11-03", "200.0000", true, 0],
      ["2026-11-04", "80.0000", true, 2],
      ["2026-11-05", "480.0000", true, 1],
    ]);
    expect(points.every((p) => p.band === undefined)).toBe(true);
  });
});

describe("what refreshes the Balance card (#1144)", () => {
  it("a merge and the other register changes invalidate the chart read", async () => {
    const { QueryClient } = await import("@tanstack/react-query");
    const { refreshAfterMerge } = await import("../components/register/Merge");
    const qc = new QueryClient();
    const spy = vi.spyOn(qc, "invalidateQueries");
    refreshAfterMerge(qc);
    const keys = spy.mock.calls.map(([filters]) => filters?.queryKey?.[0]);
    expect(keys).toEqual(expect.arrayContaining(["register", "balance-chart", "forecast"]));

    spy.mockClear();
    invalidateBalanceChart(qc);
    expect(spy.mock.calls.map(([filters]) => filters?.queryKey)).toEqual([["balance-chart"], ["forecast"]]);
  });
});
