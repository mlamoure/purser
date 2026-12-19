import { keepPreviousData } from "@tanstack/react-query";
import type { components } from "../api/schema";
import { api, errorDetail } from "./api";
import { formatDate } from "./dates";
import type { InvestmentGroup } from "./labels";
import { absMoney, formatMoney, moneySign } from "./money";

export type Performance = components["schemas"]["InvestmentPerformanceOut"];
export type PerfRate = components["schemas"]["PerfRateOut"];
export type PerfRow = components["schemas"]["PerfRowOut"];
export type PerfBenchmark = components["schemas"]["PerfBenchmarkOut"];

export type Period = "1m" | "3m" | "6m" | "ytd" | "1y" | "3y" | "5y" | "all";
export type Breakdown = "account" | "holding" | "tax_treatment" | "asset_class";

/** The period chips (#1344), shared by the Holdings hero, the Performance
 * tab and the Holdings tab's Performance columns. */
export const PERIOD_OPTIONS: { value: Period; label: string }[] = [
  { value: "1m", label: "1M" },
  { value: "3m", label: "3M" },
  { value: "6m", label: "6M" },
  { value: "ytd", label: "YTD" },
  { value: "1y", label: "1Y" },
  { value: "3y", label: "3Y" },
  { value: "5y", label: "5Y" },
  { value: "all", label: "All" },
];

export const isPeriod = (value: unknown): value is Period =>
  PERIOD_OPTIONS.some((o) => o.value === value);

/** The benchmark presets of the design (S4), by their usual fund: a name
 * for a chip and the Settings list. Any other symbol shows as itself. */
export const BENCHMARK_PRESETS: { symbol: string; name: string }[] = [
  { symbol: "SPY", name: "S&P 500" },
  { symbol: "VTI", name: "Total US market" },
  { symbol: "VT", name: "Total world" },
  { symbol: "BND", name: "US bonds" },
  { symbol: "QQQ", name: "Nasdaq-100" },
];

/** The benchmark value naming "Your target mix" (#1347, decision 374): one
 * ETF per class the scope's target weights. It compares a whole scope, so
 * only the Performance tabs offer it. */
export const TARGET_MIX = "mix:target";
export const TARGET_MIX_NAME = "Your target mix";

export const benchmarkName = (symbol: string): string =>
  symbol === TARGET_MIX ? TARGET_MIX_NAME : BENCHMARK_PRESETS.find((p) => p.symbol === symbol)?.name ?? symbol;

/** "S&P 500 (SPY)", the symbol alone when it has no preset name, or "Your
 * target mix". */
export const benchmarkLabel = (symbol: string): string => {
  const name = benchmarkName(symbol);
  return name === symbol || symbol === TARGET_MIX ? name : `${name} (${symbol})`;
};

/** "60% VTI, 40% BND; today's target applied to the whole period": the
 * target mix's legs and its note, as the server names them. */
export const targetMixText = (bench: { legs?: { weight: string; symbol?: string | null }[] | null; note?: string | null }): string =>
  [(bench.legs ?? []).map((leg) => `${trimDecimal(leg.weight)}% ${leg.symbol ?? "?"}`).join(", "), bench.note]
    .filter(Boolean)
    .join("; ");

/** The two benchmark colours, as CSS variables (index.css). */
export const BENCHMARK_COLORS = ["var(--chart-benchmark-1)", "var(--chart-benchmark-2)"];

/** A scope: all accounts, a group or one account; with `symbol`, a holding
 * in it (the holding page). */
export type PerformanceScope = { group?: InvestmentGroup; account?: string; symbol?: string };

export type PerformanceParams = PerformanceScope & {
  period: Period;
  start?: string;
  end?: string;
  /** Undefined: the server's default (the first configured). */
  benchmark?: string[];
  breakdown?: Breakdown;
  chart?: boolean;
};

/** GET /investments/performance (#1344, decision 346): every figure of a
 * scope over a period, computed on the server. The Holdings hero and the
 * Performance tab ask with the same parameters and share one read. */
export const performanceQuery = (params: PerformanceParams) => {
  const query = queryOf(params);
  return {
    queryKey: ["investment-performance", query],
    placeholderData: keepPreviousData,
    // The hero and the Performance tab mount their own observers: a fresh
    // answer is shown again, not read again, when the tab changes. A change
    // in the ledger, prices or settings invalidates it through /live.
    staleTime: 60_000,
    queryFn: async (): Promise<Performance> => {
      const { data, error } = await api.GET("/investments/performance", { params: { query } });
      if (error || !data) throw new Error(errorDetail(error));
      // The client types a point's (value, growth) pairs as plain arrays.
      return data as Performance;
    },
  };
};

/** The read's query parameters. */
const queryOf = (params: PerformanceParams) => {
  return {
    ...(params.group ? { group: params.group } : {}),
    ...(params.account ? { account: params.account } : {}),
    ...(params.symbol ? { symbol: params.symbol } : {}),
    ...(params.start ? { start: params.start } : { period: params.period }),
    ...(params.end ? { end: params.end } : {}),
    ...(params.benchmark ? { benchmark: params.benchmark } : {}),
    ...(params.breakdown ? { breakdown: params.breakdown } : {}),
    ...(params.chart ? { chart: true } : {}),
  };
};

/** A holding's performance (the holding page, #1344 D2): the same read,
 * except that a holding the account did not hold in the period (the
 * server's refusal with the code `not_held`) answers null, an empty state
 * rather than an error; any other refusal is an error with its message. */
export const holdingPerformanceQuery = (params: PerformanceParams & { account: string; symbol: string }) => {
  const query = queryOf(params);
  return {
    ...performanceQuery(params),
    queryKey: ["investment-performance", query, "holding"],
    queryFn: async (): Promise<Performance | null> => {
      const { data, error } = await api.GET("/investments/performance", { params: { query } });
      const detail = (error as { detail?: unknown } | undefined)?.detail;
      if (detail && typeof detail === "object" && (detail as { code?: unknown }).code === "not_held") return null;
      if (error || !data) throw new Error(errorDetail(error));
      return data as Performance;
    },
  };
};

/** Why a figure is unknown, in a few words (the reason codes of decision
 * 344). */
const REASONS: Record<string, string> = {
  nothing_invested: "nothing was invested",
  no_rate: "no rate fits these amounts",
  value_wiped_out: "the value fell to zero",
  no_value: "no value in this period",
  no_provider: "no market-data provider",
  pending: "still fetching its prices",
  no_closes: "no prices that early",
  no_total_return: "no dividend data for a day",
  no_basis: "no cost basis",
  no_target: "no target mix for this scope",
  no_class_benchmark: "a class in the target has no ETF",
  scope_only: "the target mix compares the whole scope",
};

export const reasonText = (reason: string | null | undefined): string =>
  (reason && REASONS[reason]) || "not known";

/** "8.10" -> "8.1", "10.00" -> "10": a decimal the server sent, without
 * trailing zeros. */
export const trimDecimal = (value: string): string =>
  value.includes(".") ? value.replace(/0+$/, "").replace(/\.$/, "") : value;

/** "8.12%", "8.12% a year" (or "/yr" in a table): a rate the server sent
 * as a percentage. */
export function rateText(rate: PerfRate | null | undefined, yearly: "long" | "short" = "long"): string {
  if (rate?.value == null) return "—";
  const trimmed = trimDecimal(rate.value);
  const suffix = rate.basis === "yearly" ? (yearly === "long" ? " a year" : "/yr") : "";
  return `${trimmed}%${suffix}`;
}

/** "+1.3 pts": points the server sent. */
export function pointsText(points: string | null | undefined): string {
  if (points == null) return "—";
  const trimmed = trimDecimal(points);
  return `${moneySign(points) > 0 ? "+" : ""}${trimmed} pts`;
}

/** "you did 1.28 points better": the server's difference in words. */
export function differenceText(points: string): string {
  const sign = moneySign(points);
  if (sign === 0) return "you did the same";
  return `you did ${trimDecimal(points.replace(/^-/, ""))} points ${sign > 0 ? "better" : "worse"}`;
}

/** A tone for a signed figure. */
export const toneOf = (value: string | null | undefined): "default" | "positive" | "negative" => {
  const sign = value == null ? 0 : moneySign(value);
  return sign > 0 ? "positive" : sign < 0 ? "negative" : "default";
};

export const toneClass = (value: string | null | undefined) =>
  ({ default: "", positive: "text-success", negative: "text-destructive" })[toneOf(value)];

/** "in the past year", "since Mar 3, 2025": the period in words. A period
 * the history clamped and All say their first day. With an "as of" day
 * (`asOf`) the window ends there, not today: "in the year to Jun 30, 2026",
 * "from Mar 3, 2025 to Jun 30, 2026". */
export function periodPhrase(data: Performance, period: Period, asOf = false): string {
  const end = formatDate(data.period.end);
  if (period === "all" || data.period.clamped_from) {
    const since = formatDate(data.period.start);
    return asOf ? `from ${since} to ${end}` : `since ${since}`;
  }
  if (asOf) {
    return {
      "1m": `in the month to ${end}`,
      "3m": `in the 3 months to ${end}`,
      "6m": `in the 6 months to ${end}`,
      ytd: `in ${data.period.end.slice(0, 4)} to ${end}`,
      "1y": `in the year to ${end}`,
      "3y": `in the 3 years to ${end}`,
      "5y": `in the 5 years to ${end}`,
      all: "",
    }[period];
  }
  return {
    "1m": "in the past month",
    "3m": "in the past 3 months",
    "6m": "in the past 6 months",
    ytd: "this year",
    "1y": "in the past year",
    "3y": "in the past 3 years",
    "5y": "in the past 5 years",
    all: "",
  }[period];
}

/** The period as a tile's label names it: "past year", "this year",
 * "since Mar 3, 2025" (All, or a period the history clamped). */
export function periodLabel(data: Performance, period: Period): string {
  if (period === "all" || data.period.clamped_from) return `since ${formatDate(data.period.start)}`;
  return {
    "1m": "past month",
    "3m": "past 3 months",
    "6m": "past 6 months",
    ytd: "this year",
    "1y": "past year",
    "3y": "past 3 years",
    "5y": "past 5 years",
    all: "",
  }[period];
}

/** A percentage the server sent ("21.78", "-3.10") with its sign: "+21.78%",
 * "−3.1%", the same minus as growthText. */
export function percentText(value: string): string {
  const sign = moneySign(value);
  return `${sign > 0 ? "+" : sign < 0 ? "\u2212" : ""}${trimDecimal(value.replace(/^-/, ""))}%`;
}

/** A series growth (a fraction, "0.081234") as a percent: "+8.1%". */
export function growthText(fraction: string): string {
  const pct = new Intl.NumberFormat("en-US", {
    style: "percent",
    maximumFractionDigits: 1,
    signDisplay: "exceptZero",
  }).format(Number(fraction));
  return pct.replace("-", "−");
}

/** The Investments page's period and comparison (#1344), shared by the
 * Holdings hero and the Performance tab so both read the same answer.
 * `start` set: a custom period from it; `end` set: the period as of that
 * day. `benchmarks` null: the server's default (the first configured); an
 * empty list: none (`benchmark=none`). */
export type PerformanceView = {
  period: Period;
  start: string;
  end: string;
  custom: boolean;
  benchmarks: string[] | null;
};

/** The benchmark parameter of a view: the chosen symbols, "none" for none,
 * or nothing for the server's default. */
export const benchmarkParam = (chosen: string[] | null, most = 2) =>
  chosen == null ? {} : { benchmark: chosen.length ? chosen.slice(0, most) : ["none"] };

/** The read the hero and the tab share: the same parameters, one cache
 * entry (decision 332). */
export const viewQuery = (scope: PerformanceScope, view: PerformanceView) =>
  performanceQuery({
    ...scope,
    period: view.period,
    ...(view.start ? { start: view.start } : {}),
    ...(view.end ? { end: view.end } : {}),
    ...benchmarkParam(view.benchmarks),
    chart: true,
  });

/** "after $6,000.00 you added", "after $500.00 you took out", "with no money
 * added": what the gain is net of, from the server's figure. */
export function addedText(added: string, currency: string): string {
  const sign = moneySign(added);
  if (sign === 0) return "with no money added";
  const amount = formatMoney(absMoney(added), { currency });
  return sign > 0 ? `after ${amount} you added` : `after ${amount} you took out`;
}
