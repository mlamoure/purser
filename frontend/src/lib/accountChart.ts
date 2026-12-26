/* The account page's Balance card (#1144): the two ranges and their per-type
 * defaults, the wording of the summary tiles, and the chart read (#1333)
 * that sends every figure the card shows, already computed. */

import { queryOptions } from "@tanstack/react-query";
import type { components } from "../api/schema";
import { api, errorDetail } from "./api";
import type { ChartPoint } from "./balanceChart";

export type BalanceChartOut = components["schemas"]["BalanceChartOut"];
type BalanceChartPointOut = components["schemas"]["BalanceChartPointOut"];
type BalanceChartMarkerOut = components["schemas"]["BalanceChartMarkerOut"];

/** The account types a floor applies to (mirrors the server's FLOOR_TYPES,
 * #466, #1260). */
export const FLOOR_TYPES: ReadonlySet<string> = new Set(["checking", "savings", "cash"]);

/** The history windows a chart offers (#1208), shortest first: the server
 * lists which of them a history covers (`ranges`), and only those show. */
export const HISTORY_RANGES = ["1m", "3m", "6m", "ytd", "1y", "5y", "10y", "all"] as const;
export type HistoryRange = (typeof HISTORY_RANGES)[number];

const HISTORY_LABELS: Record<HistoryRange, string> = {
  "1m": "1M",
  "3m": "3M",
  "6m": "6M",
  ytd: "YTD",
  "1y": "1Y",
  "5y": "5Y",
  "10y": "10Y",
  all: "All",
};
export const HISTORY_OPTIONS = HISTORY_RANGES.map((value) => ({ value, label: HISTORY_LABELS[value] }));

/** The switch's buttons for the windows a history covers (the server's
 * `ranges`), in ladder order; none when that is one window or less, where a
 * switch would have nothing to switch. */
export function offeredOptions(ranges: readonly string[] | undefined) {
  const options = HISTORY_OPTIONS.filter((o) => ranges?.includes(o.value));
  return options.length > 1 ? options : [];
}

/** The history window in words: the lead of the summary row's first half,
 * before the change chip (#1153). */
export const HISTORY_PHRASES: Record<HistoryRange, string> = {
  "1m": "Past month",
  "3m": "Past 3 months",
  "6m": "Past 6 months",
  ytd: "This year",
  "1y": "Past year",
  "5y": "Past 5 years",
  "10y": "Past 10 years",
  all: "All time",
};

/** Days ahead, or off: the values `?forecast=` takes. */
export const FORECAST_RANGES = ["off", "30", "90", "365"] as const;
export type ForecastRange = (typeof FORECAST_RANGES)[number];
export const FORECAST_OPTIONS: { value: ForecastRange; label: string }[] = [
  { value: "off", label: "Off" },
  { value: "30", label: "30d" },
  { value: "90", label: "90d" },
  { value: "365", label: "1Y" },
];

export type ChartRanges = { history: HistoryRange; forecast: ForecastRange };

/** Where an account type's card opens: cash-flow accounts and credit cards
 * at 3 months back and 30 days ahead, any other at a year with the forecast
 * off; a closed account never forecasts. */
export function chartDefaults(account: { type: string; closed_at?: string | null }): ChartRanges {
  const cashFlow = FLOOR_TYPES.has(account.type) || account.type === "credit_card";
  return {
    history: cashFlow ? "3m" : "1y",
    forecast: cashFlow && !account.closed_at ? "30" : "off",
  };
}

export const isHistory = (v: string | null | undefined): v is HistoryRange => HISTORY_RANGES.includes(v as HistoryRange);
const isForecast = (v: string | null): v is ForecastRange => FORECAST_RANGES.includes(v as ForecastRange);

const FORECAST_STORAGE_KEY = "purser-account-forecast";

function rememberedForecast(): ForecastRange | null {
  try {
    const stored = window.localStorage.getItem(FORECAST_STORAGE_KEY);
    return isForecast(stored) ? stored : null;
  } catch {
    return null;
  }
}

export function rememberForecast(range: ForecastRange): void {
  try {
    window.localStorage.setItem(FORECAST_STORAGE_KEY, range);
  } catch {
    // Storage unavailable: the range still lives in the address.
  }
}

/** A link overrides the last choice in this browser. Closed accounts never forecast. */
export function readRanges(
  params: URLSearchParams,
  account: { type: string; closed_at?: string | null },
): ChartRanges {
  const defaults = chartDefaults(account);
  const history = params.get("history");
  const forecast = params.get("forecast");
  return {
    history: isHistory(history) ? history : defaults.history,
    forecast: account.closed_at ? "off" : isForecast(forecast) ? forecast : rememberedForecast() ?? defaults.forecast,
  };
}

/** `params` with the ranges written in, each absent when at its default, the
 * register's own parameters kept. */
export function writeRanges(
  params: URLSearchParams,
  ranges: ChartRanges,
  account: { type: string; closed_at?: string | null },
): URLSearchParams {
  const next = new URLSearchParams(params);
  const defaults = chartDefaults(account);
  // Keep a link's explicit default when dropping it would change the forecast.
  const stored = rememberedForecast();
  for (const key of ["history", "forecast"] as const) {
    if (key === "forecast" && stored && stored !== ranges.forecast && !account.closed_at) {
      next.set(key, ranges.forecast);
      continue;
    }
    if (ranges[key] === defaults[key]) next.delete(key);
    else next.set(key, ranges[key]);
  }
  return next;
}

/** One point of the balance chart read (#1333): a day of history, Today, or
 * a forecast day with its estimate band, scheduled count and events, every
 * value already as the chart plots it (what is owed on a card or loan). */
export type BalancePoint = ChartPoint & {
  ahead: boolean;
  scheduled: number;
  events: BalanceChartPointOut["events"];
  band?: { low: string; high: string };
};

/** The read's points in the shape the drawing takes. No figure is worked
 * out here: the server sends every value, extreme and marker. */
export function chartPoints(chart: BalanceChartOut): BalancePoint[] {
  return chart.points.map((p) => ({
    date: p.date,
    balance: p.value,
    ahead: p.forecast,
    scheduled: p.scheduled ?? 0,
    events: p.events,
    band: p.low != null && p.high != null ? { low: p.low, high: p.high } : undefined,
  }));
}

/** A marker of the read by kind (the first one; `scheduled` has many). */
export function marker(chart: BalanceChartOut | null | undefined, kind: BalanceChartMarkerOut["kind"]) {
  return chart?.markers.find((m) => m.kind === kind);
}

/** The Balance card's queries: what changes a register's rows (add, edit,
 * mark paid, skip, void, merge) or an account's floor invalidates them too,
 * so the chart never shows yesterday's line beside a changed register. */
export function invalidateBalanceChart(qc: { invalidateQueries: (filters: { queryKey: string[] }) => unknown }) {
  // "forecast" also keys the loan payoff read (lib/loanQueries.ts).
  for (const key of ["balance-chart", "forecast"]) void qc.invalidateQueries({ queryKey: [key] });
}


class ForecastUpdating extends Error {}

/** The account's balance chart read (#1333): `history` a window or "off"
 * (the forecast alone, as Coming up reads it), `days` ahead or null. Retry
 * only while the server is settling bank activity; React Query keeps the
 * last successful answer visible while the background read retries. */
export function balanceChartQuery(account: string, history: HistoryRange | "off", days: number | null) {
  return queryOptions({
    queryKey: ["balance-chart", account, history, days],
    queryFn: async () => {
      const { data, error, response } = await api.GET("/accounts/{account_id}/charts/balance", {
        params: { path: { account_id: account }, query: { history, ...(days != null ? { forecast: days } : {}) } },
      });
      if (
        response.status === 503 &&
        (error as { detail?: { code?: string } })?.detail?.code === "forecast_updating"
      ) {
        throw new ForecastUpdating(errorDetail(error));
      }
      if (error) throw new Error(errorDetail(error));
      return data as BalanceChartOut;
    },
    retry: (_failures, error) => error instanceof ForecastUpdating,
    retryDelay: 2_000,
  });
}
