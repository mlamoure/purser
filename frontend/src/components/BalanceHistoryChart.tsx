import { useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ArrowDownRight, ArrowUpRight } from "lucide-react";
import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import { formatDate } from "../lib/dates";
import { compareMoney, formatMoney, moneySign, negateMoney } from "../lib/money";
import { dayNumber, isLiabilityType, shownValue, type ChartPoint } from "../lib/balanceChart";
import { cn } from "../lib/utils";
import { TrendChart, type TrendMark, type TrendReference } from "./TrendChart";
import { Card } from "./ui";

type AccountOut = components["schemas"]["AccountOut"];
type BalanceHistoryOut = components["schemas"]["BalanceHistoryOut"];

export const RANGES = ["1m", "3m", "6m", "ytd", "1y", "5y", "all"] as const;
export type ChartRange = (typeof RANGES)[number];

const RANGE_LABELS: Record<ChartRange, string> = {
  "1m": "1M",
  "3m": "3M",
  "6m": "6M",
  ytd: "YTD",
  "1y": "1Y",
  "5y": "5Y",
  all: "All",
};

const RANGE_OPTIONS = RANGES.map((value) => ({ value, label: RANGE_LABELS[value] }));

const RANGE_PHRASES: Record<ChartRange, string> = {
  "1m": "past month",
  "3m": "past 3 months",
  "6m": "past 6 months",
  ytd: "this year",
  "1y": "past year",
  "5y": "past 5 years",
  all: "all time",
};

const METHOD_HINTS: Record<string, string> = {
  "postings+holdings": "Cash and holdings",
  valuation: "From valuations",
};

/** "12.50" -> "12.5", "10.00" -> "10", "0.00" -> "0": a percent the API
 * sends at two places, without its trailing zeros. */
export function trimZeros(value: string): string {
  return value.includes(".") ? value.replace(/0+$/, "").replace(/\.$/, "") : value;
}

/** The account page's balance history (#594): the reported end-of-day
 * balance — holdings included for brokerage, valuations for loans — drawn as
 * a smooth line over a gradient, with range chips, the change over the
 * window, low/high marks and a crosshair. The line draws itself in when a
 * range loads (skipped under prefers-reduced-motion). A liability charts
 * what is owed, so paying it down reads as a line falling toward zero.
 * Clicking a day (or Enter on it) hands that date to `onPickDate`. */
export function BalanceHistoryChart({
  account,
  onPickDate,
  compact = false,
}: {
  account: AccountOut;
  onPickDate?: (date: string) => void;
  /** About half the height, so a register's rows stay in view (#824). */
  compact?: boolean;
}) {
  const [range, setRange] = useState<ChartRange>("1y");
  const owed = isLiabilityType(account.type);
  const currency = account.currency;
  const money = (v: string | null | undefined) => formatMoney(v, { currency });

  const history = useQuery({
    queryKey: ["balance-history", account.id, range],
    queryFn: async () => {
      const { data, error } = await api.GET("/accounts/{account_id}/balance/history", {
        params: { path: { account_id: account.id }, query: { range } },
      });
      if (error) throw new Error(errorDetail(error));
      return data as BalanceHistoryOut;
    },
    placeholderData: (previous) => previous,
  });
  const data = history.data;

  const view = useMemo(() => {
    if (!data || data.points.length < 2 || data.first_activity == null) return null;
    const points: ChartPoint[] = data.points.map((p) => ({ date: p.date, balance: shownValue(p.balance, owed) }));
    const floor = !owed && account.min_balance ? account.min_balance : null;
    const references: TrendReference[] = floor ? [{ id: "floor", value: floor, label: "Floor" }] : [];
    const pick = (p: { date: string } | null | undefined) =>
      p ? points.findIndex((q) => q.date === p.date) : -1;
    // Owed flips the sign, so the ledger's low is the most owed.
    const lowIndex = pick(owed ? data.high : data.low);
    const highIndex = pick(owed ? data.low : data.high);
    const marks: TrendMark[] = [
      { index: lowIndex, label: owed ? "Most owed" : "Low" },
      { index: highIndex, label: owed ? "Least owed" : "High" },
    ];
    const spanDays = dayNumber(data.end) - dayNumber(data.start);
    return { points, references, marks, lowIndex, highIndex, spanDays };
  }, [data, owed, account.min_balance]);

  // Replay the draw-in once per range, not on a background refetch.
  const [drawKey, setDrawKey] = useState(`${account.id}:${range}`);
  useEffect(() => {
    if (data && data.range === range) setDrawKey(`${account.id}:${range}`);
  }, [data, range, account.id]);

  const change = data ? (owed ? negateMoney(data.change) : data.change) : null;
  // A window that opens near zero makes any percent absurd (+31,864%), so
  // past 1,000% the amount speaks alone.
  const rawPct = data?.change_pct ?? null;
  const changePct =
    rawPct != null && compareMoney(rawPct.replace(/^-/, ""), "1000") < 0
      ? owed
        ? negateMoney(rawPct)
        : rawPct
      : null;
  // Good news is green: a balance going up, or what is owed going down.
  const changeGood = change != null && (owed ? moneySign(change) < 0 : moneySign(change) > 0);
  const changeFlat = change == null || moneySign(change) === 0;

  const summary =
    view && data
      ? `${owed ? "Amount owed" : "Balance"} ${RANGE_PHRASES[range]}: ${money(view.points[0].balance)} on ${formatDate(view.points[0].date)} to ${money(view.points[view.points.length - 1].balance)} on ${formatDate(data.end)}` +
        (view.lowIndex >= 0 ? `, low ${money(view.points[view.lowIndex].balance)} on ${formatDate(view.points[view.lowIndex].date)}` : "") +
        (view.highIndex >= 0 ? `, high ${money(view.points[view.highIndex].balance)} on ${formatDate(view.points[view.highIndex].date)}` : "") +
        ". Use the arrow keys to read each day."
      : "";

  return (
    <Card
      className={cn("overflow-hidden", compact && "p-4 sm:px-6 sm:py-4")}
      role="region"
      aria-label="Balance history"
    >
      <TrendChart
        points={view?.points ?? null}
        currency={currency}
        label={summary}
        drawKey={drawKey}
        loading={!data && history.isLoading}
        error={history.error ? `Could not load the balance history: ${history.error.message}` : null}
        empty={data && !view ? "No balance history yet." : null}
        marks={view?.marks}
        references={view?.references}
        spanDays={view?.spanDays}
        range={{ value: range, options: RANGE_OPTIONS, onChange: setRange }}
        onPick={onPickDate}
        height={compact ? 120 : undefined}
        header={(hovered) => (
          <>
            <p className={cn("text-sm", compact ? "font-semibold" : "text-muted-foreground")}>
              {owed ? "Amount owed" : "Balance history"}
              {data && METHOD_HINTS[data.method] && (
                <span className="text-xs"> · {METHOD_HINTS[data.method]}</span>
              )}
            </p>
            {/* The hovered day replaces the window's change; both live here so
                the line under the pointer never hides behind a tooltip. */}
            <div className="mt-1 flex min-h-7 flex-wrap items-baseline gap-x-2" aria-live="polite">
              {hovered ? (
                <>
                  <span className="text-lg font-semibold">{money(hovered.balance)}</span>
                  <span className="text-sm text-muted-foreground">{formatDate(hovered.date)}</span>
                </>
              ) : data && change != null ? (
                <>
                  <span
                    className={cn(
                      "inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-sm font-semibold",
                      changeFlat
                        ? "bg-muted text-muted-foreground"
                        : changeGood
                          ? "bg-success-soft text-success"
                          : "bg-destructive-soft text-destructive",
                    )}
                  >
                    {!changeFlat &&
                      (moneySign(change) > 0 ? (
                        <ArrowUpRight aria-hidden="true" className="h-3.5 w-3.5" />
                      ) : (
                        <ArrowDownRight aria-hidden="true" className="h-3.5 w-3.5" />
                      ))}
                    {formatMoney(change, { currency, signDisplay: "always" })}
                    {changePct != null && ` (${moneySign(changePct) > 0 ? "+" : ""}${trimZeros(changePct)}%)`}
                  </span>
                  <span className="text-sm text-muted-foreground">{RANGE_PHRASES[range]}</span>
                </>
              ) : null}
            </div>
          </>
        )}
      />
      {view && onPickDate && (
        <p className="mt-1 text-xs text-muted-foreground">Select a day to see its transactions.</p>
      )}
    </Card>
  );
}
