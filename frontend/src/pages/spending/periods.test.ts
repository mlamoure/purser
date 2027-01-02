import { describe, expect, it } from "vitest";
import {
  chartMonths,
  customRange,
  describeRange,
  paramsForMonth,
  previousName,
  resolvePeriod,
  stepPeriod,
} from "./periods";

const TODAY = "2026-11-17";
const at = (query: string, today = TODAY) => resolvePeriod(new URLSearchParams(query), today);

describe("resolvePeriod", () => {
  it("is this month to date by default, against the same days of last month", () => {
    expect(at("")).toEqual({
      key: "this-month",
      start: "2026-11-01",
      end: "2026-11-17",
      previous: { start: "2026-10-01", end: "2026-10-17" },
    });
  });

  it("keeps a month's last day the last day of the month before", () => {
    expect(at("", "2026-11-30").previous).toEqual({ start: "2026-10-01", end: "2026-10-31" });
    expect(at("", "2026-03-31").previous).toEqual({ start: "2026-02-01", end: "2026-02-28" });
  });

  it("names last month, this quarter, this year and the last 12 months", () => {
    expect(at("period=last-month")).toMatchObject({
      start: "2026-10-01",
      end: "2026-10-31",
      previous: { start: "2026-09-01", end: "2026-09-30" },
    });
    expect(at("period=this-quarter")).toMatchObject({
      start: "2026-10-01",
      end: "2026-11-17",
      previous: { start: "2026-07-01", end: "2026-08-17" },
    });
    expect(at("period=this-year")).toMatchObject({
      start: "2026-01-01",
      end: "2026-11-17",
      previous: { start: "2025-01-01", end: "2025-11-17" },
    });
    expect(at("period=last-12-months")).toMatchObject({
      start: "2025-12-01",
      end: "2026-11-17",
      previous: { start: "2024-12-01", end: "2025-11-17" },
    });
  });

  it("crosses a year for last month in January", () => {
    expect(at("period=last-month", "2026-01-09")).toMatchObject({
      start: "2025-12-01",
      end: "2025-12-31",
      previous: { start: "2025-11-01", end: "2025-11-30" },
    });
  });

  it("compares whole custom months with as many months before", () => {
    expect(at("period=custom&start=2026-03-01&end=2026-03-31")).toMatchObject({
      key: "custom",
      previous: { start: "2026-02-01", end: "2026-02-28" },
    });
    expect(at("period=custom&start=2026-01-01&end=2026-03-31").previous).toEqual({
      start: "2025-10-01",
      end: "2025-12-31",
    });
  });

  it("compares any other custom range with the same number of days before it", () => {
    expect(at("period=custom&start=2026-03-10&end=2026-03-19").previous).toEqual({
      start: "2026-02-28",
      end: "2026-03-09",
    });
  });

  it("falls back to this month for an unusable custom range or an unknown period", () => {
    expect(at("period=custom&start=2026-03-19&end=2026-03-10").key).toBe("this-month");
    expect(at("period=custom&start=2026-02-30&end=2026-03-10").key).toBe("this-month");
    expect(at("period=custom").key).toBe("this-month");
    expect(at("period=fortnight").key).toBe("this-month");
  });
});

describe("customRange", () => {
  it("accepts one day and refuses malformed or backwards ranges", () => {
    expect(customRange("2026-05-05", "2026-05-05")).toEqual({ start: "2026-05-05", end: "2026-05-05" });
    expect(customRange("2026-5-5", "2026-05-06")).toBeNull();
    expect(customRange("2026-05-06", "2026-05-05")).toBeNull();
    expect(customRange(null, "2026-05-05")).toBeNull();
  });
});

describe("stepPeriod", () => {
  it.each([
    ["this-quarter", "2026-07-01", "2026-09-30"],
    ["this-year", "2025-01-01", "2025-12-31"],
    ["last-12-months", "2024-12-01", "2025-11-30"],
  ])("steps through complete historical periods for %s and returns to the live period", (key, start, end) => {
    const current = new URLSearchParams({ period: key, view: "payees" });
    const live = resolvePeriod(current, TODAY);
    expect(stepPeriod(live, TODAY, current, 1)).toBeNull();
    const older = stepPeriod(live, TODAY, current, -1)!;
    expect(older.get("view")).toBe("payees");
    const historical = resolvePeriod(older, TODAY);
    expect(historical).toMatchObject({ key, start, end, anchored: true });
    expect(stepPeriod(historical, TODAY, older, 1)).toEqual(current);
  });
});

describe("describeRange", () => {
  it("words a range for the subtitle", () => {
    expect(describeRange({ start: "2026-11-01", end: "2026-11-17" })).toBe("November 1 to November 17, 2026");
    expect(describeRange({ start: "2026-10-01", end: "2026-10-31" })).toBe("October 2026");
    expect(describeRange({ start: "2026-10-05", end: "2026-10-05" })).toBe("October 5, 2026");
    expect(describeRange({ start: "2025-12-01", end: "2026-11-17" })).toBe(
      "December 1, 2025 to November 17, 2026",
    );
  });
});

describe("previousName", () => {
  it("names a month, a year or the period before", () => {
    expect(previousName({ start: "2026-10-01", end: "2026-10-17" }, TODAY)).toBe("October");
    expect(previousName({ start: "2025-12-01", end: "2025-12-31" }, "2026-01-09")).toBe("December 2025");
    expect(previousName({ start: "2025-01-01", end: "2025-11-17" }, TODAY)).toBe("2025");
    expect(previousName({ start: "2026-07-01", end: "2026-08-17" }, TODAY)).toBe("the period before");
  });
});

describe("chartMonths", () => {
  it("shows the twelve months ending with the period", () => {
    const months = chartMonths({ start: "2026-11-01", end: "2026-11-17" });
    expect(months).toHaveLength(12);
    expect(months[0]).toBe("2025-12");
    expect(months[11]).toBe("2026-11");
    expect(chartMonths({ start: "2026-03-01", end: "2026-03-31" }).at(-1)).toBe("2026-03");
  });

  it("shows every month of a longer period, at most 200", () => {
    const months = chartMonths({ start: "2024-06-01", end: "2026-11-17" });
    expect(months).toHaveLength(30);
    expect(months[0]).toBe("2024-06");
    expect(chartMonths({ start: "1990-01-01", end: "2026-11-17" })).toHaveLength(200);
  });
});

describe("paramsForMonth", () => {
  const current = new URLSearchParams("period=this-year&view=payees");

  it("opens this month and last month by name", () => {
    expect(paramsForMonth("2026-11", TODAY, current).toString()).toBe("view=payees");
    expect(paramsForMonth("2026-10", TODAY, current).toString()).toBe("period=last-month&view=payees");
  });

  it("opens any other month as a custom range", () => {
    const next = paramsForMonth("2026-02", TODAY, current);
    expect(next.get("period")).toBe("custom");
    expect(next.get("start")).toBe("2026-02-01");
    expect(next.get("end")).toBe("2026-02-28");
    expect(next.get("view")).toBe("payees");
  });
});
