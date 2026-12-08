import { useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { compareMoney, formatMoney, moneySign, negateMoney } from "../../lib/money";
import type { ChartPoint } from "../../lib/balanceChart";
import { isHistory, offeredOptions, type HistoryRange } from "../../lib/accountChart";
import { cn } from "../../lib/utils";
import { Card, ErrorText } from "../../components/ui";
import { StatTile } from "../../components/StatTile";
import { TrendChart } from "../../components/TrendChart";
import { trimZeros } from "../../components/BalanceCard";
import { useSettledToday } from "../../lib/clock";

type PotentialNetWorthOut = components["schemas"]["PotentialNetWorthOut"];

/** The Overview's address keeps the chosen window here (`?networth=5y`),
 * absent at the default. */
const RANGE_PARAM = "networth";

function changePhrase(range: HistoryRange, start: string): string {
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
    case "5y":
      return "in the past 5 years";
    case "10y":
      return "in the past 10 years";
    case "all":
      return `since ${formatDate(start)}`;
  }
}

/** The window the card opens at, as the server picks it: a year when the
 * history covers one, else all of it. */
const defaultRange = (ranges: readonly string[]): HistoryRange => (ranges.includes("1y") ? "1y" : "all");

/** The net worth card (#826): today's figure, the change over the chosen
 * range (the server's figures), the range switch, the chart, then Assets and
 * Liabilities and the unvested scenario. The switch offers only the windows
 * the ledger's history covers, and All reaches its first day at any depth
 * (#1208). */
export function NetWorthCard() {
  const today = useSettledToday();
  const [params, setParams] = useSearchParams();
  const asked = params.get(RANGE_PARAM);
  const chosen = isHistory(asked) ? asked : null;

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
  const history = useQuery({
    queryKey: ["networth", "history", chosen, today],
    queryFn: async () => {
      const { data, error } = await api.GET("/networth/history", {
        params: { query: chosen ? { range: chosen } : {} },
      });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
    enabled: today != null,
    placeholderData: (previous) => previous,
  });
  const data = history.data;

  const points = useMemo<ChartPoint[] | null>(() => {
    const rows = data?.points;
    if (!rows || rows.length < 2) return null;
    return rows.map((p) => ({ date: p.date, balance: p.net_worth }));
  }, [data]);

  // The window the chart on screen shows (the server's answer: a window the
  // history does not cover answers as all); the switch shows the chosen one
  // at once while it loads.
  const shown: HistoryRange = data?.range ?? "all";
  // (Choosing the default removes the address's value: the default then.)
  const pressed: HistoryRange =
    history.isPlaceholderData && data ? (chosen ?? defaultRange(data.ranges)) : shown;
  const options = offeredOptions(data?.ranges);
  const setRange = (next: HistoryRange) => {
    const nextParams = new URLSearchParams(params);
    if (data && next === defaultRange(data.ranges)) nextParams.delete(RANGE_PARAM);
    else nextParams.set(RANGE_PARAM, next);
    setParams(nextParams, { replace: true });
  };

  // Replay the draw-in once per range, when its data is in, not on a
  // background refetch (#1152): until then the previous range's chart (the
  // placeholder data) stays, dimmed. The key changes in the same render as
  // the data, so the new chart never shows undrawn for a frame.
  const [drawKey, setDrawKey] = useState<HistoryRange | null>(null);
  if (data && !history.isPlaceholderData && drawKey !== shown) setDrawKey(shown);
  const phraseRange = drawKey ?? shown;

  const change = points && data ? data.change : null;
  // A window that opens near zero makes any percent absurd: past 1,000% the
  // amount speaks alone.
  const pct = data?.change_pct ?? null;
  const pctShown = pct != null && compareMoney(pct.replace(/^-/, ""), "1000") < 0 ? pct : null;
  const sign = change ? (moneySign(change) < 0 ? "-" : moneySign(change) > 0 ? "+" : "") : "";
  const pctText = pctShown != null ? ` (${sign}${trimZeros(pctShown.replace(/^-/, ""))}%)` : "";

  const noHistory = data != null && data.history_start == null;

  return (
    <Card role="region" aria-label="Net worth" className="space-y-4">
      {networth.error && <ErrorText>{networth.error.message}</ErrorText>}
      <TrendChart
        points={points}
        currency="USD"
        label={
          points
            ? `Net worth ${changePhrase(phraseRange, points[0].date)}: ${formatMoney(points[0].balance)} on ${formatDate(points[0].date)} to ${formatMoney(points[points.length - 1].balance)} on ${formatDate(points[points.length - 1].date)}`
            : "Net worth"
        }
        drawKey={drawKey ?? "initial"}
        stale={history.isPlaceholderData}
        loading={today == null || history.isLoading}
        error={history.error ? `Could not load the net worth history: ${history.error.message}` : null}
        empty={
          noHistory
            ? "No transactions yet: net worth history starts with the first one."
            : "Not enough history yet to draw a trend."
        }
        range={options.length > 0 ? { value: pressed, options, onChange: setRange } : undefined}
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
              {changePhrase(phraseRange, points[0].date)}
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
