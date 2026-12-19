import type { PerformanceScope, PerformanceView, Period } from "../lib/performance";
import type { Anchor } from "./types";

/** The investment performance kinds (#1344 E, decision 331). Each anchor
 * names what the read was asked for, never a figure: Purser figures it
 * again when the request is sent. */
export type FigureAnchor = Extract<Anchor, { kind: "figure" }>;
export type BreakdownAnchor = Extract<Anchor, { kind: "performance_breakdown" }>;
export type FigureKind = FigureAnchor["figure"];
export type ChartAnchor = Extract<Anchor, { kind: "chart" }>;

/** What a performance read was asked for: its scope, period (custom dates
 * or an "as of" end) and benchmarks (null: the server's default; empty:
 * none). */
export type AskedView = Pick<PerformanceView, "period" | "benchmarks"> & Partial<Pick<PerformanceView, "start" | "end">>;

export function askedFor(scope: PerformanceScope, view: AskedView, benchmarks = 2) {
  return {
    ...(scope.account ? { account_id: scope.account } : {}),
    ...(scope.group ? { group: scope.group } : {}),
    ...(scope.symbol ? { symbol: scope.symbol } : {}),
    period: view.period,
    ...(view.start ? { start: view.start } : {}),
    ...(view.end ? { end: view.end } : {}),
    ...(view.benchmarks != null ? { benchmark: view.benchmarks.slice(0, benchmarks) } : {}),
  };
}

export const figureAnchor = (figure: FigureKind, scope: PerformanceScope, view: AskedView): FigureAnchor =>
  ({ kind: "figure", figure, ...askedFor(scope, view) });

/** A lot's figure, over its own days (since it was acquired). The account
 * and symbol say where it is shown. `benchmark` as the lots read takes it:
 * undefined for the default, "none" for none. */
export const lotFigureAnchor = (
  figure: "lot_return" | "benchmark_return",
  lot: { id: string; account: string; symbol: string },
  benchmark?: string,
): FigureAnchor =>
  ({
    kind: "figure",
    figure,
    lot_id: lot.id,
    account_id: lot.account,
    symbol: lot.symbol,
    period: "all",
    ...(benchmark == null ? {} : { benchmark: benchmark === "none" ? [] : [benchmark] }),
  });

/** The breakdown (by steps, account, holding or tax type) or one row of it.
 * The breakdown table compares with the first benchmark only. */
export const breakdownAnchor = (
  by: BreakdownAnchor["by"],
  scope: PerformanceScope,
  view: AskedView,
  row?: string,
): BreakdownAnchor => ({
  kind: "performance_breakdown",
  by,
  ...askedFor(scope, view, by === "steps" ? 2 : 1),
  ...(row ? { row } : {}),
});

/** The performance chart as drawn: the dates the answer covers, the lines
 * and the mode. */
export function performanceChartAnchor(
  scope: PerformanceScope,
  dates: { start: string; end: string },
  benchmarks: string[] | null,
  mode: NonNullable<ChartAnchor["mode"]>,
  series: string[],
): ChartAnchor {
  return {
    kind: "chart",
    chart: "investment_performance",
    ...(scope.account ? { account_id: scope.account } : {}),
    ...(scope.group ? { group: scope.group } : {}),
    ...(scope.symbol ? { symbol: scope.symbol } : {}),
    range: { start: dates.start, end: dates.end },
    ...(benchmarks != null ? { benchmark: benchmarks.slice(0, 2) } : {}),
    mode,
    series,
  };
}

/** The view state a performance page sends with every pick (decision 331):
 * scope, period, benchmarks, column set and "as of". */
export function performanceFilters({ scope, view, columns, extra }: {
  scope?: PerformanceScope;
  view: AskedView;
  columns?: string;
  extra?: Record<string, string>;
}): Record<string, string | string[]> {
  return {
    ...extra,
    ...(scope?.group ? { group: scope.group } : {}),
    period: view.period satisfies Period,
    ...(view.start ? { start: view.start } : {}),
    ...(view.end ? { as_of: view.end } : {}),
    ...(view.benchmarks != null ? { benchmark: view.benchmarks.length ? view.benchmarks : ["none"] } : {}),
    ...(columns ? { columns } : {}),
  };
}
