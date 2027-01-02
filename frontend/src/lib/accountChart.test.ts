import { describe, expect, it, vi } from "vitest";
import { balanceChartOut } from "../test/fixtures";
import { chartDefaults, chartPoints, invalidateBalanceChart, readRanges, rememberForecast, writeRanges } from "./accountChart";

const checking = { type: "checking", closed_at: null, default_forecast_days: 30 };
const brokerage = { type: "brokerage", closed_at: null, default_forecast_days: 30 };

describe("chartDefaults (#1144)", () => {
  it("opens every account at the forecast range the server supplies", () => {
    for (const type of ["checking", "savings", "cash", "credit_card"])
      expect(chartDefaults({ type, default_forecast_days: 30 })).toEqual({ history: "3m", forecast: "30" });
    for (const type of ["brokerage", "loan", "property", "retirement"])
      expect(chartDefaults({ type, default_forecast_days: 30 })).toEqual({ history: "1y", forecast: "30" });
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
      forecast: "30",
    });
  });

  it("round-trips a choice, absent at the default, the register's own parameters kept", () => {
    const start = new URLSearchParams("status=expected&start=2026-12-10&end=2026-12-10");
    const written = writeRanges(start, { history: "6m", forecast: "90" }, checking);
    expect(written.toString()).toBe("status=expected&start=2026-12-10&end=2026-12-10&history=6m&forecast=90");
    expect(readRanges(written, checking)).toEqual({ history: "6m", forecast: "90" });

    const back = writeRanges(written, { history: "3m", forecast: "30" }, checking);
    expect(back.toString()).toBe("status=expected&start=2026-12-10&end=2026-12-10");
    // The server supplies the default for brokerage accounts too.
    expect(writeRanges(new URLSearchParams(), { history: "1y", forecast: "30" }, brokerage).toString()).toBe(
      "",
    );
  });

  it("keeps a closed account's forecast off whatever the address says", () => {
    expect(readRanges(new URLSearchParams("forecast=90"), { type: "checking", closed_at: "2026-10-01" }).forecast).toBe(
      "off",
    );
  });
});

describe("the remembered forecast (#1673)", () => {
  const open = (query: string, account: Parameters<typeof readRanges>[1]) =>
    readRanges(new URLSearchParams(query), account).forecast;

  it("opens every cash-flow account at the last choice, Off included, and leaves the others", () => {
    rememberForecast(checking, "365");
    expect(open("", { type: "credit_card", closed_at: null })).toBe("365");
    expect(open("", brokerage)).toBe("30");
    rememberForecast(brokerage, "90");
    expect(open("", { type: "loan", closed_at: null })).toBe("90");
    rememberForecast(checking, "off");
    expect(open("", checking)).toBe("off");
    expect(open("", brokerage)).toBe("90");
  });

  it("gives way to the address and never opens a closed account's forecast", () => {
    rememberForecast(checking, "365");
    expect(open("forecast=30", checking)).toBe("30");
    expect(open("", { type: "checking", closed_at: "2026-10-01" })).toBe("off");
  });

  it("keeps in the address any forecast another device might not open at", () => {
    rememberForecast(checking, "90");
    const at30 = writeRanges(new URLSearchParams("forecast=30"), { history: "6m", forecast: "30" }, checking);
    expect(at30.toString()).toBe("forecast=30&history=6m");
    expect(writeRanges(at30, { history: "3m", forecast: "90" }, checking).toString()).toBe("forecast=90");
  });

  it("ignores a stored value it does not know", () => {
    rememberForecast(checking, "365");
    for (const key of Object.keys(window.localStorage)) window.localStorage.setItem(key, "7");
    expect(open("", checking)).toBe("30");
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
