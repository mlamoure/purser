import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, ArrowDownRight, ArrowUpRight } from "lucide-react";
import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import {
  FORECAST_OPTIONS,
  FORECAST_PHRASES,
  HISTORY_PHRASES,
  eventCount,
  isHistory,
  joinSeries,
  lowestAhead,
  offeredOptions,
  type BalancePoint,
  type ChartRanges,
  type ForecastRange,
  type HistoryRange,
} from "../lib/accountChart";
import { ATTENTION_PAGE } from "../lib/attention";
import { dayNumber, isLiabilityType, shownValue } from "../lib/balanceChart";
import { formatDate } from "../lib/dates";
import { amountBasisLabel } from "../lib/labels";
import { compareMoney, formatEstimate, formatMoney, moneySign, negateMoney, typographicMinus } from "../lib/money";
import { cn } from "../lib/utils";
import { EstimatedAmount } from "./EstimatedAmount";
import { OccurrenceCertainty, OccurrenceEvidence } from "./OccurrenceCertainty";
import { Segmented } from "./Segmented";
import { TrendChart, type TrendBand, type TrendMark, type TrendReference } from "./TrendChart";
import { DetailCard } from "./Tooltip";
import { Card } from "./ui";

type AccountOut = components["schemas"]["AccountOut"];
type BalanceHistoryOut = components["schemas"]["BalanceHistoryOut"];
type ForecastOut = components["schemas"]["ForecastOut"];

const METHOD_HINTS: Record<string, string> = {
  "postings+holdings": "Cash and holdings",
};

/** "12.50" -> "12.5", "10.00" -> "10", "0.00" -> "0": a percent the API
 * sends at two places, without its trailing zeros. */
export function trimZeros(value: string): string {
  return value.includes(".") ? value.replace(/0+$/, "").replace(/\.$/, "") : value;
}

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

/** "Dec 19, 2026", or "Dec 19" on a phone, where the summary row is short. */
function PhoneDate({ iso }: { iso: string }) {
  const [monthDay, year] = formatDate(iso).split(", ");
  return year ? (
    <>
      {monthDay}
      <span className="max-sm:hidden">, {year}</span>
    </>
  ) : (
    monthDay
  );
}

/** The most events a day card lists before "+N more". */
const DAY_CARD_EVENTS = 5;

/** The account page's Balance card (#594, #1144): the balance history as the
 * solid line up to Today and, when the forecast is on, the forecast after it
 * as the dashed line, in one chart. Two ranges are chosen separately (how far
 * back, how far ahead); the page keeps them in its address. A liability
 * charts what is owed, on both sides of Today.
 *
 * The summary row names the change over the history window and the lowest
 * balance ahead (or the day the forecast drops below the account's minimum);
 * hovering a day puts that day there instead. Selecting a day hands its date
 * and whether it is ahead of today to `onPickDate`. */
export function BalanceCard({
  account,
  ranges,
  onRangesChange,
  onPickDate,
}: {
  account: AccountOut;
  ranges: ChartRanges;
  onRangesChange: (next: ChartRanges) => void;
  onPickDate?: (date: string, ahead: boolean) => void;
}) {
  const owed = isLiabilityType(account.type);
  const currency = account.currency;
  const closed = !!account.closed_at;
  const money = (v: string | null | undefined) => formatMoney(v, { currency });
  // A day card's event amount, signed as a change with a real minus sign
  // (decision 210): "+$2,400.00", "−$455.00"; an estimated one "≈ −$95.00" (#556).
  const eventAmount = (e: { amount: string; certainty?: { amount_estimated: boolean } | null }) =>
    e.certainty?.amount_estimated
      ? formatEstimate(e.amount, { currency, signDisplay: "always" })
      : typographicMinus(formatMoney(e.amount, { currency, signDisplay: "always" }));
  const range = ranges.history;
  const days = ranges.forecast === "off" ? null : Number(ranges.forecast);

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
  const forecast = useQuery({
    queryKey: ["forecast", account.id, days],
    enabled: days != null,
    queryFn: async () => {
      const { data, error } = await api.GET("/forecast", {
        params: { query: { account: account.id, days: days! } },
      });
      if (error) throw new Error(errorDetail(error));
      return data as ForecastOut;
    },
    placeholderData: (previous) => previous,
  });
  // Draw once (#1152): the chart waits for both answers for the chosen
  // ranges (a failed forecast leaves the history to draw alone, with its
  // error), and until then keeps what it last drew, dimmed, rather than
  // replaying the draw-in on the previous range's placeholder data. A
  // background refetch of the same ranges is fresh at once: no dim, no replay.
  const rangeKey = `${account.id}:${range}:${ranges.forecast}`;
  const ready =
    history.data != null &&
    !history.isPlaceholderData &&
    (days == null || forecast.isError || (forecast.data != null && !forecast.isPlaceholderData));
  const [shown, setShown] = useState<{
    hist: BalanceHistoryOut;
    fc: ForecastOut | undefined;
    range: HistoryRange;
    forecast: ForecastRange;
    key: string;
  } | null>(null);
  const freshFc = days != null && !forecast.isError ? forecast.data : undefined;
  if (ready && (shown?.hist !== history.data || shown?.fc !== freshFc || shown?.key !== rangeKey)) {
    setShown({ hist: history.data, fc: freshFc, range, forecast: ranges.forecast, key: rangeKey });
  }
  const hist = shown?.hist;
  const fc = shown?.fc;
  // The windows the drawn chart covers (the chosen ones once it has drawn).
  // The server answers a window the account's history does not cover as
  // all (#1208): the drawn chart's window is its answer.
  const answered = shown?.hist.range;
  const shownRange = isHistory(answered) ? answered : (shown?.range ?? range);
  const drawKey = shown?.key ?? rangeKey;
  const stale = shown != null && shown.key !== rangeKey;
  // Only the windows the account's history covers, the chosen one pressed
  // at once while it loads.
  const historyOptions = offeredOptions(hist?.ranges);
  const historyValue = stale ? range : shownRange;

  const view = useMemo(() => {
    if (!hist || hist.first_activity == null) return null;
    const { points, joinIndex } = joinSeries(hist, fc, owed);
    if (points.length < 2) return null;
    const ahead = joinIndex >= 0;
    // The minimum balance: on a liability's chart at its negated value.
    const floor = account.min_balance ? shownValue(account.min_balance, owed) : null;
    // What is owed below the line is good news: no shortfall shade there.
    const references: TrendReference[] = floor
      ? [{ id: "floor", value: floor, label: "Minimum", ...(owed ? { shade: false } : {}) }]
      : [];
    const at = (date: string | undefined, fromIndex = 0) =>
      date ? points.findIndex((p, i) => i >= fromIndex && p.date === date) : -1;
    let marks: TrendMark[];
    if (ahead && fc) {
      const low = lowestAhead(fc);
      marks = [{ index: at(low?.date, joinIndex + 1), label: owed ? "Most owed" : "Low", direct: true }];
    } else {
      // Owed flips the sign, so the ledger's low is the most owed.
      marks = [
        { index: at((owed ? hist.high : hist.low)?.date), label: owed ? "Most owed" : "Low" },
        { index: at((owed ? hist.low : hist.high)?.date), label: owed ? "Least owed" : "High" },
      ];
    }
    // One dot per forecast day with events; the estimate band on the
    // forecast's days only.
    const dots = points.flatMap((p, index) => (p.ahead && (p.day?.events.length ?? 0) > 0 ? [index] : []));
    const band: (TrendBand | null)[] | null = points.some((p) => p.band) ? points.map((p) => p.band ?? null) : null;
    const spanDays = dayNumber(points[points.length - 1].date) - dayNumber(points[0].date);
    return { points, joinIndex, ahead, references, marks, dots, band, spanDays };
  }, [hist, fc, owed, account.min_balance]);

  const change = hist ? (owed ? negateMoney(hist.change) : hist.change) : null;
  // A window that opens near zero makes any percent absurd (+31,864%), so
  // past 1,000% the amount speaks alone.
  const rawPct = hist?.change_pct ?? null;
  const changePct =
    rawPct != null && compareMoney(rawPct.replace(/^-/, ""), "1000") < 0 ? (owed ? negateMoney(rawPct) : rawPct) : null;
  // Good news is green: a balance going up, or what is owed going down.
  const changeGood = change != null && (owed ? moneySign(change) < 0 : moneySign(change) > 0);
  const changeFlat = change == null || moneySign(change) === 0;

  const low = fc ? lowestAhead(fc) : null;
  const end = fc?.days[fc.days.length - 1];
  const today = fc?.days[0]?.date ?? null;
  const lowestWord = owed ? "most owed" : "lowest";
  const fcPhrase = fc && shown && shown.forecast !== "off" ? FORECAST_PHRASES[shown.forecast] : null;

  // The figures behind the change chip, all the server's (#1153): the
  // window's first point, today's balance and the change, as owed on a
  // liability's chart. The forecast is not in them.
  const period = HISTORY_PHRASES[shownRange];
  const changeText =
    change != null
      ? `${formatMoney(change, { currency, signDisplay: "always" })}${changePct != null ? ` (${moneySign(changePct) > 0 ? "+" : ""}${trimZeros(changePct)}%)` : ""}`
      : "";
  const opening = hist?.points[0] ?? null;
  const openingText = opening ? money(shownValue(opening.balance, owed)) : "";
  const currentText = hist ? money(shownValue(hist.current, owed)) : "";
  // The chip's words for a screen reader (the card is visual only); the
  // period is the lead just before it.
  const changeWords = opening
    ? `Change ${changeText}, from ${openingText} on ${formatDate(opening.date)} to ${currentText} today. The forecast is not counted.`
    : `Change ${changeText}. The forecast is not counted.`;
  const changeCard = (
    <div className="flex flex-col gap-1" data-testid="change-card">
      <span className="font-semibold">{period}</span>
      {opening && (
        <div className="flex justify-between gap-2">
          <span className="text-muted-foreground">{formatDate(opening.date)}</span>
          <span className="font-medium">{openingText}</span>
        </div>
      )}
      <div className="flex justify-between gap-2">
        <span className="text-muted-foreground">Today</span>
        <span className="font-medium">{currentText}</span>
      </div>
      <div className="flex justify-between gap-2 border-t border-border pt-1">
        <span className="text-muted-foreground">Change</span>
        <span className="font-semibold">{changeText}</span>
      </div>
      <span className="text-xs text-muted-foreground">The forecast is not counted.</span>
    </div>
  );

  const label = view
    ? `${owed ? "Amount owed" : "Balance"} ${period.toLowerCase()}: ${money(view.points[0].balance)} on ${formatDate(view.points[0].date)}` +
      (view.ahead && fc && low && end
        ? `, ${money(shownValue(fc.start_balance, owed))} today` +
          `, forecast ${owed ? "most owed" : "lowest"} ${money(shownValue(low.balance, owed))} on ${formatDate(low.date)}` +
          `, ${money(shownValue(end.balance, owed))} by ${formatDate(end.date)}` +
          (fc.first_shortfall ? `, below the ${money(fc.min_balance)} minimum from ${formatDate(fc.first_shortfall)}` : "")
        : ` to ${money(view.points[view.points.length - 1].balance)} on ${formatDate(view.points[view.points.length - 1].date)}`) +
      ". Use the arrow keys to read each day."
    : "";

  const scheduled = fc?.coverage.schedules_active ?? 0;
  const flat = !!fc && scheduled === 0 && fc.days.every((d) => d.events.length === 0);
  const banded = !!fc && fc.days.some((d) => d.low != null && d.high != null);

  return (
    // Clipped sideways only: the day card hangs below the plot (#1143).
    <Card className="overflow-x-clip p-4 sm:px-6 sm:py-4" role="region" aria-label="Balance">
      <TrendChart
        title={
          <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
            <h2 className="text-sm font-semibold">
              {owed ? "Amount owed" : "Balance"}
              {hist && METHOD_HINTS[hist.method] && (
                <span className="text-xs font-normal text-muted-foreground"> · {METHOD_HINTS[hist.method]}</span>
              )}
            </h2>
            <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
              {historyOptions.length > 0 && (
                <div className="flex items-center gap-2">
                  <span aria-hidden="true" className="text-xs text-muted-foreground">
                    History
                  </span>
                  <Segmented
                    label="History"
                    options={historyOptions}
                    value={historyValue}
                    onChange={(history) => onRangesChange({ ...ranges, history })}
                  />
                </div>
              )}
              {!closed && (
                <div className="flex items-center gap-2">
                  <span aria-hidden="true" className="text-xs text-muted-foreground">
                    Forecast
                  </span>
                  <Segmented
                    label="Forecast"
                    options={FORECAST_OPTIONS}
                    value={ranges.forecast}
                    onChange={(next) => onRangesChange({ ...ranges, forecast: next })}
                  />
                </div>
              )}
            </div>
          </div>
        }
        points={view?.points ?? null}
        currency={currency}
        label={label}
        drawKey={drawKey}
        stale={stale}
        loading={!shown && !history.isError}
        error={
          history.error
            ? `Could not load the balance history: ${history.error.message}`
            : forecast.error && days != null
              ? `Could not load the forecast: ${forecast.error.message}`
              : null
        }
        empty={hist && !view ? "No balance history yet." : null}
        marks={view?.marks}
        references={view?.references}
        dots={view?.dots}
        band={view?.band}
        dashFrom={view?.ahead ? view.joinIndex : undefined}
        nowIndex={view?.ahead ? view.joinIndex : undefined}
        todayLine={!!view?.ahead}
        height={210}
        spanDays={view?.spanDays}
        onPick={onPickDate ? (date) => onPickDate(date, today != null && date > today) : undefined}
        header={(hovered) => {
          // The chart hands back one of `view.points`, the joined series.
          const point = hovered as BalancePoint | null;
          return point ? (
                <>
                  <span className="text-lg font-semibold">{money(point.balance)}</span>
                  <span className="text-sm text-muted-foreground">
                    {formatDate(point.date)}
                    {point.ahead &&
                      `, forecast${eventCount(point.day) > 0 ? `, ${eventCount(point.day)} scheduled` : ""}`}
                  </span>
                </>
              ) : hist && change != null ? (
                <>
                  {/* Each half leads with its period (#1153). The row never
                      wraps (decision 216) and is a size container: under
                      54rem (a phone, a narrow window) it has room for one
                      half, so with the forecast on, what lies ahead. */}
                  <span className={cn("text-sm", fc && "@max-[54rem]:hidden")}>{HISTORY_PHRASES[shownRange]}</span>
                  <DetailCard focusable card={changeCard}>
                    <span
                      data-testid="change-chip"
                      className={cn(
                        "inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-sm font-semibold",
                        fc && "@max-[54rem]:hidden",
                        changeFlat
                          ? "bg-muted text-muted-foreground"
                          : changeGood
                            ? "bg-success-soft text-success"
                            : "bg-destructive-soft text-destructive",
                      )}
                    >
                      <span aria-hidden="true" className="inline-flex items-center gap-1">
                        {!changeFlat &&
                          (moneySign(change) > 0 ? (
                            <ArrowUpRight className="h-3.5 w-3.5" />
                          ) : (
                            <ArrowDownRight className="h-3.5 w-3.5" />
                          ))}
                        {changeText}
                      </span>
                      <span className="sr-only">{changeWords}</span>
                    </span>
                  </DetailCard>
                  {fc && low && end && fcPhrase && (
                    <>
                      <span className="text-sm">
                        <span aria-hidden="true" className="text-muted-foreground @max-[54rem]:hidden">
                          ·{" "}
                        </span>
                        {fcPhrase}:
                      </span>
                      {/* Narrower still: under 60rem the chip drops "your" and
                          the low goes (the chart labels it), under 36rem the
                          line its "then ... by"; on a phone the dates drop
                          their year and the chip its icon and "minimum". */}
                      {fc.first_shortfall ? (
                        <>
                          <span className="inline-flex items-center gap-1 rounded-full bg-destructive-soft px-2 py-0.5 text-sm font-semibold text-destructive">
                            <AlertTriangle aria-hidden="true" className="h-3.5 w-3.5 max-sm:hidden" />
                            <span>
                              Below <span className="@max-[60rem]:hidden">your </span>
                              {money(fc.min_balance)} <span className="max-sm:hidden">minimum </span>from{" "}
                              <PhoneDate iso={fc.first_shortfall} />
                            </span>
                          </span>
                          <span className="text-sm text-muted-foreground @max-[60rem]:hidden">{lowestWord}</span>
                          <span className="text-sm font-semibold @max-[60rem]:hidden">
                            {money(shownValue(low.balance, owed))}
                          </span>
                        </>
                      ) : (
                        <>
                          <span className="text-sm text-muted-foreground">{lowestWord}</span>
                          <span className="text-sm font-semibold">{money(shownValue(low.balance, owed))}</span>
                          <span className="text-sm text-muted-foreground">
                            on <PhoneDate iso={low.date} />
                            <span className="@max-[36rem]:hidden">
                              , then {money(shownValue(end.balance, owed))} by {formatDate(end.date)}
                            </span>
                          </span>
                        </>
                      )}
                    </>
                  )}
                </>
              ) : null;
        }}
        dayCard={(point) => {
          const p = point as BalancePoint;
          const day = p.ahead ? p.day : undefined;
          if (!day || day.events.length === 0) return null;
          const ranged =
            p.band != null && (compareMoney(p.band.low, p.balance) !== 0 || compareMoney(p.band.high, p.balance) !== 0);
          return (
            <>
              <div className="flex items-baseline justify-between gap-2">
                <span className="font-semibold">{formatDate(p.date)}</span>
                <span className="text-xs text-muted-foreground">Forecast</span>
              </div>
              <div className="flex justify-between gap-2">
                <span className="text-muted-foreground">{owed ? "Owed after" : "Balance after"}</span>
                <span className="font-semibold">{money(p.balance)}</span>
              </div>
              {ranged && p.band && (
                <div className="flex justify-between gap-2 text-xs text-muted-foreground">
                  <span>Could be</span>
                  <span>
                    {money(p.band.low)} to {money(p.band.high)}
                  </span>
                </div>
              )}
              <div className="mb-1 mt-1.5 border-t border-border" />
              {day.events.slice(0, DAY_CARD_EVENTS).map((e, i) => (
                <div key={i} className="flex justify-between gap-3">
                  <span className="min-w-0">
                    <span className="block truncate">{e.label}</span>
                    {e.certainty?.amount_estimated && e.basis && (
                      <span className="block truncate text-xs text-muted-foreground">{amountBasisLabel(e.basis)}</span>
                    )}
                    {e.overdue && <span className="block text-xs text-destructive">overdue</span>}
                  </span>
                  <span
                    className={cn("shrink-0 whitespace-nowrap", moneySign(e.amount) > 0 && "font-medium text-success")}
                  >
                    {eventAmount(e)}
                  </span>
                </div>
              ))}
              {day.events.length > DAY_CARD_EVENTS && (
                <span className="text-xs text-muted-foreground">+{day.events.length - DAY_CARD_EVENTS} more</span>
              )}
            </>
          );
        }}
      />

      {view && fc && (
        <>
          <p className="mt-2 text-xs text-muted-foreground">
            {flat
              ? "No scheduled transactions on this account, so the forecast is flat."
              : `Dashed: what ${plural(scheduled, "scheduled transaction")} will do to the balance.` +
                (banded ? " Shaded: the range of the estimated amounts." : "")}
            {fc.coverage.suggestions_open > 0 && (
              <>
                {" "}
                <Link to={ATTENTION_PAGE} className="underline">
                  {plural(fc.coverage.suggestions_open, "suggestion")} open
                </Link>
                .
              </>
            )}
            {(fc.coverage.matches_pending ?? 0) > 0 &&
              ` ${fc.coverage.matches_pending} awaiting match confirmation (left out as paid).`}
            {/* A cash account's worst case, when its estimates could take it
                under its minimum (or zero) though the expected line stays above. */}
            {!owed &&
              fc.pessimistic_low &&
              compareMoney(fc.pessimistic_low.balance, fc.min_balance ?? "0") < 0 &&
              !fc.first_shortfall &&
              ` Could dip to ${money(fc.pessimistic_low.balance)} on ${formatDate(fc.pessimistic_low.date)} if estimates come in at the edge of their range.`}
            {onPickDate && " Select a day to see it in the register."}
          </p>
          <details className="mt-1 text-sm">
            <summary className="cursor-pointer text-xs font-medium text-primary">Upcoming and estimate details</summary>
            <div className="max-h-80 space-y-2 overflow-auto">
              {fc.days.flatMap((day) =>
                day.events.map((event, index) => (
                  <div key={`${day.date}-${index}`}>
                    <span>
                      {formatDate(day.date)} · {event.label} ·{" "}
                      {event.certainty?.amount_estimated ? (
                        <EstimatedAmount value={event.amount} currency={currency} />
                      ) : (
                        money(event.amount)
                      )}
                    </span>
                    <span className="text-xs text-muted-foreground">
                      {" "}
                      · Amount calculation: {event.basis ? amountBasisLabel(event.basis) : "not recorded"}
                    </span>
                    <OccurrenceCertainty value={event.certainty} />
                    {event.certainty?.slot && (
                      <OccurrenceEvidence
                        slot={event.certainty.slot}
                        onSaved={() => {
                          void forecast.refetch();
                        }}
                      />
                    )}
                  </div>
                )),
              )}
            </div>
          </details>
        </>
      )}
      {view && !fc && onPickDate && (
        <p className="mt-1 text-xs text-muted-foreground">Select a day to see its transactions.</p>
      )}
    </Card>
  );
}
