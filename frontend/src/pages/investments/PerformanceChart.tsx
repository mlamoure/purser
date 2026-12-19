import type { ReactNode } from "react";
import { PUT_IN_COLOR, PUT_IN_LABEL } from "../../components/ChartLegend";
import { TrendChart, type TrendLine } from "../../components/TrendChart";
import type { ChartPoint } from "../../lib/balanceChart";
import { formatDate } from "../../lib/dates";
import { formatMoney } from "../../lib/money";
import {
  BENCHMARK_COLORS,
  benchmarkLabel,
  growthText,
  toneOf,
  type Performance,
} from "../../lib/performance";

export type ChartMode = "value" | "growth";

export const CHART_MODES: { value: ChartMode; label: string }[] = [
  { value: "value", label: "Value" },
  { value: "growth", label: "Growth %" },
];



/** The value of investments over the period (#1344, decision 325): the
 * value, the dashed "Starting value plus money added" with the gap labelled
 * at the right edge, and each benchmark given the same deposits; or, in
 * Growth %, the time-weighted line and each benchmark's own growth. Every
 * point and the gap's figure come from GET /investments/performance with
 * `chart=true`; this only draws. `benchmarks: false` leaves them out (the
 * Holdings hero). */
export function PerformanceChart({
  data,
  mode = "value",
  benchmarks = true,
  currency = "USD",
  label,
  stale,
  heading,
  height,
}: {
  data: Performance;
  mode?: ChartMode;
  benchmarks?: boolean;
  currency?: string;
  label: string;
  stale?: boolean;
  heading?: ReactNode;
  height?: number;
}) {
  const money = (v: string | null | undefined) => formatMoney(v, { currency });
  const shown = benchmarks ? data.benchmarks : [];
  const growth = mode === "growth";
  const pick = (p: Performance["series"][number]) => (growth ? p.growth : p.value);
  const points: ChartPoint[] = data.series.flatMap((p) => {
    const v = pick(p);
    return v == null ? [] : [{ date: p.date, balance: v }];
  });
  const lines: TrendLine[] = [];
  if (!growth) {
    lines.push({
      id: "put-in",
      points: data.series.map((p) => ({ date: p.date, balance: p.put_in })),
      color: PUT_IN_COLOR,
      dash: "5 4",
    });
  }
  shown.forEach((_b, k) => {
    const pts = data.series.flatMap((p) => {
      const v = p.benchmarks[k]?.[growth ? 1 : 0];
      return v == null ? [] : [{ date: p.date, balance: v }];
    });
    if (pts.length > 1) lines.push({ id: `benchmark-${k}`, points: pts, color: BENCHMARK_COLORS[k] });
  });
  const gain = data.figures?.gain;
  const gap = !growth && gain != null
    ? {
      to: "put-in",
      label: `${formatMoney(gain, { currency, places: 0, signDisplay: "always" })} gain`,
      // A zero gain is neutral, neither green nor red.
      tone: ({ default: undefined, positive: "positive", negative: "negative" } as const)[toneOf(gain)],
    }
    : null;
  const format = growth ? growthText : undefined;
  const byDate = new Map(data.series.map((p) => [p.date, p]));

  return (
    <TrendChart
      points={points.length > 1 ? points : null}
      additionalLines={lines}
      currency={currency}
      label={label}
      drawKey={`${mode}:${data.period.start}:${data.period.end}:${shown.map((b) => b.symbol).join(",")}`}
      stale={stale}
      empty={growth ? "No growth line for this period." : "No value in this period."}
      formatValue={format}
      gap={gap}
      title={heading}
      height={height}
      valueSteps
      header={(hovered) => {
        const p = hovered && byDate.get(hovered.date);
        if (!p) return null;
        return (
          <span className="text-sm">
            <span className="font-semibold">{growth ? (p.growth == null ? "—" : growthText(p.growth)) : money(p.value)}</span>
            <span className="ml-2 text-xs text-muted-foreground">{formatDate(p.date)}</span>
          </span>
        );
      }}
      dayCard={(hovered) => {
        const p = byDate.get(hovered.date);
        if (!p) return null;
        const rows: [string, string][] = growth
          ? [["Your investments", p.growth == null ? "—" : growthText(p.growth)]]
          : [["Value", money(p.value)], [PUT_IN_LABEL, money(p.put_in)], ["Gain", formatMoney(p.gain, { currency, signDisplay: "always" })]];
        shown.forEach((b, k) => {
          const v = p.benchmarks[k]?.[growth ? 1 : 0];
          rows.push([benchmarkLabel(b.symbol), v == null ? "—" : growth ? growthText(v) : money(v)]);
        });
        return (
          <table className="w-full text-xs tabular-nums" aria-label={formatDate(p.date)}>
            <caption className="mb-1 text-left font-semibold">{formatDate(p.date)}</caption>
            <tbody>
              {rows.map(([name, value]) => (
                <tr key={name}>
                  <td className="pr-3 text-muted-foreground">{name}</td>
                  <td className="text-right">{value}</td>
                </tr>
              ))}
            </tbody>
          </table>
        );
      }}
    />
  );
}
