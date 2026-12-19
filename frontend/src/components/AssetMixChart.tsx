import { useMemo, useState } from "react";
import type { KeyboardEvent, PointerEvent } from "react";
import { chartGeometry, dayNumber, monthTicks, nearestIndex } from "../lib/balanceChart";
import type { AllocationHistory, MixPoint } from "../lib/allocation";
import { formatDate } from "../lib/dates";
import { ASSET_CLASS_LABELS, assetClassColor, assetClassLabel, type AssetClass } from "../lib/labels";
import { formatMoney } from "../lib/money";
import { useWidth } from "../lib/useWidth";
import { cn } from "../lib/utils";
import { FollowCard } from "./Tooltip";

const PAD = { t: 8, r: 12, b: 26, l: 12 };
const DAY_CARD_WIDTH = 290;
const CLASSES = Object.keys(ASSET_CLASS_LABELS) as AssetClass[];

/** A share the server sends at one place: "54.0" -> "54.0%". */
const shareText = (share: string | null | undefined) => (share == null ? "—" : `${share}%`);

/** A day's classes with a value, in class order. */
const shownClasses = (point: MixPoint) =>
  CLASSES.filter((c) => point.classes[c] && Number(point.classes[c].value) !== 0);

/** "Mix over time" (#1345, decision 349): each class's `bar_share` on each
 * of the chart's days, stacked to the full height in the class colours. A
 * class that is not positive that day (negative account cash) has no
 * `bar_share` and is not drawn; the day card lists it with its value and
 * share. Every share comes from GET /investments/allocation/history; only
 * the pixel positions are numbers here. The x scale, the month ticks and
 * the nearest day are the balance chart's (`chartGeometry`, `monthTicks`,
 * `nearestIndex`); the day card is a `FollowCard` (decision 210). */
export function AssetMixChart({ data, label, currency = "USD", stale = false, height = 200 }: {
  data: AllocationHistory;
  label: string;
  currency?: string;
  stale?: boolean;
  height?: number;
}) {
  const [containerRef, width] = useWidth<HTMLDivElement>();
  const [active, setActive] = useState<number | null>(null);
  const points = data.points;

  const view = useMemo(() => {
    if (points.length < 2) return null;
    // The days' x scale and the baseline are the balance chart's; the
    // shares fill the plot from 0% at the baseline to 100% at its top.
    const geometry = chartGeometry(points.map((p) => ({ date: p.date, balance: "0" })), { width, height, pad: PAD });
    const y = (share: number) => geometry.baseline - (share / 100) * (geometry.baseline - PAD.t);
    const xs = points.map((p) => geometry.x(p.date));
    const xy = xs.map((x): [number, number] => [x, y(100)]);
    const below = points.map(() => 0);
    const bands = CLASSES.flatMap((c) => {
      const tops = points.map((p, i) => below[i] + Math.max(0, Number(p.classes[c]?.bar_share ?? 0)));
      if (tops.every((top, i) => top === below[i])) return [];
      const fwd = tops.map((top, i) => `${xs[i].toFixed(1)},${y(top).toFixed(1)}`);
      const back = below.map((bottom, i) => `${xs[i].toFixed(1)},${y(bottom).toFixed(1)}`).reverse();
      tops.forEach((top, i) => { below[i] = top; });
      return [{ assetClass: c, path: `M${[...fwd, ...back].join("L")}Z` }];
    });
    const first = points[0].date;
    const last = points[points.length - 1].date;
    const ticks = monthTicks(first, last, width - PAD.l - PAD.r).map((t) => {
      const x = geometry.x(t.date);
      const anchor: "start" | "middle" | "end" = x < PAD.l + 16 ? "start" : x > width - PAD.r - 16 ? "end" : "middle";
      return { ...t, x, anchor };
    });
    return { geometry, xy, bands, ticks, first, last, span: dayNumber(last) - dayNumber(first) };
  }, [points, width, height]);

  const legend = CLASSES.filter((c) => data.end_shares[c] != null && Number(data.end_shares[c]) !== 0);
  const hovered = !stale && view && active != null ? points[active] ?? null : null;
  const select = (index: number) => setActive(index);
  const move = (event: PointerEvent<SVGSVGElement>) => {
    if (!view || stale) return;
    const box = event.currentTarget.getBoundingClientRect();
    select(nearestIndex(view.xy, ((event.clientX - box.left) / (box.width || width)) * width));
  };
  const keys = (event: KeyboardEvent<SVGSVGElement>) => {
    if (!view || stale) return;
    const last = points.length - 1;
    const current = active ?? last;
    const step = event.shiftKey ? 7 : 1;
    if (event.key === "ArrowLeft") select(Math.max(0, current - step));
    else if (event.key === "ArrowRight") select(Math.min(last, current + step));
    else if (event.key === "Home") select(0);
    else if (event.key === "End") select(last);
    else if (event.key === "Escape") setActive(null);
    else return;
    event.preventDefault();
  };
  const x = hovered && view ? view.xy[active!][0] : 0;
  const cardWidth = Math.min(DAY_CARD_WIDTH, width);
  const cardLeft = Math.round(Math.min(Math.max(x - cardWidth / 2, 0), width - cardWidth));
  const axisDate = (iso: string) => {
    const [monthDay, year] = formatDate(iso).split(", ");
    return year && view && view.span > 200 ? `${monthDay.split(" ")[0]} ${year}` : monthDay;
  };

  return (
    <>
      <ul aria-label="Shares at the end of the period" className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
        {legend.map((c) => (
          <li key={c} className="flex items-center gap-1.5">
            <span aria-hidden="true" className="inline-block size-2.5 rounded-sm" style={{ background: assetClassColor(c) }} />
            {assetClassLabel(c)} {shareText(data.end_shares[c])}
          </li>
        ))}
      </ul>
      <div aria-live="polite" data-testid="chart-header" className={cn("mt-1 h-6 text-sm", stale && "opacity-50")}>
        {hovered && (
          <>
            <span className="font-semibold">{formatMoney(hovered.total, { currency })}</span>
            <span className="ml-2 text-xs text-muted-foreground">{formatDate(hovered.date)}</span>
          </>
        )}
      </div>
      <div ref={containerRef} className="relative mt-1" style={{ height }} aria-busy={stale || undefined}>
        {!view ? (
          <p className="flex h-full items-center justify-center text-sm text-muted-foreground">No mix for this period.</p>
        ) : (
          <>
            <svg width={width} height={height} viewBox={`0 0 ${width} ${height}`} role="img" aria-label={label} tabIndex={0}
              data-stale={stale || undefined}
              className={cn("block cursor-crosshair touch-pan-y rounded-lg outline-none transition-opacity focus-visible:ring-2 focus-visible:ring-ring", stale && "opacity-50")}
              onPointerMove={move} onPointerDown={move}
              onPointerLeave={(event) => { if (event.pointerType !== "touch") setActive(null); }}
              onPointerCancel={() => setActive(null)} onKeyDown={keys} onBlur={() => setActive(null)}>
              {view.bands.map((b) => (
                <path key={b.assetClass} data-class={b.assetClass} d={b.path} fill={assetClassColor(b.assetClass)} />
              ))}
              {hovered && (
                <line data-testid="chart-crosshair" pointerEvents="none" x1={x} x2={x} y1={PAD.t} y2={view.geometry.baseline}
                  stroke="var(--color-foreground)" strokeOpacity={0.7} strokeDasharray="3 3" />
              )}
              <g className="text-muted-foreground" fontSize={10} fill="currentColor" data-testid="chart-axis">
                {view.ticks.length > 0 ? view.ticks.map((t) => (
                  <g key={t.date}>
                    <line x1={t.x} x2={t.x} y1={view.geometry.baseline} y2={view.geometry.baseline + 4} stroke="currentColor" strokeOpacity={0.6} />
                    <text x={t.x} y={height - 8} textAnchor={t.anchor}>{t.label}</text>
                  </g>
                )) : (
                  <>
                    <text x={PAD.l} y={height - 8}>{axisDate(view.first)}</text>
                    <text x={width - PAD.r} y={height - 8} textAnchor="end">{axisDate(view.last)}</text>
                  </>
                )}
              </g>
            </svg>
            <FollowCard left={cardLeft} top={height + 2} width={cardWidth} hidden={!hovered}>
              {hovered && (
                <table className="w-full text-xs tabular-nums" aria-label={formatDate(hovered.date)}>
                  <caption className="mb-1 text-left font-semibold">{formatDate(hovered.date)}</caption>
                  <tbody>
                    {shownClasses(hovered).map((c) => (
                      <tr key={c}>
                        <td className="pr-2">
                          <span className="flex items-center gap-1.5 whitespace-nowrap text-muted-foreground">
                            <span aria-hidden="true" className="inline-block size-2 rounded-sm" style={{ background: assetClassColor(c) }} />
                            {assetClassLabel(c)}
                          </span>
                        </td>
                        <td className="pr-2 text-right">{formatMoney(hovered.classes[c].value, { currency })}</td>
                        <td className="text-right">{shareText(hovered.classes[c].share)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </FollowCard>
          </>
        )}
      </div>
    </>
  );
}
