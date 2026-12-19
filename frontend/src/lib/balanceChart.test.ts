/* Balance chart geometry (#594). Money arrives as decimal strings; only the
 * pixel output is numeric. */

import { describe, expect, it } from "vitest";
import {
  areaPath,
  axisSteps,
  chartGeometry,
  dayNumber,
  isLiabilityType,
  monotonePath,
  monthTicks,
  nearestIndex,
  scheduledStep,
  snapIndex,
  SNAP_PX,
  stepBandPath,
  stepPath,
} from "./balanceChart";

const box = { width: 400, height: 200, pad: { t: 10, r: 10, b: 10, l: 10 } };

/** Every coordinate pair in an SVG path string. */
const coords = (d: string) => [...d.matchAll(/(-?[\d.]+),(-?[\d.]+)/g)].map((m) => [Number(m[1]), Number(m[2])]);

describe("monotonePath", () => {
  it("handles the trivial cases", () => {
    expect(monotonePath([])).toBe("");
    expect(monotonePath([[1, 2]])).toBe("M1,2");
    expect(monotonePath([[0, 0], [10, 5]])).toBe("M0,0L10,5");
  });

  it("never overshoots: a flat run stays flat and a step stays inside its neighbours", () => {
    const d = monotonePath([[0, 50], [10, 50], [20, 10], [30, 10]]);
    for (const [, y] of coords(d)) {
      expect(y).toBeGreaterThanOrEqual(10);
      expect(y).toBeLessThanOrEqual(50);
    }
    // The first segment's control points sit on the flat line.
    expect(d.startsWith("M0,50C3.3,50 6.7,50 10,50")).toBe(true);
  });
});

describe("chartGeometry", () => {
  const points = [
    { date: "2026-01-01", balance: "100.0000" },
    { date: "2026-01-02", balance: "300.0000" },
    { date: "2026-01-11", balance: "200.0000" },
  ];

  it("spaces x by calendar day and picks extremes by exact comparison", () => {
    const g = chartGeometry(points, box);
    expect(g.lo).toBe("100.0000");
    expect(g.hi).toBe("300.0000");
    const [x0, x1, x2] = g.xy.map(([x]) => x);
    expect(x0).toBe(10);
    expect(x2).toBe(390);
    expect(x1 - x0).toBeCloseTo((x2 - x0) / 10);
    // Higher balances sit higher (smaller y), inside the padding.
    expect(g.xy[1][1]).toBeLessThan(g.xy[0][1]);
    for (const [, y] of g.xy) {
      expect(y).toBeGreaterThan(10);
      expect(y).toBeLessThan(190);
    }
    expect(g.area.endsWith(`L390.0,190L10.0,190Z`)).toBe(true);
  });

  it("widens the range to keep a reference line in view", () => {
    const g = chartGeometry(points, box, ["-50.00"]);
    expect(g.lo).toBe("-50.00");
    expect(g.y("-50.00")).toBeGreaterThan(g.xy[0][1]);
  });

  it("centres a flat series", () => {
    const g = chartGeometry(
      [
        { date: "2026-01-01", balance: "0" },
        { date: "2026-01-02", balance: "0" },
      ],
      box,
    );
    expect(g.xy[0][1]).toBeCloseTo(100);
  });
});

describe("helpers", () => {
  it("nearestIndex finds the closest x", () => {
    const xy: [number, number][] = [[0, 0], [10, 0], [30, 0]];
    expect(nearestIndex(xy, -5)).toBe(0);
    expect(nearestIndex(xy, 14)).toBe(1);
    expect(nearestIndex(xy, 21)).toBe(2);
    expect(nearestIndex(xy, 99)).toBe(2);
    expect(nearestIndex([], 5)).toBe(-1);
  });

  it("snapIndex reads a scheduled day within 12 px, else the nearest point (#1442)", () => {
    // Points every 20 px; day 2 (x 40) is scheduled.
    const xy: [number, number][] = [0, 20, 40, 60, 80].map((x) => [x, 0]);
    expect(SNAP_PX).toBe(12);
    expect(snapIndex(xy, 52, [2])).toBe(2); // nearest is day 3 (x 60): 12 px snaps
    expect(snapIndex(xy, 53, [2])).toBe(3); // 13 px: no snap
    expect(snapIndex(xy, 28, [2])).toBe(2);
    expect(snapIndex(xy, 9, [])).toBe(0);
    // Two scheduled days equally near: the later, as nearestIndex reads.
    expect(snapIndex(xy, 50, [2, 3])).toBe(3);
    expect(snapIndex(xy, 47, [2, 3])).toBe(2);
  });

  it("scheduledStep moves to the previous or next scheduled day (#1442)", () => {
    const days = [9, 3, 6];
    expect(scheduledStep(days, -1, 1)).toBe(3);
    expect(scheduledStep(days, -1, -1)).toBe(9);
    expect(scheduledStep(days, 3, 1)).toBe(6);
    expect(scheduledStep(days, 4, 1)).toBe(6);
    expect(scheduledStep(days, 4, -1)).toBe(3);
    expect(scheduledStep(days, 9, 1)).toBe(9);
    expect(scheduledStep(days, 3, -1)).toBe(3);
    expect(scheduledStep([], 2, 1)).toBe(-1);
  });

  it("dayNumber counts whole days", () => {
    expect(dayNumber("2026-03-01") - dayNumber("2026-02-01")).toBe(28);
  });

  it("charts a liability as what is owed", () => {
    expect(isLiabilityType("loan")).toBe(true);
    expect(isLiabilityType("credit_card")).toBe(true);
    expect(isLiabilityType("checking")).toBe(false);
  });
});

describe("stepPath (#1143)", () => {
  it("holds each balance level until the next day's x, then moves straight to it", () => {
    expect(stepPath([])).toBe("");
    expect(stepPath([[10, 50]])).toBe("M10,50");
    expect(
      stepPath([
        [10, 50],
        [20, 80],
        [30, 80],
        [40, 20.04],
      ]),
    ).toBe("M10,50H20V80H30H40V20");
  });

  it("closes a line down to the baseline for the fill", () => {
    expect(areaPath("M10,50L40,20", [[10, 50], [40, 20]], 100)).toBe("M10,50L40,20L40.0,100L10.0,100Z");
    expect(areaPath("", [[10, 50]], 100)).toBe("");
  });

  it("places an ISO date on the x scale", () => {
    const g = chartGeometry(
      [
        { date: "2026-01-01", balance: "1" },
        { date: "2026-01-11", balance: "2" },
      ],
      box,
    );
    expect(g.x("2026-01-01")).toBe(10);
    expect(g.x("2026-01-06")).toBe(200);
    expect(g.x("2026-01-11")).toBe(390);
  });
});

describe("monthTicks (#1143)", () => {
  const labels = (first: string, last: string, width: number) => monthTicks(first, last, width).map((t) => t.label);

  it("a 30-day window holds one month start; seven days none", () => {
    expect(monthTicks("2026-12-05", "2027-01-04", 870)).toEqual([{ date: "2027-01-01", label: "Jan 2027" }]);
    expect(labels("2026-11-01", "2026-11-30", 870)).toEqual(["Nov"]);
    expect(labels("2026-12-05", "2026-12-12", 870)).toEqual([]);
  });

  it("a year ticks every month when there is room, every third month when not", () => {
    expect(labels("2025-12-05", "2026-12-05", 870)).toEqual([
      "Jan 2026", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    ]);
    expect(labels("2025-12-05", "2026-12-05", 360)).toEqual(["Jan 2026", "Apr", "Jul", "Oct"]);
  });

  it("a five-year window ticks the years, fewer when even those would touch", () => {
    expect(labels("2021-12-05", "2026-12-05", 870)).toEqual(["2022", "2023", "2024", "2025", "2026"]);
    expect(labels("2016-12-05", "2026-12-05", 300)).toEqual(["2018", "2020", "2022", "2024", "2026"]);
  });
});

describe("two points on one day (#1144)", () => {
  it("nearestIndex reads the later of two points at one x", () => {
    const xy: [number, number][] = [[0, 0], [10, 5], [10, 8], [20, 1]];
    expect(nearestIndex(xy, 9)).toBe(2);
    expect(nearestIndex(xy, 10)).toBe(2);
    expect(nearestIndex(xy, 11)).toBe(2);
    expect(nearestIndex(xy, 19)).toBe(3);
  });

  it("stepBandPath steps both edges on the line's days and closes", () => {
    const top: [number, number][] = [[0, 10], [10, 4], [20, 4]];
    const bottom: [number, number][] = [[0, 10], [10, 8], [20, 6]];
    expect(stepBandPath(top, bottom)).toBe("M0,10H10V4H20L20,6V8H10V10H0Z");
  });
});

describe("axisSteps (#1369)", () => {
  it("picks the round step (1, 2 or 5 times a power of ten) nearest one per 55 px", () => {
    // 0 to 560,672.48 over 208 px: 100k would be 37 px apart, 200k is 74.
    expect(axisSteps("0", "560672.48", 208)).toEqual(["200000", "400000"]);
    // The same span over 600 px: 50k is 53 px apart.
    expect(axisSteps("0", "560672.48", 600)).toEqual(
      ["50000", "100000", "150000", "200000", "250000", "300000", "350000", "400000", "450000", "500000"],
    );
    expect(axisSteps("1000", "2000", 200)).toEqual(["1200", "1400", "1600", "1800"]);
  });

  it("drops a step whose label would crowd the high's or the low's", () => {
    // 100 per 55 px: 1,000 sits 5.5 px above the low, 1,400 about 11 px under the high.
    expect(axisSteps("990", "1420", 236.5)).toEqual(["1100", "1200", "1300"]);
  });

  it("keeps exact strings for large values and handles a range below zero", () => {
    expect(axisSteps("0", "3000000000", 200)).toEqual(["1000000000", "2000000000"]);
    expect(axisSteps("-500", "500", 200)).toEqual(["-400", "-200", "0", "200", "400"]);
  });

  it("steps in whole units only, and has none for a flat range or no height", () => {
    expect(axisSteps("0", "2", 200)).toEqual(["1"]);
    expect(axisSteps("0", "0.5", 200)).toEqual([]);
    expect(axisSteps("5", "5", 200)).toEqual([]);
    expect(axisSteps("0", "100", 0)).toEqual([]);
  });
});
