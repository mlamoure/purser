import { useEffect, useId, useMemo, useState } from "react";
import type { KeyboardEvent, PointerEvent, ReactNode } from "react";
import { formatDate } from "../lib/dates";
import { formatMoney, formatMoneyCompact, moneySign } from "../lib/money";
import { chartGeometry, dayNumber, monotonePath, nearestIndex, type ChartPoint } from "../lib/balanceChart";
import { useWidth } from "../lib/useWidth";
import { Segmented, type SegmentedOption } from "./Segmented";
import { ErrorText } from "./ui";

const PAD = { t: 20, r: 12, b: 26, l: 12 };

/** A dot on a notable point (the window's low or high), named in its tooltip. */
export type TrendMark = { index: number; label: string };

/** A dashed warning line at a value (an account's floor), labelled at the
 * right. `id` names it for tests: `data-testid="chart-<id>"`. */
export type TrendReference = { id: string; value: string; label: string };

/** A small dot on a point that carries an event (a forecast's bill), its
 * tooltip the event; hollow for one that is only projected. */
export type TrendDot = { index: number; title: string; hollow?: boolean };

/** A point's range, pessimistic to optimistic (a forecast's estimate band). */
export type TrendBand = { low: string; high: string };

/** "Nov 3" for a short window, "Nov 2025" for a long one. */
function axisDate(iso: string, spanDays: number): string {
  const full = formatDate(iso); // "Nov 3, 2025"
  const [monthDay, year] = full.split(", ");
  if (!year) return full;
  return spanDays > 200 ? `${monthDay.split(" ")[0]} ${year}` : monthDay;
}

/** The balance chart's drawing, reusable (#594, #818): one line over a soft
 * gradient fill in the primary token, gridlines at the window's high and low,
 * zero when the series crosses it, optional reference lines, marks, event
 * dots and an estimate band, a dashed projected part (the forecast, #829),
 * today's dot, and a crosshair that follows the pointer or the arrow keys. The line
 * draws itself in once per `drawKey` (skipped under prefers-reduced-motion).
 *
 * Optional pieces around it: a `header` (given the hovered point, or null, so
 * the hovered day can replace a summary without a tooltip) and a `range`
 * switch at the right. Values stay decimal strings end to end; only pixel
 * positions become numbers (lib/balanceChart.ts). Clicking a day, or Enter on
 * it, hands its date to `onPick`. */
export function TrendChart<R extends string = string>({
  points,
  currency,
  label,
  drawKey,
  loading = false,
  error = null,
  empty = null,
  marks = [],
  references = [],
  dots = [],
  band = null,
  dashFrom,
  nowIndex,
  spanDays,
  header,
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
  /** A skeleton while the first load runs. */
  loading?: boolean;
  error?: string | null;
  /** Said in the plot area when loaded but `points` is null. */
  empty?: ReactNode;
  marks?: TrendMark[];
  references?: TrendReference[];
  dots?: TrendDot[];
  /** One range per point, shaded behind the line (`data-testid="chart-band"`);
   * ignored unless it covers every point. */
  band?: TrendBand[] | null;
  /** The line is dashed from this point on: what follows is projected. */
  dashFrom?: number;
  /** The point that is today, drawn as the pulsing dot (default: the last;
   * a forecast's is the first). */
  nowIndex?: number;
  /** Days the window covers, for the axis date format (default: the points'). */
  spanDays?: number;
  header?: (hovered: ChartPoint | null) => ReactNode;
  range?: { value: R; options: readonly SegmentedOption<R>[]; onChange: (value: R) => void };
  onPick?: (date: string) => void;
  /** The plot's height in pixels (default 220, 180 when narrow): the
   * register keeps its chart short so the rows stay in view (#824). */
  height?: number;
}) {
  const [active, setActive] = useState<number | null>(null);
  const [containerRef, width] = useWidth<HTMLDivElement>();
  const gradientId = useId().replace(/:/g, "");
  const height = fixedHeight ?? (width < 520 ? 180 : 220);
  const money = (v: string | null | undefined) => formatMoney(v, { currency });

  const view = useMemo(() => {
    if (!points || points.length < 2) return null;
    const banded = band && band.length === points.length ? band : null;
    const geometry = chartGeometry(
      points,
      { width, height, pad: PAD },
      [...references.map((r) => r.value), ...(banded ?? []).flatMap((b) => [b.low, b.high])],
    );
    // The band: along the highs left to right, back along the lows.
    let bandPath: string | null = null;
    if (banded) {
      const top = geometry.xy.map(([x], i): [number, number] => [x, geometry.y(banded[i].high)]);
      const bottom = geometry.xy.map(([x], i): [number, number] => [x, geometry.y(banded[i].low)]).reverse();
      bandPath = `${monotonePath(top)}${monotonePath(bottom).replace(/^M/, "L")}Z`;
    }
    // Where the dashed (projected) part starts, in pixels.
    const dashX =
      dashFrom != null && dashFrom >= 0 && dashFrom < points.length - 1 ? geometry.xy[dashFrom][0] : null;
    // Zero gets a line only when the series actually crosses it.
    const crossesZero = moneySign(geometry.lo) < 0 && moneySign(geometry.hi) > 0;
    const span = spanDays ?? dayNumber(points[points.length - 1].date) - dayNumber(points[0].date);
    const now = nowIndex != null && nowIndex >= 0 && nowIndex < points.length ? nowIndex : points.length - 1;
    return { points, geometry, crossesZero, spanDays: span, bandPath, dashX, now };
  }, [points, references, band, dashFrom, nowIndex, spanDays, width, height]);

  const rangeValue = range?.value;
  useEffect(() => setActive(null), [rangeValue]);

  const move = (event: PointerEvent<SVGSVGElement>) => {
    if (!view) return;
    const box = event.currentTarget.getBoundingClientRect();
    const px = ((event.clientX - box.left) / (box.width || width)) * width;
    setActive(nearestIndex(view.geometry.xy, px));
  };
  const keys = (event: KeyboardEvent<SVGSVGElement>) => {
    if (!view) return;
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

  const hovered = view && active != null ? view.points[active] : null;
  const hoveredXY = view && active != null ? view.geometry.xy[active] : null;

  return (
    <>
      {(header || range) && (
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0">{header?.(hovered)}</div>
          {range && (
            <Segmented label="Range" options={range.options} value={range.value} onChange={range.onChange} />
          )}
        </div>
      )}

      <div ref={containerRef} className="relative mt-3" style={{ height }}>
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
            className="block cursor-crosshair touch-pan-y rounded-lg outline-none focus-visible:ring-2 focus-visible:ring-ring"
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

            {view.bandPath && (
              <path data-testid="chart-band" d={view.bandPath} fill="var(--chart-band)" stroke="none" />
            )}

            {/* The fill is uncovered left to right in step with the line. */}
            <clipPath id={`${gradientId}-reveal`}>
              <rect className="chart-reveal" x={0} y={0} width={width} height={height} />
            </clipPath>
            {view.dashX != null && (
              <>
                <clipPath id={`${gradientId}-known`}>
                  <rect x={0} y={0} width={view.dashX} height={height} />
                </clipPath>
                <clipPath id={`${gradientId}-projected`}>
                  <rect x={view.dashX} y={0} width={Math.max(0, width - view.dashX)} height={height} />
                </clipPath>
              </>
            )}
            <path
              className="chart-rise"
              d={view.geometry.area}
              fill={`url(#${gradientId})`}
              clipPath={`url(#${gradientId}-reveal)`}
            />
            <path
              className="chart-draw"
              data-testid="chart-line"
              d={view.geometry.line}
              pathLength={1}
              fill="none"
              stroke="var(--color-primary)"
              strokeWidth={2.25}
              strokeLinecap="round"
              strokeLinejoin="round"
              clipPath={view.dashX != null ? `url(#${gradientId}-known)` : undefined}
            />
            {/* The projected part: the same line, dashed, uncovered with the fill. */}
            {view.dashX != null && (
              <g clipPath={`url(#${gradientId}-reveal)`}>
                <path
                  data-testid="chart-projected"
                  d={view.geometry.line}
                  fill="none"
                  stroke="var(--color-primary)"
                  strokeWidth={2.25}
                  strokeDasharray="5 5"
                  strokeLinejoin="round"
                  clipPath={`url(#${gradientId}-projected)`}
                />
              </g>
            )}

            {dots.map(({ index, title, hollow }, i) =>
              index >= 0 && index < view.points.length ? (
                <circle
                  key={i}
                  className="chart-pop"
                  cx={view.geometry.xy[index][0]}
                  cy={view.geometry.xy[index][1]}
                  r={2.75}
                  fill={hollow ? "var(--color-card)" : "var(--color-primary)"}
                  stroke="var(--color-primary)"
                  strokeWidth={1.5}
                >
                  <title>{title}</title>
                </circle>
              ) : null,
            )}

            {/* Marks on any point but today's, which has its own dot. */}
            {marks.map(({ index, label: markLabel }) =>
              index >= 0 && index < view.points.length && index !== view.now ? (
                <circle
                  key={markLabel}
                  className="chart-pop"
                  cx={view.geometry.xy[index][0]}
                  cy={view.geometry.xy[index][1]}
                  r={3.5}
                  fill="var(--color-card)"
                  stroke="var(--color-primary)"
                  strokeWidth={1.75}
                >
                  <title>{`${markLabel} ${money(view.points[index].balance)} · ${formatDate(view.points[index].date)}`}</title>
                </circle>
              ) : null,
            )}

            {/* Today: a dot with a soft pulse once the line arrives. */}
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

            <g className="text-muted-foreground" fontSize={10} fill="currentColor">
              <text x={PAD.l} y={height - 8}>
                {axisDate(view.points[0].date, view.spanDays)}
              </text>
              <text x={width / 2} y={height - 8} textAnchor="middle">
                {axisDate(view.points[Math.floor((view.points.length - 1) / 2)].date, view.spanDays)}
              </text>
              <text x={width - PAD.r} y={height - 8} textAnchor="end">
                {axisDate(view.points[view.points.length - 1].date, view.spanDays)}
              </text>
            </g>
          </svg>
        )}
      </div>
    </>
  );
}
