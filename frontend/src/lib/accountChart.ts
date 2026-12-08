/* The account page's Balance card (#1144): the balance history and the
 * forecast in one series, the two ranges and their per-type defaults, and the
 * words of the summary row.
 *
 * Money stays decimal strings: the lowest day ahead is picked by exact string
 * comparison, a liability's values are negated as strings, and nothing is
 * summed here. */

import type { components } from "../api/schema";
import { compareMoney, negateMoney } from "./money";
import { shownValue, type ChartPoint } from "./balanceChart";

type BalanceHistoryOut = components["schemas"]["BalanceHistoryOut"];
type ForecastOut = components["schemas"]["ForecastOut"];
type ForecastDayOut = ForecastOut["days"][number];

/** The account types a floor applies to (mirrors the server's FLOOR_TYPES,
 * #466): cash-flow accounts whose forecast projects their postings. They also
 * open the Balance card at 3 months back and 30 days ahead (#1144). */
export const FLOOR_TYPES: ReadonlySet<string> = new Set(["checking", "savings", "cash", "credit_card"]);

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

/** The forecast window in words: the lead of the summary row's second half
 * (#1153). */
export const FORECAST_PHRASES: Record<Exclude<ForecastRange, "off">, string> = {
  "30": "Next 30 days",
  "90": "Next 90 days",
  "365": "Next year",
};

export type ChartRanges = { history: HistoryRange; forecast: ForecastRange };

/** Where an account type's card opens: a cash-flow account (the floor types)
 * at 3 months back and 30 days ahead, any other at a year with the forecast
 * off; a closed account never forecasts. */
export function chartDefaults(account: { type: string; closed_at?: string | null }): ChartRanges {
  const cash = FLOOR_TYPES.has(account.type);
  return {
    history: cash ? "3m" : "1y",
    forecast: cash && !account.closed_at ? "30" : "off",
  };
}

export const isHistory = (v: string | null | undefined): v is HistoryRange => HISTORY_RANGES.includes(v as HistoryRange);
const isForecast = (v: string | null): v is ForecastRange => FORECAST_RANGES.includes(v as ForecastRange);

/** The ranges the page's query string asks for (`history`, `forecast`), the
 * type's default where a value is absent or unknown. A closed account's
 * forecast is off whatever the address says. */
export function readRanges(
  params: URLSearchParams,
  account: { type: string; closed_at?: string | null },
): ChartRanges {
  const defaults = chartDefaults(account);
  const history = params.get("history");
  const forecast = params.get("forecast");
  return {
    history: isHistory(history) ? history : defaults.history,
    forecast: account.closed_at ? "off" : isForecast(forecast) ? forecast : defaults.forecast,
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
  for (const key of ["history", "forecast"] as const) {
    if (ranges[key] === defaults[key]) next.delete(key);
    else next.set(key, ranges[key]);
  }
  return next;
}

/** One point of the joined series: a day of history, or a day of the forecast
 * (with its events and its estimate range, already in the plotted sign). */
export type BalancePoint = ChartPoint & {
  ahead: boolean;
  day?: ForecastDayOut;
  band?: { low: string; high: string };
};

export type JoinedSeries = {
  points: BalancePoint[];
  /** The index of today's point the history ends on; the forecast, when
   * on, continues from it (-1 without a forecast). */
  joinIndex: number;
};

/** History up to today, then the forecast's days (#1144). x is by calendar
 * date, so sampled history and daily forecast mix on one axis.
 *
 * The forecast starts from `start_balance`, the live balance the account
 * header shows, so with the forecast on today's history point IS
 * `start_balance` (the history's own as-of-today figure differs only when a
 * future-dated pending row exists). The forecast's day 0 is today too: it
 * carries the events due today or overdue, so a step at Today shows them.
 * A liability (`owed`) charts what is owed: every balance negated and each
 * band's low and high swapped. */
export function joinSeries(
  history: BalanceHistoryOut | null | undefined,
  forecast: ForecastOut | null | undefined,
  owed: boolean,
): JoinedSeries {
  const past: BalancePoint[] = (history?.points ?? []).map((p) => ({
    date: p.date,
    balance: shownValue(p.balance, owed),
    ahead: false,
  }));
  if (!forecast || forecast.days.length === 0) return { points: past, joinIndex: -1 };
  const today = forecast.days[0].date;
  const points = past.filter((p) => p.date < today);
  points.push({ date: today, balance: shownValue(forecast.start_balance, owed), ahead: false });
  const joinIndex = points.length - 1;
  for (const day of forecast.days) {
    const band =
      day.low != null && day.high != null
        ? owed
          ? { low: negateMoney(day.high), high: negateMoney(day.low) }
          : { low: day.low, high: day.high }
        : undefined;
    points.push({ date: day.date, balance: shownValue(day.balance, owed), ahead: true, day, band });
  }
  return { points, joinIndex };
}

/** The lowest forecast day (the first of equals), by the ledger's sign: for a
 * liability that is the day the most is owed. */
export function lowestAhead(forecast: ForecastOut): ForecastDayOut | null {
  if (forecast.days.length === 0) return null;
  return forecast.days.reduce((best, d) => (compareMoney(d.balance, best.balance) < 0 ? d : best));
}

/** How many scheduled transactions land on a forecast day. */
export const eventCount = (day: ForecastDayOut | undefined) => day?.events.length ?? 0;

/** The Balance card's queries: what changes a register's rows (add, edit,
 * mark paid, skip, void, merge) or an account's floor invalidates them too,
 * so the chart never shows yesterday's line beside a changed register. */
export function invalidateBalanceChart(qc: { invalidateQueries: (filters: { queryKey: string[] }) => unknown }) {
  for (const key of ["balance-history", "forecast"]) void qc.invalidateQueries({ queryKey: [key] });
}
