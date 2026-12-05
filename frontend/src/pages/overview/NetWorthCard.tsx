import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { addDays, formatDate } from "../../lib/dates";
import { formatMoney, moneySign, negateMoney, percentOf, sumMoney } from "../../lib/money";
import type { ChartPoint } from "../../lib/balanceChart";
import { cn } from "../../lib/utils";
import { Card, ErrorText } from "../../components/ui";
import { StatTile } from "../../components/StatTile";
import { TrendChart } from "../../components/TrendChart";
import { monthsBefore } from "./format";
import { useSettledToday } from "../../lib/clock";

type PotentialNetWorthOut = components["schemas"]["PotentialNetWorthOut"];

export const NET_WORTH_RANGES = ["1m", "3m", "6m", "ytd", "1y", "all"] as const;
export type NetWorthRange = (typeof NET_WORTH_RANGES)[number];

const RANGE_LABELS: Record<NetWorthRange, string> = {
  "1m": "1M",
  "3m": "3M",
  "6m": "6M",
  ytd: "YTD",
  "1y": "1Y",
  all: "All",
};
const RANGE_OPTIONS = NET_WORTH_RANGES.map((value) => ({ value, label: RANGE_LABELS[value] }));

/** GET /networth/series refuses a window longer than its cap (3660 days);
 * "All" starts no earlier than this many days back. */
const SERIES_CAP_DAYS = 3650;

/** The window's first day for a range ending `today`; `oldest` is the
 * oldest transaction's date, for "All" (null while unknown or when there is
 * none). */
export function rangeStart(range: NetWorthRange, today: string, oldest: string | null): string | null {
  switch (range) {
    case "1m":
      return monthsBefore(today, 1);
    case "3m":
      return monthsBefore(today, 3);
    case "6m":
      return monthsBefore(today, 6);
    case "ytd":
      return `${today.slice(0, 4)}-01-01`;
    case "1y":
      return monthsBefore(today, 12);
    case "all": {
      if (!oldest) return null;
      const floor = addDays(today, -SERIES_CAP_DAYS);
      const start = oldest < floor ? floor : oldest;
      return start > today ? today : start;
    }
  }
}

function changePhrase(range: NetWorthRange, start: string): string {
  switch (range) {
    case "1m":
      return "in the past month";
    case "3m":
      return "in the past 3 months";
    case "6m":
      return "in the past 6 months";
    case "ytd":
      return "this year";
    case "1y":
      return "in the past year";
    case "all":
      return `since ${formatDate(start)}`;
  }
}

/** The oldest pending or posted transaction's date: the list is newest
 * first, so its last row (one more read, at offset total - 1). */
async function oldestTransactionDate(): Promise<string | null> {
  const status = ["pending", "posted"];
  const first = await api.GET("/transactions", { params: { query: { status, limit: 1 } } });
  if (first.error) throw new Error(errorDetail(first.error));
  const total = first.data?.total ?? 0;
  if (total === 0) return null;
  if (total === 1) return first.data?.items[0]?.date ?? null;
  const last = await api.GET("/transactions", {
    params: { query: { status, limit: 1, offset: total - 1 } },
  });
  if (last.error) throw new Error(errorDetail(last.error));
  return last.data?.items[0]?.date ?? null;
}

/** The net worth card (#826): today's figure, the change over the chosen
 * range (first and last point of the series, subtracted as decimals), the
 * range switch, the chart, then Assets and Liabilities and the unvested
 * scenario. */
export function NetWorthCard() {
  const today = useSettledToday();
  const [range, setRange] = useState<NetWorthRange>("1y");

  const networth = useQuery({
    queryKey: ["networth"],
    queryFn: async () => {
      const { data, error } = await api.GET("/networth", { params: { query: {} } });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
  });
  const potential = useQuery({
    queryKey: ["networth", "potential"],
    queryFn: async () => {
      const { data, error } = await api.GET("/networth/potential");
      if (error) throw new Error(errorDetail(error));
      return data;
    },
  });
  const oldest = useQuery({
    queryKey: ["transactions", "oldest"],
    queryFn: oldestTransactionDate,
    enabled: range === "all",
  });

  const start = today ? rangeStart(range, today, oldest.data ?? null) : null;
  const series = useQuery({
    queryKey: ["networth", "series", start, today],
    queryFn: async () => {
      const { data, error } = await api.GET("/networth/series", {
        params: { query: { start: start!, end: today! } },
      });
      if (error) throw new Error(errorDetail(error));
      return data ?? [];
    },
    enabled: start != null,
    placeholderData: (previous) => previous,
  });

  const points = useMemo<ChartPoint[] | null>(() => {
    const rows = series.data;
    if (!rows || rows.length < 2) return null;
    return rows.map((p) => ({ date: p.as_of, balance: p.net_worth }));
  }, [series.data]);

  // Replay the draw-in once per range, when its data is in, not on a
  // background refetch (#1152): until then the previous range's chart (the
  // placeholder data) stays, dimmed. The key changes in the same render as
  // the data, so the new chart never shows undrawn for a frame.
  const [drawKey, setDrawKey] = useState(range);
  if (series.data && !series.isPlaceholderData && drawKey !== range) setDrawKey(range);

  const change = points
    ? sumMoney([points[points.length - 1].balance, negateMoney(points[0].balance)])
    : null;
  // A window that opens near zero makes any percent absurd: past 1,000% the
  // amount speaks alone.
  const pct = change && points ? percentOf(change, points[0].balance) : null;
  const sign = change ? (moneySign(change) < 0 ? "-" : moneySign(change) > 0 ? "+" : "") : "";
  const pctText = pct != null && pct < 1000 ? ` (${sign}${pct}%)` : "";

  const noHistory = range === "all" && oldest.isSuccess && oldest.data == null;
  const loading = (start != null && series.isLoading) || (range === "all" && oldest.isLoading);

  return (
    <Card role="region" aria-label="Net worth" className="space-y-4">
      {networth.error && <ErrorText>{networth.error.message}</ErrorText>}
      <TrendChart
        points={points}
        currency="USD"
        label={
          points
            ? `Net worth ${changePhrase(drawKey, points[0].date)}: ${formatMoney(points[0].balance)} on ${formatDate(points[0].date)} to ${formatMoney(points[points.length - 1].balance)} on ${formatDate(points[points.length - 1].date)}`
            : "Net worth"
        }
        drawKey={drawKey}
        stale={series.isPlaceholderData}
        loading={loading}
        error={
          series.error
            ? `Could not load the net worth history: ${series.error.message}`
            : oldest.error
              ? `Could not find the oldest transaction: ${oldest.error.message}`
              : null
        }
        empty={
          noHistory
            ? "No transactions yet: net worth history starts with the first one."
            : "Not enough history yet to draw a trend."
        }
        range={{ value: range, options: RANGE_OPTIONS, onChange: setRange }}
        title={
          <div className="space-y-1">
            <h2 className="text-sm font-medium text-muted-foreground">Net worth</h2>
            <p className="text-3xl font-semibold leading-tight tracking-tight">
              {formatMoney(networth.data?.net_worth)}
            </p>
          </div>
        }
        header={(hovered) =>
          hovered ? (
            <span className="text-sm text-muted-foreground">
              {formatMoney(hovered.balance)} on {formatDate(hovered.date)}
            </span>
          ) : change && points ? (
            <span className="text-sm text-muted-foreground" data-testid="networth-change">
              <span
                className={cn(
                  "font-semibold",
                  moneySign(change) > 0 && "text-success",
                  moneySign(change) < 0 && "text-destructive",
                )}
              >
                {formatMoney(change, { signDisplay: "always" })}
                {pctText}
              </span>{" "}
              {changePhrase(drawKey, points[0].date)}
            </span>
          ) : null
        }
      />

      <div className="flex flex-wrap gap-x-8 gap-y-3 border-t border-border pt-4">
        <div role="region" aria-label="Assets">
          <StatTile label="Assets" value={formatMoney(networth.data?.assets)} />
        </div>
        <div role="region" aria-label="Liabilities">
          {/* The API sends liabilities as a positive total (what is owed),
              while each liability account's balance is negative. The tile
              shows the same sign as those rows (-$380.00, not $380.00) so the
              two never read as different amounts, and red marks it as owed;
              Net worth is Assets plus this. */}
          <StatTile
            label="Liabilities"
            tone="negative"
            value={networth.data ? formatMoney(negateMoney(networth.data.liabilities)) : "—"}
          />
        </div>
      </div>

      {potential.error && (
        <ErrorText>{`Unvested values unavailable: ${potential.error.message}`}</ErrorText>
      )}
      <UnvestedValue value={potential.data} />
    </Card>
  );
}

/** The optional unvested-stock scenario, under the owned totals: nothing at
 * all when there are no unvested awards. */
function UnvestedValue({ value }: { value: PotentialNetWorthOut | undefined }) {
  if (!value || (value.complete && value.unvested_awards === 0)) return null;
  return (
    <div className="border-t border-border pt-3 text-sm" role="group" aria-label="Including unvested">
      <p className="flex flex-wrap items-baseline justify-between gap-x-2">
        <span className="text-muted-foreground">Including unvested</span>
        <span className="font-semibold">{formatMoney(value.potential_net_worth)}</span>
      </p>
      <p className="mt-1 flex flex-wrap items-baseline justify-between gap-x-2 text-xs">
        <span className="text-muted-foreground">Assets including unvested</span>
        <span className="font-medium">{formatMoney(value.potential_assets)}</span>
      </p>
      {!value.complete && <p className="mt-1 text-xs text-warning">Valuation incomplete</p>}
      {value.stale_price_symbols.length > 0 && (
        <p className="mt-1 text-xs text-warning">Stale prices: {value.stale_price_symbols.join(", ")}.</p>
      )}
      <details className="mt-2 text-xs text-muted-foreground">
        <summary className="cursor-pointer">Unvested stock: {formatMoney(value.unvested_value)}</summary>
        <p className="mt-2">
          If all captured awards vest, at recorded stock prices and before tax withholding.
        </p>
        {!value.complete && (
          <p className="mt-2">
            Known priced awards: {formatMoney(value.known_unvested_value)}.
            {value.unknown_quantity_awards > 0 &&
              ` ${value.unknown_quantity_awards} award(s) have unknown remaining units.`}
            {value.unpriced_symbols.length > 0 && ` No usable price for ${value.unpriced_symbols.join(", ")}.`}
            {value.unsupported_currency_awards > 0 && " Some awards need currency conversion."}
          </p>
        )}
        <p className="mt-2">
          {value.oldest_price_as_of && `Oldest price: ${formatDate(value.oldest_price_as_of)}`}
          {value.next_vest_date && ` · Next scheduled vest: ${formatDate(value.next_vest_date)}`}
        </p>
      </details>
    </div>
  );
}
