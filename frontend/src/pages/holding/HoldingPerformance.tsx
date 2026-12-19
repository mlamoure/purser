import { useState, type ReactNode } from "react";
import { useQuery, type UseQueryResult } from "@tanstack/react-query";
import { QueryState } from "../../components/QueryState";
import { Segmented } from "../../components/Segmented";
import { StatTile } from "../../components/StatTile";
import { DetailCard } from "../../components/Tooltip";
import { TrendChart, type TrendLine, type TrendMark } from "../../components/TrendChart";
import { Rate, Unknown } from "../../components/PerformanceFigures";
import { Card, CardTitle } from "../../components/ui";
import { useHoldingsView } from "../../components/HoldingsTable";
import type { ChartPoint } from "../../lib/balanceChart";
import { formatDate } from "../../lib/dates";
import { absMoney, formatMoney, moneySign } from "../../lib/money";
import {
  BENCHMARK_COLORS,
  PERIOD_OPTIONS,
  benchmarkLabel,
  benchmarkParam,
  growthText,
  holdingPerformanceQuery,
  periodLabel,
  rateText,
  toneClass,
  toneOf,
  trimDecimal,
  type Performance,
} from "../../lib/performance";
import { cn } from "../../lib/utils";
import { BenchmarkChips } from "../investments/Performance";
import { LegendItem } from "../../components/ChartLegend";
import { useAgentPageFilters } from "../../agent-ui/AgentProvider";
import { Pickable } from "../../agent-ui/Pickable";
import { figureAnchor, performanceChartAnchor, performanceFilters, type AskedView } from "../../agent-ui/performanceAnchors";
import type { PerformanceScope } from "../../lib/performance";

export type HoldingMode = "price" | "growth" | "value";

const MODES: { value: HoldingMode; label: string }[] = [
  { value: "price", label: "Price" },
  { value: "growth", label: "Growth %" },
  { value: "value", label: "My value" },
];

/** "after $3,000.00 you put in", "after $500.00 you took out": what the
 * holding's gain is net of, from the server's figure. */
function putInText(added: string, currency: string): string {
  const sign = moneySign(added);
  if (sign === 0) return "no shares bought or sold";
  const amount = formatMoney(absMoney(added), { currency });
  return sign > 0 ? `after ${amount} you put in` : `after ${amount} you took out`;
}

/** "2.4 points ahead", "1.1 points behind": the security against the
 * benchmark, the server's points. */
function aheadText(points: string): string {
  const sign = moneySign(points);
  if (sign === 0) return "level with it";
  return `${trimDecimal(points.replace(/^-/, ""))} points ${sign > 0 ? "ahead" : "behind"}`;
}

/** Figures from the previous answer while the next one loads: dimmed. */
const staleClass = (stale: boolean) => cn("transition-opacity", stale && "opacity-50");

/** A holding's Performance card (#1344 D2, decision 346): Price, Growth %
 * (the security's own total return beside the benchmarks') and My value,
 * with marks on the days its share count changed; the security's return,
 * the benchmark, your gain on it and since you first held it. One read for
 * the chart and its tiles (`symbol`, `chart=true`), one for "since you first
 * held it" (`period=all`); every figure is the server's. */
export function HoldingPerformance({ accountId, symbol, currency, feed, benchmarks, onBenchmarks }: {
  accountId: string;
  symbol: string;
  currency: string;
  /** The holding comes from a bank feed: its paid-out figure carries the
   * bank's prices against market closes. */
  feed: boolean;
  benchmarks: string[] | null;
  onBenchmarks: (benchmarks: string[]) => void;
}) {
  const [view, setView] = useHoldingsView();
  const [mode, setMode] = useState<HoldingMode>("growth");
  const scope = { account: accountId, symbol, ...benchmarkParam(benchmarks) };
  const main = useQuery(holdingPerformanceQuery({ ...scope, period: view.period, chart: true }));
  const since = useQuery(holdingPerformanceQuery({ ...scope, period: "all" }));
  const chosen = benchmarks ?? main.data?.benchmarks.map((b) => b.symbol) ?? [];
  const holding: PerformanceScope = { account: accountId, symbol };
  const asked: AskedView = { period: view.period, benchmarks };
  useAgentPageFilters(performanceFilters({ view: asked }));
  return (
    <Card role="region" aria-label="Performance" className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <CardTitle className="mb-0">Performance</CardTitle>
        <div className="flex flex-wrap items-center gap-2">
          <Segmented label="Chart" options={MODES} value={mode} onChange={setMode} />
          <Segmented label="Period" options={PERIOD_OPTIONS} value={view.period} onChange={(period) => setView({ period })} />
        </div>
      </div>
      <BenchmarkChips shown={chosen} onChange={onBenchmarks} />
      <QueryState query={main} what="the holding's performance" isEmpty={(data) => data == null}
        empty="Not held in this period.">
        {(data) => data && (
          <>
            <Tiles data={data} since={since} symbol={symbol} currency={currency} feed={feed}
              phrase={periodLabel(data, view.period)} stale={main.isPlaceholderData} scope={holding} view={asked} />
            <Pickable
              anchor={performanceChartAnchor(holding, data.period, benchmarks, mode,
                [mode === "price" ? `${symbol} price` : mode === "value" ? `value of your ${symbol}` : symbol,
                  ...(mode === "growth" ? data.benchmarks.map((b) => b.symbol) : [])])}
              label={`Chart · ${symbol} · ${MODES.find((m) => m.value === mode)?.label}`}
            >
              <div>
                <HoldingChart data={data} mode={mode} symbol={symbol} currency={currency} stale={main.isPlaceholderData} />
              </div>
            </Pickable>
          </>
        )}
      </QueryState>
    </Card>
  );
}

/** The holding's tiles, each a figure to ask about (decision 331): the
 * security's own return is the holding's investment return. */
function Tiles({ data, since, symbol, currency, feed, phrase, stale, scope, view }: {
  data: Performance;
  since: UseQueryResult<Performance | null>;
  symbol: string;
  currency: string;
  feed: boolean;
  phrase: string;
  stale: boolean;
  scope: PerformanceScope;
  view: AskedView;
}) {
  const h = data.holding;
  if (!h) return null;
  const big = (node: ReactNode) => <span className="text-xl font-semibold">{node}</span>;
  const bench = data.benchmarks[0];
  const paidCard = (
    <div className="flex flex-col gap-1 text-sm">
      <div className="flex justify-between gap-3">
        <span className="text-muted-foreground">Paid out to cash</span>
        <span className="font-medium tabular-nums">
          {h.paid_out == null ? "not known" : formatMoney(h.paid_out, { currency })}
        </span>
      </div>
      {feed && h.paid_out != null && (
        <span className="text-xs text-muted-foreground">Includes differences between your bank&apos;s prices and market closes.</span>
      )}
    </div>
  );
  return (
    <section aria-label="Summary" className={cn("grid grid-cols-2 gap-3 lg:grid-cols-4", staleClass(stale))}
      aria-busy={stale || undefined}>
      <Pickable anchor={figureAnchor("investment_return", scope, view)} label={`${symbol}, ${phrase} · ${rateText(h.security_return)}`}>
        <StatTile label={`${symbol}, ${phrase}`} tone={toneOf(h.security_return.value)}
          value={big(<Rate rate={h.security_return} />)} hint="price and dividends together" />
      </Pickable>
      {bench ? (
        <Pickable anchor={figureAnchor("benchmark_return", scope, view)} label={`${benchmarkLabel(bench.symbol)} · ${rateText(h.benchmark_return)}`}>
        <StatTile label={benchmarkLabel(bench.symbol)}
          value={big(h.benchmark_return?.value == null
            ? <Unknown reason={h.benchmark_return?.reason ?? bench.reason} />
            : rateText(h.benchmark_return))}
          hint={h.security_vs_benchmark_points == null
            ? (bench.price_only ? "price only" : undefined)
            : <span className={toneClass(h.security_vs_benchmark_points)}>{aheadText(h.security_vs_benchmark_points)}</span>} />
        </Pickable>
      ) : (
        <StatTile label="Against the market" value={big(<span className="text-muted-foreground">—</span>)}
          hint="add something to compare with" />
      )}
      <Pickable anchor={figureAnchor("gain_on_holding", scope, view)}
        label={`Your gain on ${symbol} · ${formatMoney(h.gain_on_it, { currency, signDisplay: "always" })}`}>
      <StatTile label="Your gain on it" tone={toneOf(h.gain_on_it)}
        value={big(
          <DetailCard focusable card={paidCard}>
            <span>{formatMoney(h.gain_on_it, { currency, signDisplay: "always" })}</span>
          </DetailCard>,
        )}
        hint={putInText(h.money_added, currency)} />
      </Pickable>
      <Pickable anchor={figureAnchor("your_return", scope, { ...view, period: "all" })} label={`${symbol} since you first held it`}>
      <StatTile label="Since you first held it" tone={toneOf(since.data?.holding?.return.value)}
        value={(
          <QueryState query={since} what="since you first held it">
            {(all) => (
              <span className={cn(staleClass(since.isPlaceholderData), "text-xl font-semibold")}
                aria-busy={since.isPlaceholderData || undefined}>
                {all?.holding ? <Rate rate={all.holding.return} /> : <span className="text-muted-foreground">—</span>}
              </span>
            )}
          </QueryState>
        )}
        hint={since.data?.holding && formatDate(since.data.period.opening_date)} />
      </Pickable>
    </section>
  );
}

/** The chart in one of its three modes, every point the server's. */
function HoldingChart({ data, mode, symbol, currency, stale }: {
  data: Performance;
  mode: HoldingMode;
  symbol: string;
  currency: string;
  stale: boolean;
}) {
  const money = (v: string | null | undefined) => formatMoney(v, { currency });
  const growth = mode === "growth";
  const pick = (p: Performance["series"][number]) =>
    mode === "price" ? p.price : mode === "growth" ? p.security_growth : p.value;
  const points: ChartPoint[] = data.series.flatMap((p) => {
    const v = pick(p);
    return v == null ? [] : [{ date: p.date, balance: v }];
  });
  const shown = growth ? data.benchmarks : [];
  const lines: TrendLine[] = [];
  shown.forEach((_b, k) => {
    const pts = data.series.flatMap((p) => {
      const v = p.benchmarks[k]?.[1];
      return v == null ? [] : [{ date: p.date, balance: v }];
    });
    if (pts.length > 1) lines.push({ id: `benchmark-${k}`, points: pts, color: BENCHMARK_COLORS[k] });
  });
  // The days its share count changed, each ringed on the first drawn day
  // from it; the day card says what was bought or sold.
  const changesAt = new Map<number, string[]>();
  for (const change of data.holding?.changes ?? []) {
    const index = points.findIndex((p) => p.date >= change.date);
    if (index < 0) continue;
    const verb = moneySign(change.amount) > 0 ? "Bought" : "Sold";
    changesAt.set(index, [...(changesAt.get(index) ?? []), `${verb} ${money(absMoney(change.amount))} on ${formatDate(change.date)}`]);
  }
  const marks: TrendMark[] = [...changesAt.keys()].map((index) => ({ index, label: "Bought or sold", quiet: true }));
  const byDate = new Map(data.series.map((p) => [p.date, p]));
  const format = growth ? growthText : undefined;
  const lineName = mode === "price" ? `${symbol} price` : mode === "value" ? `Value of your ${symbol}` : symbol;
  const last = points.at(-1)?.balance;
  const label = mode === "price"
    ? `${symbol}'s price over the period`
    : mode === "value" ? `The value of your ${symbol} over the period` : `Growth of ${symbol} and the benchmarks`;
  return (
    <div className="space-y-1">
      <TrendChart
        points={points.length > 1 ? points : null}
        additionalLines={lines}
        currency={currency}
        label={label}
        drawKey={`${mode}:${data.period.start}:${data.period.end}:${shown.map((b) => b.symbol).join(",")}`}
        stale={stale}
        empty={mode === "price" ? "No prices for this period." : growth ? "No total-return data for this period." : "No value in this period."}
        formatValue={format}
        marks={marks}
        fill={!growth}
        height={220}
        valueSteps
        header={(hovered) => {
          if (!hovered) return null;
          return (
            <span className="text-sm">
              <span className="font-semibold">{growth ? growthText(hovered.balance) : money(hovered.balance)}</span>
              <span className="ml-2 text-xs text-muted-foreground">{formatDate(hovered.date)}</span>
            </span>
          );
        }}
        dayCard={(hovered, index) => {
          const p = byDate.get(hovered.date);
          if (!p) return null;
          const moves = changesAt.get(index) ?? [];
          const rows: [string, string][] = [[lineName, growth ? growthText(hovered.balance) : money(hovered.balance)]];
          shown.forEach((b, k) => {
            const v = p.benchmarks[k]?.[1];
            rows.push([benchmarkLabel(b.symbol), v == null ? "—" : growthText(v)]);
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
              {moves.length > 0 && (
                <tfoot>
                  {moves.map((words) => (
                    <tr key={words}><td colSpan={2} className="pt-1 font-medium">{words}</td></tr>
                  ))}
                </tfoot>
              )}
            </table>
          );
        }}
      />
      <div className="flex flex-wrap gap-x-4 gap-y-1 pt-1 text-xs text-muted-foreground">
        <LegendItem color="var(--color-primary)">
          {lineName}{growth && last != null ? ` ${growthText(last)}` : ""}
        </LegendItem>
        {shown.map((b, k) => {
          const end = data.series.at(-1)?.benchmarks[k]?.[1];
          return (
            <LegendItem key={b.symbol} color={BENCHMARK_COLORS[k]}>
              {benchmarkLabel(b.symbol)}{end != null ? ` ${growthText(end)}` : ""}
            </LegendItem>
          );
        })}
        {marks.length > 0 && <span className="inline-flex items-center gap-1.5"><span aria-hidden="true" className="inline-block size-2 rounded-full border-2 border-primary" />Bought or sold</span>}
      </div>
    </div>
  );
}
