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

type RangeAccount = { type: string; closed_at?: string | null; default_forecast_days?: number };
const cashFlow = (type: string) => FLOOR_TYPES.has(type) || type === "credit_card";

/** The server gives the account's forecast default. */
export function chartDefaults(account: RangeAccount): ChartRanges {
  const forecast = FORECAST_RANGES.find((range) => Number(range) === account.default_forecast_days);
  return {
    history: cashFlow(account.type) ? "3m" : "1y",
    forecast: account.closed_at ? "off" : (forecast ?? "off"),
  };
}

export const forecastDays = (range: ForecastRange) => range === "off" ? 0 : Number(range);

export const isHistory = (v: string | null | undefined): v is HistoryRange => HISTORY_RANGES.includes(v as HistoryRange);
const isForecast = (v: string | null): v is ForecastRange => FORECAST_RANGES.includes(v as ForecastRange);

/** Keep the two existing preferences so Off on a loan leaves checking's choice alone. */
const forecastKey = (account: { type: string }) =>
  `purser-account-forecast.${cashFlow(account.type) ? "cash" : "other"}`;

function rememberedForecast(account: { type: string }): ForecastRange | null {
  try {
    const stored = window.localStorage.getItem(forecastKey(account));
    return isForecast(stored) ? stored : null;
  } catch {
    return null;
  }
}

export function rememberForecast(account: { type: string }, range: ForecastRange): void {
  try {
    window.localStorage.setItem(forecastKey(account), range);
  } catch {
    // No storage: the choice still lives in the address.
  }
}

/** The ranges the page's query string asks for (`history`, `forecast`), else
 * the forecast last chosen, else the type's default. A closed account's
 * forecast is off whatever the address says. */
export function readRanges(
  params: URLSearchParams,
  account: RangeAccount,
): ChartRanges {
  const defaults = chartDefaults(account);
  const history = params.get("history");
  const forecast = params.get("forecast");
  return {
    history: isHistory(history) ? history : defaults.history,
    forecast: account.closed_at ? "off" : isForecast(forecast) ? forecast : (rememberedForecast(account) ?? defaults.forecast),
  };
}

/** `params` with the ranges written in, the register's own parameters kept.
 * A range is absent only when it is both the type's default and what the page
 * opens at here, so a copied link opens the same on another device. */
export function writeRanges(
  params: URLSearchParams,
  ranges: ChartRanges,
  account: RangeAccount,
): URLSearchParams {
  const next = new URLSearchParams(params);
  const defaults = chartDefaults(account);
  const opens = readRanges(new URLSearchParams(), account);
  for (const key of ["history", "forecast"] as const) {
    if (ranges[key] === defaults[key] && ranges[key] === opens[key]) next.delete(key);
    else next.set(key, ranges[key]);
  }
  return next;
}

/** One point of the balance chart read (#1333): a day of history, Today, or
 * a forecast day with its scheduled count and events, every
 * value already as the chart plots it (what is owed on a card or loan). */
export type BalancePoint = ChartPoint & {
  ahead: boolean;
  scheduled: number;
  events: BalanceChartPointOut["events"];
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
