import { useEffect, useId, useMemo, useState } from "react";
import type { KeyboardEvent, PointerEvent, ReactNode } from "react";
import { formatDate } from "../lib/dates";
import { compareMoney, formatMoney, formatMoneyCompact, moneySign } from "../lib/money";
import {
  areaPath,
  chartGeometry,
  dayNumber,
  monotonePath,
  monthTicks,
  nearestIndex,
  stepBandPath,
  stepPath,
  type ChartPoint,
} from "../lib/balanceChart";
import { useWidth } from "../lib/useWidth";
import { Segmented, type SegmentedOption } from "./Segmented";
import { FollowCard } from "./Tooltip";
import { ErrorText } from "./ui";

const PAD = { t: 20, r: 12, b: 26, l: 12 };

/** Below this width the range switch always sits on a row of its own. */
const NARROW = 520;

/** Past this many days the event dots would merge into a fringe: none drawn. */
const DOTS_MAX_SPAN = 120;

/** About how wide one character of the axis' 10 px labels is, for telling
 * whether two labels would touch. */
const AXIS_CHAR = 6;

/** The widest a day card is (narrower when the chart is). */
const DAY_CARD_WIDTH = 300;

/** A ring on a notable point (the window's low or high), its words ("Low
 * $3,540.11 · Dec 19, 2026") in that day's card. `direct` also writes them
 * beside the ring, below the point on the side away from the nearer edge
 * (the lowest point has no line under it), in the destructive colour when the
 * point is projected and below a reference. */
export type TrendMark = { index: number; label: string; direct?: boolean };

/** A dashed warning line at a value (an account's floor), labelled at the
 * right. `id` names it for tests: `data-testid="chart-<id>"`. Projected days
 * (from `dashFrom`) below it are shaded down to the line in the destructive
 * colour (`data-testid="chart-shortfall"`), unless `shade` is false: on a
 * chart of what is owed, below the line is good news (#1144). */
export type TrendReference = { id: string; value: string; label: string; shade?: boolean };

/** A point's range, pessimistic to optimistic (a forecast's estimate band). */
export type TrendBand = { low: string; high: string };

/** "Nov 3" for a short window, "Nov 2025" for a long one: the axis' fallback
 * when the window holds no month tick. */
function axisDate(iso: string, spanDays: number): string {
  const full = formatDate(iso); // "Nov 3, 2025"
  const [monthDay, year] = full.split(", ");
  if (!year) return full;
  return spanDays > 200 ? `${monthDay.split(" ")[0]} ${year}` : monthDay;
}

/** The balance chart's drawing, reusable (#594, #818): one line over a soft
 * gradient fill in the primary token, gridlines at the window's high and low,
 * zero when the series crosses it, optional reference lines, marks, event
 * dots and an estimate band, today's dot, month ticks on the date axis, and a
 * crosshair that follows the pointer or the arrow keys. From `dashFrom` on the
 * line is dashed steps with no fill (#1143): not happened yet, and a balance
 * moves only on the day something lands.
 *
 * The draw-in (#594, #1152) is one left-to-right reveal at one pace: the
 * line, its fill, the dashed part, the band, the shortfall shade, the Today
 * divider and a mark's words all sit behind one clip that widens across the
 * plot, so the line runs through Today without a gap or a wait and nothing
 * shows right of the reveal's edge. The dots and rings pop when it ends;
 * gridlines, references and the axis are there from the start. It plays once
 * per `drawKey` (skipped under prefers-reduced-motion). While `stale` (a new
 * range is loading) the chart on screen stays, dimmed and without a
 * crosshair, until the caller hands over the new data and key.
 *
 * Hovering never changes the page's layout (#1143, decision 216); this is
 * the component's contract, not each caller's care:
 *
 * - `title` (static: a heading, a total) sits at the left of the `range`
 *   switch's row.
 * - `header(hovered)` is one row of fixed height that cannot wrap (what does
 *   not fit is clipped; the row is a size container, so its content can
 *   drop parts with container-query classes as it narrows), and it is the chart's
 *   live region: the hovered day's
 *   balance and date, or a summary at rest. Without a title the switch
 *   shares this row at its right; below 520 px wide it always sits on its own
 *   row above it, hovered or not.
 * - `dayCard(point, index)` returns the active day's figures (or null for no
 *   card); they hang below the plot under the crosshair in a FollowCard, out
 *   of the page flow, with the day's mark words under them. Visual only: the
 *   header row speaks the day.
 *
 * Values stay decimal strings end to end; only pixel positions become numbers
 * (lib/balanceChart.ts). Clicking a day, or Enter on it, hands its date to
 * `onPick`. */
export function TrendChart<R extends string = string>({
  points,
  currency,
  label,
  drawKey,
  stale = false,
  loading = false,
  error = null,
  empty = null,
  marks = [],
  references = [],
  dots = [],
  band = null,
  dashFrom,
  nowIndex,
  todayLine = false,
  spanDays,
  title,
  header,
  dayCard,
  range,
  onPick,
  height: fixedHeight,
}: {
  /** The series in plotted sign, or null when there is nothing to draw. */
  points: ChartPoint[] | null;
  currency: string;
  /** What the chart shows, for a screen reader (the svg's name). */
  label: string;
  /** Changing it replays the draw-in (a new range, not a background refetch). */
  drawKey: string;
  /** The chart on screen is for the previous range while the new one loads:
   * drawn dimmed, no crosshair, until fresh points arrive with a new key. */
  stale?: boolean;
  /** A skeleton while the first load runs. */
  loading?: boolean;
  error?: string | null;
  /** Said in the plot area when loaded but `points` is null. */
  empty?: ReactNode;
  marks?: TrendMark[];
  references?: TrendReference[];
  /** Indexes of the points that carry events (a forecast's bills): one small
   * ring each, none when the window spans more than 120 days. */
  dots?: number[];
  /** One range per point, shaded behind the line (`data-testid="chart-band"`);
   * ignored unless it has an entry per point. A point's entry may be null
   * up to the first one that has a range: the band then covers only the
   * points from there on (a forecast after its history, #1144), in steps
   * when they are all in the dashed part. */
  band?: (TrendBand | null)[] | null;
  /** From this point on the line is dashed steps without fill: not happened
   * yet (a forecast from today, index 0). */
  dashFrom?: number;
  /** The point that is today, drawn as the pulsing dot (default: the last;
   * a forecast's is the first). */
  nowIndex?: number;
  /** A vertical divider through today's point, labelled "Today" above the
   * plot (`data-testid="chart-today"`): history to its left, forecast to its
   * right (#1144). */
  todayLine?: boolean;
  /** Days the window covers, for the axis' fallback dates (default: the points'). */
  spanDays?: number;
  /** Static content left of the range switch: a heading, a total. */
  title?: ReactNode;
  /** The live row: given the hovered point, or null at rest. One fixed-height
   * line; see above. */
  header?: (hovered: ChartPoint | null) => ReactNode;
  /** The active day's card content, or null for none. */
  dayCard?: (point: ChartPoint, index: number) => ReactNode;
  range?: { value: R; options: readonly SegmentedOption<R>[]; onChange: (value: R) => void };
  onPick?: (date: string) => void;
  /** The plot's height in pixels at full width (default 220); below 520 px
   * wide it is always 180. */
  height?: number;
}) {
  const [active, setActive] = useState<number | null>(null);
  const [containerRef, width] = useWidth<HTMLDivElement>();
  const gradientId = useId().replace(/:/g, "");
  const reveal = `${gradientId}-reveal`;
  const revealUrl = `url(#${reveal})`;
  const narrow = width < NARROW;
  const height = narrow ? 180 : (fixedHeight ?? 220);
  const money = (v: string | null | undefined) => formatMoney(v, { currency });

  const view = useMemo(() => {
    if (!points || points.length < 2) return null;
    // The band's points: every one from the first with a range (none
    // missing after it), else no band.
    const bandFrom = band && band.length === points.length ? band.findIndex((b) => b != null) : -1;
    const banded =
      band && bandFrom >= 0 && band.slice(bandFrom).every((b) => b != null) ? (band.slice(bandFrom) as TrendBand[]) : null;
    const geometry = chartGeometry(
      points,
      { width, height, pad: PAD },
      [...references.map((r) => r.value), ...(banded ?? []).flatMap((b) => [b.low, b.high])],
    );
    const { xy, baseline } = geometry;
    // What has happened is the smooth line over its fill; from dashFrom on,
    // dashed steps without fill.
    const dash = dashFrom != null && dashFrom >= 0 && dashFrom < points.length - 1 ? dashFrom : null;
    // The band: along the highs left to right, back along the lows; in
    // steps, like the line, when it lies in the dashed part.
    let bandPath: string | null = null;
    if (banded && banded.length > 1) {
      const span = xy.slice(bandFrom);
      const top = span.map(([x], i): [number, number] => [x, geometry.y(banded[i].high)]);
      const bottom = span.map(([x], i): [number, number] => [x, geometry.y(banded[i].low)]);
      bandPath =
        dash != null && bandFrom >= dash
          ? stepBandPath(top, bottom)
          : `${monotonePath(top)}${monotonePath([...bottom].reverse()).replace(/^M/, "L")}Z`;
    }
    const knownXY = dash == null ? xy : xy.slice(0, dash + 1);
    const line = dash == null ? geometry.line : knownXY.length > 1 ? monotonePath(knownXY) : "";
    const area = dash == null ? geometry.area : areaPath(line, knownXY, baseline);
    const projected = dash == null ? null : stepPath(xy.slice(dash));
    // A projected day below a reference: the step's span from the reference
    // down to the line (compared as decimals; only the pixels are numbers).
    let shortfall = "";
    if (dash != null) {
      for (const ref of references.filter((r) => r.shade !== false)) {
        const refY = geometry.y(ref.value).toFixed(1);
        for (let i = dash; i < points.length - 1; i++) {
          if (compareMoney(points[i].balance, ref.value) >= 0) continue;
          const [x0, y0] = xy[i];
          shortfall += `M${x0.toFixed(1)},${refY}H${xy[i + 1][0].toFixed(1)}V${y0.toFixed(1)}H${x0.toFixed(1)}Z`;
        }
      }
    }
    const below = (i: number) =>
      dash != null &&
      i >= dash &&
      references.some((r) => r.shade !== false && compareMoney(points[i].balance, r.value) < 0);
    // Zero gets a line only when the series actually crosses it.
    const crossesZero = moneySign(geometry.lo) < 0 && moneySign(geometry.hi) > 0;
    const first = points[0].date;
    const last = points[points.length - 1].date;
    const span = spanDays ?? dayNumber(last) - dayNumber(first);
    const now = nowIndex != null && nowIndex >= 0 && nowIndex < points.length ? nowIndex : points.length - 1;
    const ticks = monthTicks(first, last, width - PAD.l - PAD.r).map((t) => {
      const x = geometry.x(t.date);
      const anchor: "start" | "middle" | "end" = x < PAD.l + 16 ? "start" : x > width - PAD.r - 16 ? "end" : "middle";
      return { ...t, x, anchor };
    });
    // A lone tick (a 30-day window holds one month start) does not say where
    // the window begins: the first date is labelled at the left edge too,
    // unless the two labels would touch (widths estimated per character).
    let startLabel: string | null = null;
    if (ticks.length === 1) {
      const [tick] = ticks;
      const text = axisDate(first, span);
      const tickWidth = tick.label.length * AXIS_CHAR;
      const tickLeft = tick.anchor === "start" ? tick.x : tick.anchor === "end" ? tick.x - tickWidth : tick.x - tickWidth / 2;
      if (tickLeft - (PAD.l + text.length * AXIS_CHAR) >= 8) startLabel = text;
    }
    const shownDots =
      dayNumber(last) - dayNumber(first) > DOTS_MAX_SPAN
        ? []
        : dots.filter((i) => i >= 0 && i < points.length && i !== now);
    return { points, geometry, line, area, projected, shortfall, below, crossesZero, span, bandPath, now, ticks, startLabel, shownDots };
  }, [points, references, band, dashFrom, nowIndex, spanDays, dots, width, height]);

  const rangeValue = range?.value;
  useEffect(() => setActive(null), [rangeValue]);

  const move = (event: PointerEvent<SVGSVGElement>) => {
    if (!view || stale) return;
    const box = event.currentTarget.getBoundingClientRect();
    const px = ((event.clientX - box.left) / (box.width || width)) * width;
    setActive(nearestIndex(view.geometry.xy, px));
  };
  const keys = (event: KeyboardEvent<SVGSVGElement>) => {
    if (!view || stale) return;
    const last = view.points.length - 1;
    const current = active ?? last;
    const step = event.shiftKey ? 7 : 1;
    if (event.key === "ArrowLeft") setActive(Math.max(0, current - step));
    else if (event.key === "ArrowRight") setActive(Math.min(last, current + step));
    else if (event.key === "Home") setActive(0);
    else if (event.key === "End") setActive(last);
    else if (event.key === "Enter" && active != null) onPick?.(view.points[active].date);
    else if (event.key === "Escape") setActive(null);
    else return;
    event.preventDefault();
  };

  // A stale chart answers no hover: its days are the previous range's.
  const hovered = view && active != null && !stale ? view.points[active] : null;
  const hoveredXY = view && active != null && !stale ? view.geometry.xy[active] : null;
  // The active day's card: the caller's figures, then the day's mark words.
  const markWords = (m: TrendMark, p: ChartPoint, date: string) => `${m.label} ${money(p.balance)} · ${date}`;
  const cardMarks =
    view && hovered && active != null
      ? marks.filter((m) => m.index === active && m.index !== view.now).map((m) => markWords(m, hovered, formatDate(hovered.date)))
      : [];
  const cardBody = hovered && active != null ? (dayCard?.(hovered, active) ?? null) : null;
  const cardWidth = Math.min(DAY_CARD_WIDTH, width);
  const cardLeft = hoveredXY ? Math.round(Math.min(Math.max(hoveredXY[0] - cardWidth / 2, 0), width - cardWidth)) : 0;

  const rangeSwitch = range && (
    <Segmented label="Range" options={range.options} value={range.value} onChange={range.onChange} />
  );
  // The switch shares the live row only when there is no title and room.
  const rangeOnTop = Boolean(range) && (title != null || narrow || !header);

  return (
    <>
      {(title != null || rangeOnTop) && (
        <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-2">
          {title != null && <div className="min-w-0 flex-1">{title}</div>}
          {rangeOnTop && rangeSwitch}
        </div>
      )}
      {header && (
        <div className={`flex items-center gap-3${title != null || rangeOnTop ? " mt-1" : ""}`}>
          <div
            aria-live="polite"
            data-testid="chart-header"
            className={`@container flex h-7 min-w-0 flex-1 items-center gap-x-2 overflow-hidden whitespace-nowrap transition-opacity${stale ? " opacity-50" : ""}`}
          >
            {header(hovered)}
          </div>
          {!rangeOnTop && <div className="shrink-0">{rangeSwitch}</div>}
        </div>
      )}

      <div ref={containerRef} className="relative mt-3" style={{ height }} aria-busy={stale || undefined}>
        {error && <ErrorText>{error}</ErrorText>}
        {!view && loading && <div aria-hidden="true" className="h-full w-full animate-pulse rounded-lg bg-muted" />}
        {!view && !loading && empty && (
          <p className="flex h-full items-center justify-center text-sm text-muted-foreground">{empty}</p>
        )}
        {view && (
          <svg
            key={drawKey}
            width={width}
            height={height}
            viewBox={`0 0 ${width} ${height}`}
            role="img"
            aria-label={label}
            tabIndex={0}
            data-stale={stale || undefined}
            className={`block cursor-crosshair touch-pan-y rounded-lg outline-none transition-opacity focus-visible:ring-2 focus-visible:ring-ring${stale ? " opacity-50" : ""}`}
            onPointerMove={move}
            onPointerDown={move}
            onPointerLeave={() => setActive(null)}
            onClick={() => hovered && onPick?.(hovered.date)}
            onKeyDown={keys}
            onBlur={() => setActive(null)}
          >
            <defs>
              <linearGradient id={gradientId} x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor="var(--color-primary)" stopOpacity={0.28} />
                <stop offset="100%" stopColor="var(--color-primary)" stopOpacity={0} />
              </linearGradient>
              {/* The one reveal: every part of the series sits behind this
                  clip, which widens from the left edge across the plot. */}
              <clipPath id={reveal}>
                <rect className="chart-reveal" x={0} y={0} width={width} height={height} />
              </clipPath>
            </defs>

            {/* Gridlines at the window's high and low, labelled with those
                exact strings; zero and the references when they matter. */}
            {[view.geometry.hi, view.geometry.lo].map((v, i) => (
              <g key={i} className="text-muted-foreground">
                <line
                  x1={PAD.l}
                  x2={width - PAD.r}
                  y1={view.geometry.y(v)}
                  y2={view.geometry.y(v)}
                  stroke="var(--color-border)"
                />
                {/* The high's label sits above its line and the low's below,
                    each haloed in the card colour so the curve never runs
                    through the digits. */}
                <text
                  x={PAD.l}
                  y={view.geometry.y(v) + (i === 0 ? -5 : 12)}
                  fontSize={10}
                  fill="currentColor"
                  stroke="var(--color-card)"
                  strokeWidth={3}
                  paintOrder="stroke"
                >
                  {formatMoneyCompact(v, { currency })}
                </text>
              </g>
            ))}
            {view.crossesZero && (
              <line
                x1={PAD.l}
                x2={width - PAD.r}
                y1={view.geometry.y("0")}
                y2={view.geometry.y("0")}
                stroke="var(--color-muted-foreground)"
                strokeOpacity={0.5}
              />
            )}

            {/* Under the reference lines: the band and the shortfall shade. */}
            <g clipPath={revealUrl} data-testid="chart-reveal-under">
              {view.bandPath && (
                <path data-testid="chart-band" d={view.bandPath} fill="var(--chart-band)" stroke="none" />
              )}
              {view.shortfall && (
                <path
                  data-testid="chart-shortfall"
                  d={view.shortfall}
                  fill="var(--color-destructive)"
                  fillOpacity={0.35}
                  stroke="none"
                />
              )}
            </g>

            {references.map((ref) => (
              <g key={ref.id} data-testid={`chart-${ref.id}`}>
                <line
                  x1={PAD.l}
                  x2={width - PAD.r}
                  y1={view.geometry.y(ref.value)}
                  y2={view.geometry.y(ref.value)}
                  stroke="var(--color-warning)"
                  strokeDasharray="4 4"
                />
                <text
                  x={width - PAD.r}
                  y={view.geometry.y(ref.value) - 5}
                  fontSize={10}
                  textAnchor="end"
                  fill="var(--color-warning)"
                >
                  {ref.label} {formatMoneyCompact(ref.value, { currency })}
                </text>
              </g>
            ))}

            {/* Over them: the fill, the solid line, the dashed part, the
                Today divider and the marks' words. */}
            <g clipPath={revealUrl} data-testid="chart-reveal-over">
              {view.area && <path data-testid="chart-area" d={view.area} fill={`url(#${gradientId})`} />}
              {view.line && (
                <path
                  data-testid="chart-line"
                  d={view.line}
                  fill="none"
                  stroke="var(--color-primary)"
                  strokeWidth={2.25}
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
              )}
              {view.projected && (
                <path
                  data-testid="chart-projected"
                  d={view.projected}
                  fill="none"
                  stroke="var(--color-primary)"
                  strokeWidth={2.25}
                  strokeDasharray="5 5"
                  strokeLinejoin="round"
                />
              )}
              {todayLine && (
                <g data-testid="chart-today" pointerEvents="none">
                  <line
                    x1={view.geometry.xy[view.now][0]}
                    x2={view.geometry.xy[view.now][0]}
                    y1={PAD.t - 6}
                    y2={view.geometry.baseline}
                    stroke="var(--color-muted-foreground)"
                    strokeOpacity={0.55}
                  />
                  <text
                    x={view.geometry.xy[view.now][0]}
                    y={PAD.t - 9}
                    fontSize={10}
                    fontWeight={600}
                    textAnchor={
                      view.geometry.xy[view.now][0] < PAD.l + 16
                        ? "start"
                        : view.geometry.xy[view.now][0] > width - PAD.r - 16
                          ? "end"
                          : "middle"
                    }
                    fill="var(--color-foreground)"
                  >
                    Today
                  </text>
                </g>
              )}
              {marks.map((mark) => {
                const { index, direct } = mark;
                if (!direct || index < 0 || index >= view.points.length || index === view.now) return null;
                const [cx, cy] = view.geometry.xy[index];
                const right = cx < width / 2;
                return (
                  <text
                    key={mark.label}
                    data-testid="chart-mark-label"
                    x={right ? cx + 8 : cx - 8}
                    y={Math.min(cy + 16, height - 20)}
                    textAnchor={right ? "start" : "end"}
                    fontSize={11}
                    fontWeight={600}
                    fill={view.below(index) ? "var(--color-destructive)" : "var(--color-foreground)"}
                    stroke="var(--color-card)"
                    strokeWidth={3}
                    paintOrder="stroke"
                  >
                    {markWords(mark, view.points[index], formatDate(view.points[index].date).split(", ")[0])}
                  </text>
                );
              })}
            </g>

            {view.shownDots.map((index) => (
              <circle
                key={index}
                data-testid="chart-dot"
                className="chart-pop"
                cx={view.geometry.xy[index][0]}
                cy={view.geometry.xy[index][1]}
                r={2.75}
                fill="var(--color-card)"
                stroke="var(--color-primary)"
                strokeWidth={1.5}
              />
            ))}

            {/* Marks' rings on any point but today's, which has its own dot;
                they pop, like the event dots, when the reveal ends. */}
            {marks.map(({ index, label: markLabel }) => {
              if (index < 0 || index >= view.points.length || index === view.now) return null;
              const [cx, cy] = view.geometry.xy[index];
              return (
                <circle
                  key={markLabel}
                  className="chart-pop"
                  cx={cx}
                  cy={cy}
                  r={3.5}
                  fill="var(--color-card)"
                  stroke={view.below(index) ? "var(--color-destructive)" : "var(--color-primary)"}
                  strokeWidth={1.75}
                />
              );
            })}

            {/* Today: a dot that pops when the reveal ends, then a soft pulse. */}
            {(() => {
              const [cx, cy] = view.geometry.xy[view.now];
              return (
                <g>
                  <circle className="chart-pulse" cx={cx} cy={cy} r={4} fill="var(--color-primary)" />
                  <circle className="chart-pop" cx={cx} cy={cy} r={4} fill="var(--color-primary)" stroke="var(--color-card)" strokeWidth={2} />
                </g>
              );
            })()}

            {hoveredXY && (
              <g pointerEvents="none" data-testid="chart-crosshair">
                <line
                  x1={hoveredXY[0]}
                  x2={hoveredXY[0]}
                  y1={PAD.t - 8}
                  y2={view.geometry.baseline}
                  stroke="var(--color-muted-foreground)"
                  strokeOpacity={0.6}
                  strokeDasharray="3 3"
                />
                <circle cx={hoveredXY[0]} cy={hoveredXY[1]} r={5} fill="var(--color-primary)" stroke="var(--color-card)" strokeWidth={2} />
              </g>
            )}

            {/* The date axis: a short tick and label at each month start (or
                quarter, or year), the first date too beside a lone tick, else
                the window's first and last date. */}
            <g className="text-muted-foreground" fontSize={10} fill="currentColor" data-testid="chart-axis">
              {view.startLabel && (
                <text x={PAD.l} y={height - 8} data-testid="chart-axis-start">
                  {view.startLabel}
                </text>
              )}
              {view.ticks.length > 0 ? (
                view.ticks.map((t) => (
                  <g key={t.date}>
                    <line
                      x1={t.x}
                      x2={t.x}
                      y1={view.geometry.baseline}
                      y2={view.geometry.baseline + 4}
                      stroke="currentColor"
                      strokeOpacity={0.6}
                    />
                    <text
                      x={t.x}
                      y={height - 8}
                      textAnchor={t.anchor}
                    >
                      {t.label}
                    </text>
                  </g>
                ))
              ) : (
                <>
                  <text x={PAD.l} y={height - 8}>
                    {axisDate(view.points[0].date, view.span)}
                  </text>
                  <text x={width - PAD.r} y={height - 8} textAnchor="end">
                    {axisDate(view.points[view.points.length - 1].date, view.span)}
                  </text>
                </>
              )}
            </g>
          </svg>
        )}
        {view && (
          <FollowCard
            left={cardLeft}
            top={height + 2}
            width={cardWidth}
            hidden={cardBody == null && cardMarks.length === 0}
          >
            {cardBody}
            {cardMarks.map((words) => (
              <p key={words} className="text-xs font-medium text-muted-foreground">
                {words}
              </p>
            ))}
          </FollowCard>
        )}
      </div>
    </>
  );
}
