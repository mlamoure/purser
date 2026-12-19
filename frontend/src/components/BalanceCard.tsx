import { usePickable } from "../agent-ui/Pickable";
import { useMemo, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import type { components } from "../api/schema";
import {
  FORECAST_OPTIONS,
  HISTORY_PHRASES,
  balanceChartQuery,
  chartPoints,
  isHistory,
  marker,
  offeredOptions,
  type BalanceChartOut,
  type BalancePoint,
  type ChartRanges,
  type ForecastRange,
  type HistoryRange,
} from "../lib/accountChart";
import { ATTENTION_PAGE } from "../lib/attention";
import { dayNumber, isLiabilityType } from "../lib/balanceChart";
import { formatDate } from "../lib/dates";
import { amountBasisLabel } from "../lib/labels";
import { compareMoney, formatEstimate, formatMoney, formatNonzeroMoney, formatThresholdMoney, moneySign, typographicMinus } from "../lib/money";
import { cn } from "../lib/utils";
import { EstimatedAmount } from "./EstimatedAmount";
import { OccurrenceCertainty, OccurrenceEvidence } from "./OccurrenceCertainty";
import { Segmented } from "./Segmented";
import { TrendChart, type TrendBand, type TrendGap, type TrendLine, type TrendReference } from "./TrendChart";
import { LegendItem, PUT_IN_COLOR, PUT_IN_HINT, PUT_IN_LABEL } from "./ChartLegend";
import { DetailCard, Hint } from "./Tooltip";
import { Card } from "./ui";

type AccountOut = components["schemas"]["AccountOut"];
type BalanceChartAlertOut = components["schemas"]["BalanceChartAlertOut"];

const METHOD_HINTS: Record<string, string> = {
  "postings+holdings": "Cash and holdings",
};

/** "12.50" -> "12.5", "10.00" -> "10", "0.00" -> "0": a percent the API
 * sends at two places, without its trailing zeros. */
export function trimZeros(value: string): string {
  return value.includes(".") ? value.replace(/0+$/, "").replace(/\.$/, "") : value;
}

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

/** An alert of the chart read in words: the first forecast day the balance
 * goes below zero or the minimum, or what is owed goes over the limit. */
export function alertText(alert: BalanceChartAlertOut, currency: string, limit: string | null = null): string {
  const on = formatDate(alert.date);
  // An over-limit alert's threshold is the read's credit_limit.
  const line = alert.threshold ?? limit;
  const threshold = line != null ? formatThresholdMoney(line, currency) : null;
  // An opening alert: today's balance, before what is due today, is
  // already past the line.
  const now = alert.opening;
  switch (alert.kind) {
    case "below_zero":
      return now ? "Is below zero now." : `Falls below zero on ${on}.`;
    case "below_minimum":
      return now ? `Is below your ${threshold} minimum now.` : `Falls below your ${threshold} minimum on ${on}.`;
    case "over_limit": {
      const yours = threshold ? `your ${threshold} limit` : "your limit";
      return now ? `Is over ${yours} now.` : `Goes over ${yours} on ${on}.`;
    }
  }
}

function SummaryTile({
  label,
  value,
  detail,
  warning = false,
  valueClassName,
}: {
  label: string;
  value: ReactNode;
  detail: ReactNode;
  warning?: boolean;
  valueClassName?: string;
}) {
  return (
    <div className={cn("flex min-w-0 flex-col gap-0.5 rounded-lg px-3.5 py-2.5", warning ? "bg-destructive-soft text-destructive" : "bg-muted")}>
      <span className={cn("text-xs", !warning && "text-muted-foreground")}>{label}</span>
      <span className={cn("text-xl font-semibold leading-tight tracking-tight tabular-nums", valueClassName)}>{value}</span>
      <span className={cn("text-xs", !warning && "text-muted-foreground")}>{detail}</span>
    </div>
  );
}

/** The day card's last line where selecting a day opens the register. */
const PICK_HINT = "Click to see it in the register";

/** The most events a day card lists before "+N more". */
const DAY_CARD_EVENTS = 5;

/** The account page's Balance card (#594, #1144): the balance history as the
 * solid line up to Today and, when the forecast is on, the forecast after it
 * as the dashed line, in one chart. Two ranges are chosen separately (how far
 * back, how far ahead); the page keeps them in its address. A liability
 * charts what is owed, on both sides of Today.
 *
 * Summary tiles show the history change, the lowest point on the whole
 * plot and the forecast end when the balance moves. Selecting a day hands its date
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
  const currency = account.currency;
  const closed = !!account.closed_at;
  const money = (v: string | null | undefined) => formatMoney(v, { currency });
  // A day card's event amount, signed as a change with a real minus sign
  // (decision 210): "+$2,400.00", "−$455.00"; an estimated one "≈ −$95.00" (#556).
  const eventAmount = (e: { amount: string; certainty?: { amount_estimated: boolean } | null }) =>
    e.certainty?.amount_estimated
      ? formatEstimate(e.amount, { currency, signDisplay: "always" })
      : typographicMinus(formatMoney(e.amount, { currency, signDisplay: "always" }));
  // A day card names an occurrence by its payee, as the register does, or
  // by its description where it has none (a transfer) (#1442); the
  // description follows when it says something else, so two schedules from
  // one payee on one day are told apart.
  const eventName = (e: { payee?: string | null; label: string }) => e.payee ?? e.label;
  const eventDetail = (e: { payee?: string | null; label: string }) =>
    e.payee != null && e.label !== e.payee ? e.label : null;
  const range = ranges.history;
  const days = ranges.forecast === "off" ? null : Number(ranges.forecast);

  // One read (#1333): history and forecast from one snapshot, with every
  // figure the card shows already computed by the server.
  const read = useQuery({
    ...balanceChartQuery(account.id, range, days),
    placeholderData: (previous) => previous,
  });
  // A failed read with the forecast on leaves the history to draw alone,
  // with the error (#1152): what loaded stays on screen.
  const historyAlone = useQuery({
    ...balanceChartQuery(account.id, range, null),
    enabled: days != null && read.isError,
  });
  const answer = days != null && read.isError ? historyAlone : read;

  // Draw once (#1152): until the read for the chosen ranges is in, the chart
  // keeps what it last drew, dimmed, rather than replaying the draw-in on the
  // previous range's placeholder data. A background refetch of the same
  // ranges is fresh at once: no dim, no replay.
  const rangeKey = `${account.id}:${range}:${ranges.forecast}`;
  const ready =
    answer.data != null && !answer.isPlaceholderData && !answer.isError && answer.fetchStatus === "idle";
  const [shown, setShown] = useState<{ chart: BalanceChartOut; range: HistoryRange; forecast: ForecastRange; key: string } | null>(null);
  if (ready && answer.data && (shown?.chart !== answer.data || shown?.key !== rangeKey)) {
    setShown({ chart: answer.data, range, forecast: ranges.forecast, key: rangeKey });
  }
  const chart = shown?.chart;
  // What is owed on a card or loan, as the read says; the account's type
  // names the card until the first read is in.
  const owed = chart?.owed ?? isLiabilityType(account.type);
  const lowLabel = owed ? "Most owed" : "Lowest";
  const error = read.error
    ? days != null && !historyAlone.isError
      ? `Could not load the forecast: ${read.error.message}`
      : `Could not load the balance chart: ${(historyAlone.error ?? read.error).message}`
    : null;
  const forecastOn = chart?.forecast != null;
  // The windows the drawn chart covers (the chosen ones once it has drawn).
  // The server answers a window the account's history does not cover as
  // all (#1208): the drawn chart's window is its answer.
  const answered = chart?.history;
  const shownRange = isHistory(answered) ? answered : (shown?.range ?? range);
  const drawKey = shown?.key ?? rangeKey;
  const stale = shown != null && shown.key !== rangeKey;
  // Only the windows the account's history covers, the chosen one pressed
  // at once while it loads.
  const historyOptions = offeredOptions(chart?.ranges);
  const historyValue = stale ? range : shownRange;

  const minimum = marker(chart, "minimum_balance")?.value ?? null;
  const limit = chart?.credit_limit ?? null;
  const view = useMemo(() => {
    if (!chart || chart.first_activity == null) return null;
    const points = chartPoints(chart);
    if (points.length < 2) return null;
    const lowest = chart.tiles.lowest;
    const index = (marker(chart, "lowest") ?? marker(chart, "most_owed"))?.index ?? 0;
    const joinIndex = marker(chart, "today")?.index ?? -1;
    // Every scheduled day (#1442): the chart rings it, rows it under the
    // axis, snaps to it and jumps to it with [ and ].
    const scheduledDays = chart.markers.flatMap((m) => (m.kind === "scheduled" && m.index != null ? [m.index] : []));
    const band: (TrendBand | null)[] | null = points.some((p) => p.band) ? points.map((p) => p.band ?? null) : null;
    const spanDays = dayNumber(points[points.length - 1].date) - dayNumber(points[0].date);
    return { points, joinIndex, ahead: joinIndex >= 0, index, lowest, end: chart.tiles.at_end, scheduledDays, band, spanDays };
  }, [chart]);

  // A brokerage account (#1344): the dashed "Starting value plus money
  // added" from the same read, and at the right edge the gap to it, the
  // server's gain (only while no forecast follows the history).
  const putIn = useMemo<TrendLine[]>(() => {
    const line = (chart?.points ?? []).flatMap((p) => (p.put_in == null ? [] : [{ date: p.date, balance: p.put_in }]));
    return line.length > 1 ? [{ id: "put-in", points: line, color: PUT_IN_COLOR, dash: "5 4" }] : [];
  }, [chart]);
  const putInByDate = useMemo(
    () => new Map((chart?.points ?? []).flatMap((p) => (p.put_in == null ? [] : [[p.date, p] as const]))),
    [chart],
  );
  const accountGain = chart?.tiles.gain ?? null;
  const gap: TrendGap | null = putIn.length > 0 && accountGain != null && !view?.ahead
    ? {
      to: "put-in",
      label: `${formatMoney(accountGain, { currency, places: 0, signDisplay: "always" })} gain`,
      tone: moneySign(accountGain) > 0 ? "positive" : moneySign(accountGain) < 0 ? "negative" : undefined,
    }
    : null;

  const tilesOut = chart?.tiles;
  const change = tilesOut?.change ?? null;
  const changePct = tilesOut?.change_pct ?? null;
  // Good news is green: a balance going up, or what is owed going down.
  const changeGood = change != null && (owed ? moneySign(change) < 0 : moneySign(change) > 0);
  const changeFlat = change == null || moneySign(change) === 0;

  const today = chart?.today ?? null;
  const forecastDays = shown?.forecast;
  const threshold = limit ?? minimum;
  const references: TrendReference[] = threshold != null ? [{
    id: limit != null ? "limit" : "floor",
    value: threshold,
    valueLabel: formatThresholdMoney(threshold, currency),
    label: limit != null ? "Limit" : "Minimum",
    shade: limit == null,
  }] : [];
  const lowest = view?.lowest;
  const beyond = lowest?.below_minimum ?? lowest?.over_limit ?? null;
  const warning = beyond != null;
  const lowDetail = lowest && beyond != null && threshold != null
    ? `${formatDate(lowest.date)} · ${formatNonzeroMoney(beyond, currency)} ${lowest.below_minimum != null ? "below" : "over"} your ${formatThresholdMoney(threshold, currency)} ${lowest.below_minimum != null ? "minimum" : "limit"}`
    : lowest && `${formatDate(lowest.date)}${lowest.forecast ? " · forecast" : ""}`;

  // The figures behind the change chip, all the server's (#1153): the
  // window's first point, today's balance and the change, as owed on a
  // liability's chart. The forecast is not in them.
  const period = HISTORY_PHRASES[shownRange];
  const changeText =
    change != null
      ? `${formatMoney(change, { currency, signDisplay: "always" })}${changePct != null ? ` (${moneySign(changePct) > 0 ? "+" : ""}${trimZeros(changePct)}%)` : ""}`
      : "";
  const opening = tilesOut?.opening ?? null;
  const openingText = opening ? money(opening.value) : "";
  const currentText = tilesOut?.current != null ? money(tilesOut.current) : "";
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

  const label = view && lowest
    ? `${owed ? "Amount owed" : "Balance"} ${period.toLowerCase()}: ${money(view.points[0].balance)} on ${formatDate(view.points[0].date)}` +
      (view.ahead
        ? `, ${money(view.points[view.joinIndex].balance)} today.`
        : ` to ${money(view.points[view.points.length - 1].balance)} on ${formatDate(view.points[view.points.length - 1].date)}.`) +
      ` ${lowLabel} ${money(lowest.value)} on ${lowDetail}.` +
      (view.end ? ` In ${forecastDays} days, ${money(view.end.value)} on ${formatDate(view.end.date)}.` : "") +
      " Use the arrow keys to read each day." +
      (onPickDate ? " Select a day to see it in the register." : "") +
      (view.scheduledDays.length > 0 ? " Press [ and ] to jump between scheduled days, Enter to keep a day's card open." : "")
    : "";
  const percentText = changePct == null ? "" : `${moneySign(changePct) > 0 ? "+" : ""}${trimZeros(changePct)}% · `;
  const tiles = view && lowest && change != null && (
    <div
      className={cn("mt-3 grid gap-3", view.end ? "sm:grid-cols-3" : "sm:grid-cols-2")}
      data-testid="balance-summary-tiles"
    >
      <SummaryTile
        label={`Change, ${period.toLowerCase()}`}
        value={
          <DetailCard focusable card={changeCard}>
            <span data-testid="balance-change">
              <span aria-hidden="true">{formatMoney(change, { currency, signDisplay: "always" })}{owed && " owed"}</span>
              <span className="sr-only">{changeWords}</span>
            </span>
          </DetailCard>
        }
        valueClassName={changeFlat ? "text-muted-foreground" : changeGood ? "text-success" : "text-destructive"}
        detail={`${percentText}the forecast is not counted`}
      />
      <SummaryTile label={lowLabel} value={money(lowest.value)} detail={lowDetail} warning={warning} />
      {view.end && (
        <SummaryTile
          label={`In ${forecastDays} days`}
          value={`${money(view.end.value)}${owed ? " owed" : ""}`}
          detail={`${formatDate(view.end.date)} · forecast`}
        />
      )}
    </div>
  );

  // Selecting a day opens the register there: the day card says so (#1490).
  const pickHint = onPickDate ? <span className="mt-1 text-xs text-muted-foreground">{PICK_HINT}</span> : null;
  const foot = chart?.footnote ?? null;
  const scheduled = foot?.scheduled_count ?? 0;
  const banded = !!foot?.banded;
  const aheadPoints = view ? view.points.filter((p) => p.ahead) : [];

  const chartName = forecastOn ? "Balance and forecast" : "Balance history";
  const pick = usePickable<HTMLDivElement>(
    {
      kind: "chart",
      chart: forecastOn ? "forecast" : "balance_history",
      account_id: account.id,
      range: view ? { start: view.points[0].date, end: view.points[view.points.length - 1].date } : shownRange,
      series: [
        owed ? "amount owed" : "balance",
        ...(forecastOn ? ["forecast"] : []),
        ...(banded ? ["estimated range"] : []),
        ...references.map(({ label }) => label),
      ],
    },
    `Chart · ${chartName} · ${account.name} · ${period}${forecastOn && forecastDays ? ` + ${forecastDays} days` : ""}`,
  );
  return (
    // Clipped sideways only: the day card hangs below the plot (#1143).
    <Card {...pick.props} className="overflow-x-clip p-4 sm:px-6 sm:py-4" role="region" aria-label="Balance">
      <TrendChart
        title={
          <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
            <h2 className="text-sm font-semibold">
              {owed ? "Amount owed" : "Balance"}
              {chart?.method && METHOD_HINTS[chart.method] && (
                <span className="text-xs font-normal text-muted-foreground"> · {METHOD_HINTS[chart.method]}</span>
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
        loading={!shown && !answer.isError}
        error={error}
        empty={chart && !view ? "No balance history yet." : null}
        marks={view ? [{ index: view.index, label: lowLabel, direct: true, above: owed, warning }] : undefined}
        references={references}
        scheduled={view?.ahead ? view.scheduledDays : undefined}
        band={view?.band}
        dashFrom={view?.ahead ? view.joinIndex : undefined}
        nowIndex={view?.ahead ? view.joinIndex : undefined}
        todayLine={!!view?.ahead}
        height={210}
        spanDays={view?.spanDays}
        onPick={onPickDate ? (date) => onPickDate(date, today != null && date > today) : undefined}
        summary={tiles || undefined}
        header={(hovered) => {
          const point = hovered as BalancePoint | null;
          return point && (
            <>
              <span className="text-lg font-semibold">{money(point.balance)}</span>
              <span className="text-sm text-muted-foreground">
                {formatDate(point.date)}
                {point.ahead && `, forecast${point.scheduled > 0 ? `, ${point.scheduled} scheduled` : ""}`}
              </span>
            </>
          );
        }}
        additionalLines={putIn}
        gap={gap}
        dayWords={(point) => {
          // The day card's text for a screen reader (#1442): what the card
          // shows, in the same order.
          const p = point as BalancePoint;
          const invested = !p.ahead ? putInByDate.get(p.date) : undefined;
          if (invested?.put_in != null && invested.gain != null) {
            return `Value ${money(p.balance)}, ${PUT_IN_LABEL} ${money(invested.put_in)}, gain ${formatMoney(invested.gain, { currency, signDisplay: "always" })}.`;
          }
          const events = p.ahead ? (p.events ?? []) : [];
          if (events.length === 0) return null;
          const ranged =
            p.band != null && (compareMoney(p.band.low, p.balance) !== 0 || compareMoney(p.band.high, p.balance) !== 0);
          const listed = events.slice(0, DAY_CARD_EVENTS).map(
            (e) =>
              `${eventName(e)}${eventDetail(e) ? `, ${eventDetail(e)}` : ""} ${eventAmount(e)}${e.overdue ? ", overdue" : ""}`,
          );
          const more = events.length > DAY_CARD_EVENTS ? `, and ${events.length - DAY_CARD_EVENTS} more` : "";
          return (
            `${owed ? "Owed after" : "Balance after"} ${money(p.balance)}.` +
            (ranged && p.band ? ` Could be ${money(p.band.low)} to ${money(p.band.high)}.` : "") +
            ` ${plural(events.length, "scheduled transaction")}: ${listed.join("; ")}${more}.`
          );
        }}
        dayCard={(point) => {
          const p = point as BalancePoint;
          const invested = !p.ahead ? putInByDate.get(p.date) : undefined;
          if (invested?.put_in != null && invested.gain != null) {
            const rows: [string, string][] = [
              ["Value", money(p.balance)],
              [PUT_IN_LABEL, money(invested.put_in)],
              ["Gain", formatMoney(invested.gain, { currency, signDisplay: "always" })],
            ];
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
                {onPickDate && (
                  <tfoot>
                    <tr>
                      <td colSpan={2} className="pt-1 text-muted-foreground">{PICK_HINT}</td>
                    </tr>
                  </tfoot>
                )}
              </table>
            );
          }
          const events = p.ahead ? (p.events ?? []) : [];
          if (events.length === 0) return null;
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
              {events.slice(0, DAY_CARD_EVENTS).map((e, i) => (
                <div key={i} className="flex justify-between gap-3">
                  <span className="min-w-0">
                    <span className="block truncate">{eventName(e)}</span>
                    {eventDetail(e) && (
                      <span className="block truncate text-xs text-muted-foreground">{eventDetail(e)}</span>
                    )}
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
              {events.length > DAY_CARD_EVENTS && (
                <span className="text-xs text-muted-foreground">+{events.length - DAY_CARD_EVENTS} more</span>
              )}
              {pickHint}
            </>
          );
        }}
      />

      {view && putIn.length > 0 && !foot && (
        <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
          <LegendItem color="var(--color-primary)">Value</LegendItem>
          <LegendItem color={PUT_IN_COLOR} dashed hint={PUT_IN_HINT}>{PUT_IN_LABEL}</LegendItem>
        </div>
      )}
      {view && foot && (
        <>
          {chart && chart.alerts.length > 0 && (
            <ul className="mt-2 text-sm font-medium text-warning" data-testid="balance-alerts">
              {chart.alerts.map((a) => (
                <li key={a.kind}>{alertText(a, currency, limit)}</li>
              ))}
            </ul>
          )}
          {/* A cash account's worst case, when its estimates could take it
              under its minimum (or zero) though the expected line stays
              above: a warning line of its own (#1490). */}
          {foot.could_dip && (
            <p className="mt-2 text-sm font-medium text-warning" data-testid="balance-could-dip">
              <Hint text="If estimated amounts come in at the edge of their range." focusable>
                <span className="rounded-sm">
                  Could dip to {money(foot.could_dip.value)} on {formatDate(foot.could_dip.date)}
                </span>
              </Hint>
            </p>
          )}
          {/* The legend (#1490, decision 416): only what the chart draws,
              each key explaining itself on hover and focus. */}
          <div
            role="group"
            aria-label="Chart legend"
            data-testid="balance-legend"
            className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground"
          >
            {putIn.length > 0 ? (
              <>
                <LegendItem color="var(--color-primary)">Value</LegendItem>
                <LegendItem color={PUT_IN_COLOR} dashed hint={PUT_IN_HINT}>{PUT_IN_LABEL}</LegendItem>
              </>
            ) : (
              <LegendItem
                color="var(--color-primary)"
                hint={owed ? "What is owed at the end of each day." : "The balance at the end of each day."}
              >
                {owed ? "Amount owed" : "Balance"}
              </LegendItem>
            )}
            {foot.flat ? (
              <LegendItem color="var(--color-primary)" dashed hint="Nothing is scheduled on this account, so the forecast stays flat.">
                No scheduled transactions
              </LegendItem>
            ) : (
              <LegendItem
                color="var(--color-primary)"
                dashed
                hint={`What your ${plural(scheduled, "scheduled transaction")} do${scheduled === 1 ? "es" : ""} to the ${owed ? "amount owed" : "balance"}.`}
              >
                Forecast · {scheduled} scheduled
              </LegendItem>
            )}
            {banded && (
              <LegendItem color="var(--chart-band)" band hint="Bills with estimated amounts could land anywhere in the band.">
                Estimate range
              </LegendItem>
            )}
            {foot.matches_pending > 0 && (
              <Hint
                text={`${foot.matches_pending === 1 ? "A bill has a bank row" : "Bills have bank rows"} waiting for you to confirm; the forecast already counts ${foot.matches_pending === 1 ? "it" : "them"} as paid.`}
              >
                <Link
                  to={ATTENTION_PAGE}
                  className="inline-flex items-center gap-1.5 font-medium text-warning hover:underline"
                >
                  <span aria-hidden="true" className="inline-block size-1.5 rounded-full bg-warning" />
                  {plural(foot.matches_pending, "match", "matches")} to confirm
                </Link>
              </Hint>
            )}
          </div>
          <details className="mt-1 text-sm">
            <summary className="cursor-pointer text-xs font-medium text-primary">Upcoming and estimate details</summary>
            <div className="max-h-80 space-y-2 overflow-auto">
              {aheadPoints.flatMap((day) =>
                (day.events ?? []).map((event, index) => (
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
                          void read.refetch();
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
    </Card>
  );
}
