/* Geometry for the account page's balance chart (#594).
 *
 * Money stays decimal strings here: the extremes are picked by exact string
 * comparison and every label shows an original string. Only pixel positions
 * go through plotCoordinate (lib/plot.ts), the one place a decimal string
 * may become a number. */

import { formatDate } from "./dates";
import { compareMoney } from "./money";
import { plotCoordinate } from "./plot";

export type ChartPoint = { date: string; balance: string };

export type ChartBox = { width: number; height: number; pad: { t: number; r: number; b: number; l: number } };

export type ChartGeometry = {
  /** Each point's pixel position, in input order. */
  xy: [number, number][];
  /** The line, a monotone curve through every point. */
  line: string;
  /** The line closed down to the plot's bottom edge, for the gradient fill. */
  area: string;
  /** Lowest and highest plotted strings (input values plus any reference). */
  lo: string;
  hi: string;
  /** Pixel y of a decimal string on this scale. */
  y: (value: string) => number;
  /** Pixel x of an ISO date on this scale. */
  x: (isoDate: string) => number;
  /** Bottom edge of the plot area. */
  baseline: number;
};

/** Days since the epoch for an ISO date, so x spacing follows the calendar
 * even where the sampled dates are not evenly spaced (the forced start). */
export function dayNumber(isoDate: string): number {
  const [y, m, d] = isoDate.split("-").map(Number);
  return Date.UTC(y, (m ?? 1) - 1, d ?? 1) / 86_400_000;
}

/** A liability charts what is owed, not the ledger's negative balance (#594):
 * a mortgage paid down reads as a line falling toward zero. */
export const isLiabilityType = (type: string | null | undefined) =>
  type === "loan" || type === "credit_card";

/** A smooth path through `pts` that never overshoots (Fritsch–Carlson
 * monotone cubic): between two equal balances the curve stays flat, so a
 * balance that changed on one day still reads as changing on that day. */
const f = (v: number) => (Math.round(v * 10) / 10).toString();

export function monotonePath(pts: [number, number][]): string {
  const n = pts.length;
  if (n === 0) return "";
  if (n === 1) return `M${f(pts[0][0])},${f(pts[0][1])}`;
  if (n === 2) return `M${f(pts[0][0])},${f(pts[0][1])}L${f(pts[1][0])},${f(pts[1][1])}`;
  const dx: number[] = [];
  const slope: number[] = [];
  for (let i = 0; i < n - 1; i++) {
    dx.push(pts[i + 1][0] - pts[i][0] || 1e-9);
    slope.push((pts[i + 1][1] - pts[i][1]) / dx[i]);
  }
  const tangent: number[] = [slope[0]];
  for (let i = 1; i < n - 1; i++) {
    if (slope[i - 1] * slope[i] <= 0) tangent.push(0);
    else {
      const w1 = 2 * dx[i] + dx[i - 1];
      const w2 = dx[i] + 2 * dx[i - 1];
      tangent.push((w1 + w2) / (w1 / slope[i - 1] + w2 / slope[i]));
    }
  }
  tangent.push(slope[n - 2]);
  let d = `M${f(pts[0][0])},${f(pts[0][1])}`;
  for (let i = 0; i < n - 1; i++) {
    const [x0, y0] = pts[i];
    const [x1, y1] = pts[i + 1];
    const h = dx[i] / 3;
    d += `C${f(x0 + h)},${f(y0 + tangent[i] * h)} ${f(x1 - h)},${f(y1 - tangent[i + 1] * h)} ${f(x1)},${f(y1)}`;
  }
  return d;
}

/** The balance as steps (#1143): it holds level until the next point's day,
 * then moves straight to that point's value on that day's x, so a forecast
 * reads as "nothing changes until a transaction lands". */
export function stepPath(pts: [number, number][]): string {
  if (pts.length === 0) return "";
  let d = `M${f(pts[0][0])},${f(pts[0][1])}`;
  for (let i = 1; i < pts.length; i++) {
    d += `H${f(pts[i][0])}`;
    if (f(pts[i][1]) !== f(pts[i - 1][1])) d += `V${f(pts[i][1])}`;
  }
  return d;
}

/** A band between two step lines (#1144): along `top` left to right as
 * `stepPath` draws it, then back along `bottom` right to left, each step
 * mirrored (up or down at a point's x, then level to the previous point), so
 * the band's edges step on the same days as the line. */
export function stepBandPath(top: [number, number][], bottom: [number, number][]): string {
  if (top.length === 0 || bottom.length !== top.length) return "";
  let d = stepPath(top);
  const n = bottom.length - 1;
  d += `L${f(bottom[n][0])},${f(bottom[n][1])}`;
  for (let i = n; i > 0; i--) {
    if (f(bottom[i][1]) !== f(bottom[i - 1][1])) d += `V${f(bottom[i - 1][1])}`;
    d += `H${f(bottom[i - 1][0])}`;
  }
  return `${d}Z`;
}

/** A line path closed down to `baseline` under its first and last points,
 * for the gradient fill. */
export function areaPath(line: string, pts: [number, number][], baseline: number): string {
  return pts.length > 1
    ? `${line}L${pts[pts.length - 1][0].toFixed(1)},${baseline}L${pts[0][0].toFixed(1)},${baseline}Z`
    : "";
}

/** Scales and paths for `points` (already in the plotted sign) inside `box`.
 * `references` (a floor, zero) widen the value range so they stay visible. */
export function chartGeometry(
  points: ChartPoint[],
  box: ChartBox,
  references: string[] = [],
  otherPoints: ChartPoint[] = [],
): ChartGeometry {
  const values = [...points.map((p) => p.balance), ...otherPoints.map((p) => p.balance), ...references];
  const lo = values.reduce((a, b) => (compareMoney(b, a) < 0 ? b : a), values[0] ?? "0");
  const hi = values.reduce((a, b) => (compareMoney(b, a) > 0 ? b : a), values[0] ?? "0");
  const { width, height, pad } = box;
  const innerH = height - pad.t - pad.b;
  const loY = plotCoordinate(lo);
  const hiY = plotCoordinate(hi);
  // A flat series sits mid-height rather than on an edge; otherwise 8% of
  // headroom above and below keeps the line off the frame.
  const span = hiY - loY;
  const margin = span === 0 ? Math.max(Math.abs(hiY) * 0.1, 1) : span * 0.08;
  const vMin = loY - margin;
  const vMax = hiY + margin;
  const y = (value: string) => pad.t + (1 - (plotCoordinate(value) - vMin) / (vMax - vMin)) * innerH;

  const days = points.map((p) => dayNumber(p.date));
  const otherDays = otherPoints.map((p) => dayNumber(p.date));
  const first = otherDays.reduce((a, b) => Math.min(a, b), days[0] ?? 0);
  const last = otherDays.reduce((a, b) => Math.max(a, b), days[days.length - 1] ?? first);
  const innerW = width - pad.l - pad.r;
  const xOfDay = (day: number) => pad.l + (last === first ? innerW : ((day - first) / (last - first)) * innerW);
  const xy = points.map((p, i): [number, number] => [xOfDay(days[i]), y(p.balance)]);
  const line = monotonePath(xy);
  const baseline = height - pad.b;
  const area = areaPath(line, xy, baseline);
  return { xy, line, area, lo, hi, y, x: (isoDate) => xOfDay(dayNumber(isoDate)), baseline };
}

/** About how far apart the value axis' steps sit, the least they may, and
 * how near the high's or the low's gridline a step may come before its label
 * would crowd theirs (#1369). */
const STEP_ROOM = 55;
const STEP_MIN = 40;
const STEP_CLEAR = 14;

/** `units` × 10^`power` as an exact decimal string (power ≥ 0). */
function scaled(units: number, power: number): string {
  return units === 0 ? "0" : `${units}${"0".repeat(power)}`;
}

/** The value axis' intermediate gridlines (#1369): round values (1, 2 or 5
 * times a power of ten, in whole units) strictly between `lo` and `hi`, as
 * exact decimal strings, about one per 55 px of the `pixels` between their
 * gridlines (never closer than 40), without a step whose label would crowd
 * the high's or the low's. The step size and positions are geometry
 * (plotCoordinate); each value is built from integers, so its label is exact. */
export function axisSteps(lo: string, hi: string, pixels: number): string[] {
  const low = plotCoordinate(lo);
  const high = plotCoordinate(hi);
  const perPixel = (high - low) / pixels;
  if (!(perPixel > 0) || !Number.isFinite(perPixel)) return [];
  const power = Math.floor(Math.log10(perPixel * STEP_ROOM));
  let best: { mantissa: number; power: number; score: number } | null = null;
  for (let p = Math.max(0, power - 1); p <= Math.max(0, power + 1); p++) {
    for (const mantissa of [1, 2, 5]) {
      const apart = (mantissa * 10 ** p) / perPixel;
      const score = Math.abs(Math.log(apart / STEP_ROOM));
      if (apart >= STEP_MIN && (!best || score < best.score)) best = { mantissa, power: p, score };
    }
  }
  if (!best) return [];
  const step = best.mantissa * 10 ** best.power;
  const steps: string[] = [];
  for (let k = Math.ceil(low / step); k * step <= high; k++) {
    const above = (k * step - low) / perPixel;
    if (above >= STEP_CLEAR && pixels - above >= STEP_CLEAR) steps.push(scaled(k * best.mantissa, best.power));
  }
  return steps;
}

/** A labelled tick on the date axis. */
export type AxisTick = { date: string; label: string };

/** Pixels a tick's label needs so its neighbour does not touch it
 * ("Jan 2027" at the axis' 10 px is about 40). */
const TICK_ROOM = 44;

/** The date axis' ticks (#1143): one at each month start from `first` to
 * `last` (inclusive), labelled "Oct", and "Jan 2027" on January. Where a
 * month is narrower than a label (`innerWidth` pixels for the whole span),
 * every third month (January, April, July, October); for a span of more
 * than two years, the years ("2027" on each January, every other year or
 * fewer when even those would touch). Empty when the span holds no tick:
 * the chart then labels its first and last date. */
export function monthTicks(first: string, last: string, innerWidth: number): AxisTick[] {
  const spanDays = dayNumber(last) - dayNumber(first);
  if (spanDays <= 0) return [];
  const perDay = innerWidth / spanDays;
  let [year, month] = first.split("-").map(Number);
  if (!first.endsWith("-01")) [year, month] = month === 12 ? [year + 1, 1] : [year, month + 1];
  const starts: { date: string; year: number; month: number }[] = [];
  for (;;) {
    const date = `${year}-${String(month).padStart(2, "0")}-01`;
    if (date > last) break;
    starts.push({ date, year, month });
    [year, month] = month === 12 ? [year + 1, 1] : [year, month + 1];
  }
  const name = (date: string, month: number, y: number) =>
    month === 1 ? `${formatDate(date).split(" ")[0]} ${y}` : formatDate(date).split(" ")[0];
  if (spanDays > 731) {
    const every = Math.max(1, Math.ceil(TICK_ROOM / (perDay * 365)));
    return starts
      .filter((s) => s.month === 1 && s.year % every === 0)
      .map((s) => ({ date: s.date, label: String(s.year) }));
  }
  const quarterly = perDay * 30 < TICK_ROOM;
  return starts
    .filter((s) => !quarterly || (s.month - 1) % 3 === 0)
    .map((s) => ({ date: s.date, label: name(s.date, s.month, s.year) }));
}

/** The index of the point nearest pixel `px` horizontally (binary search;
 * `xy` is ascending in x). */
export function nearestIndex(xy: [number, number][], px: number): number {
  if (xy.length === 0) return -1;
  let lo = 0;
  let hi = xy.length - 1;
  while (hi - lo > 1) {
    const mid = (lo + hi) >> 1;
    if (xy[mid][0] < px) lo = mid;
    else hi = mid;
  }
  let at = Math.abs(xy[lo][0] - px) <= Math.abs(xy[hi][0] - px) ? lo : hi;
  // Two points on one day (today's balance, then the forecast's day 0 after
  // today's events, #1144): the pointer reads the later.
  while (at + 1 < xy.length && xy[at + 1][0] === xy[at][0]) at++;
  return at;
}

/** How near, in pixels, the pointer must come to a scheduled day for the
 * chart to snap to it (#1442): half the 24 px target of its mark. */
export const SNAP_PX = 12;

/** The point the pointer at `px` reads (#1442): the nearest scheduled day
 * when one is within `SNAP_PX`, else the nearest point. `scheduled` holds
 * indexes into `xy`. */
export function snapIndex(xy: [number, number][], px: number, scheduled: readonly number[]): number {
  let snapped = -1;
  let best = SNAP_PX;
  for (const i of scheduled) {
    const at = xy[i];
    if (!at) continue;
    const off = Math.abs(at[0] - px);
    // Within SNAP_PX inclusive; on a tie the later day, as nearestIndex
    // reads the later of two points on one x.
    if (off < best || (off === best && i > snapped)) {
      best = off;
      snapped = i;
    }
  }
  return snapped >= 0 ? snapped : nearestIndex(xy, px);
}

/** The scheduled day `[` (`-1`) or `]` (`+1`) moves to from `current` (#1442):
 * the previous or next one, the first or last from nowhere (`current` -1),
 * staying put at either end. -1 when there are none. */
export function scheduledStep(scheduled: readonly number[], current: number, direction: -1 | 1): number {
  const days = [...scheduled].sort((a, b) => a - b);
  if (days.length === 0) return -1;
  if (current < 0) return direction > 0 ? days[0] : days[days.length - 1];
  if (direction > 0) return days.find((i) => i > current) ?? days[days.length - 1];
  return [...days].reverse().find((i) => i < current) ?? days[0];
}
