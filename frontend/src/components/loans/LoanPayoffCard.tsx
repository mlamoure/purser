import { useId, useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import type { ComparisonRow, LoanPoint, PayoffCurve, PayoffOut, WhatIfQuery } from "../../lib/loanTypes";
import { loanPayoffQuery } from "../../lib/loanQueries";
import { formatDate } from "../../lib/dates";
import { formatMoney, moneySign, sumMoney } from "../../lib/money";
import { useDebouncedValue } from "../../lib/useDebouncedValue";
import { TrendChart, type TrendLine } from "../TrendChart";
import { Button, Card, ErrorText, Input } from "../ui";
import { payoffMonth } from "./loanDisplay";

export type WhatIfInputs = { extra: string; once_amount: string; once_on: string; recast: boolean; rate: string };

export const EMPTY_WHAT_IF: WhatIfInputs = { extra: "", once_amount: "", once_on: "", recast: false, rate: "" };

function whatIfQuery(inputs: WhatIfInputs, adjustable: boolean): WhatIfQuery | null {
  const extra = inputs.extra.trim();
  const once = inputs.once_amount.trim() && inputs.once_on;
  const rate = adjustable ? inputs.rate.trim() : "";
  if (!extra && !once && !rate) return null;
  return {
    ...(extra && { extra }),
    ...(once && { once_amount: inputs.once_amount.trim(), once_on: inputs.once_on, recast: inputs.recast }),
    ...(rate && { rate }),
  };
}

const STYLE = {
  history: { label: "Recorded", dash: undefined },
  scheduled: { label: "Your schedule", dash: "11 4" },
  required: { label: "Required payments", dash: "6 4" },
  what_if: { label: "What-if", dash: "4 3 1 3" },
  original: { label: "Original schedule", dash: "1 4" },
};
type Series = keyof typeof STYLE;

const chartPoints = (points: LoanPoint[]) => points.map(({ date, balance_owed }) => ({ date, balance: balance_owed }));

function stroke(id: Series, interest = false) {
  const color = interest ? "--color-loan-scenario" : "--color-primary";
  return `oklch(from var(${color}) var(--payoff-${id}-lightness) c h)`;
}

function curveLines(id: Exclude<Series, "history">, curve: PayoffCurve): TrendLine[] {
  const endsAtPayoff = curve.points.length > 1 && curve.points.at(-1)?.date === curve.projected_payoff_on;
  const style = {
    dash: STYLE[id].dash,
    endDot: endsAtPayoff && id !== "original",
    redraw: id === "what_if",
    stepped: true,
  };
  return [
    { id, ...style, points: chartPoints(curve.points), color: stroke(id) },
    { ...interestLine(id, curve.points), ...style },
  ];
}

function interestLine(id: Series, points: LoanPoint[]): TrendLine {
  return {
    id: `${id}-interest`,
    color: stroke(id, true),
    points: points.map(({ date, cumulative_interest }) => ({ date, balance: cumulative_interest })),
  };
}

function valueOn(curve: PayoffCurve, date: string, paid: string): LoanPoint | undefined {
  if (curve.projected_payoff_on && date > curve.projected_payoff_on) {
    // A payoff on Today has only the opening sample. Later dates still
    // show the scenario's completed balance and interest.
    const closing = curve.points.length > 1 ? curve.points.at(-1) : undefined;
    return closing ?? {
      date,
      balance_owed: "0",
      cumulative_interest: sumMoney([paid, curve.interest_still_to_pay]),
    };
  }
  if (date > (curve.points.at(-1)?.date ?? "")) return;
  for (let index = curve.points.length - 1; index >= 0; index--) {
    if (curve.points[index].date <= date) return curve.points[index];
  }
}

function duration(count: number, compact: boolean) {
  const absolute = Math.abs(count);
  const y = Math.floor(absolute / 12);
  const m = absolute % 12;
  return [
    y ? `${y} ${compact ? "yr" : y === 1 ? "year" : "years"}` : "",
    m ? `${m} ${compact ? "mo" : m === 1 ? "month" : "months"}` : "",
  ].filter(Boolean).join(" ");
}

function payoffDifference(months: number | null, compact: boolean) {
  if (months == null) return "";
  if (months === 0) return "same payoff month";
  return `${duration(months, compact)} ${months > 0 ? "sooner" : "later"}`;
}

function interestDifference(interest: string | null, currency: string) {
  if (interest == null) return "";
  const sign = moneySign(interest);
  if (sign === 0) return "same interest";
  return `${formatMoney(interest, { currency, signDisplay: "never" })} ${sign > 0 ? "less" : "more"}`;
}

function scenarioSummary(scenario: PayoffOut) {
  if (!scenario.what_if) return null;
  const months = scenario.what_if.months_sooner;
  const interest = scenario.what_if.interest_less;
  const interestText = interestDifference(interest, scenario.currency);
  const sameInterest = interest != null && moneySign(interest) === 0;
  if (months == null) {
    if (sameInterest) return "The what-if has the same interest as your schedule.";
    if (interestText) return `The what-if has ${interestText} interest than your schedule.`;
    const result = (day: string | null) => day ? `projects payoff in ${payoffMonth(day)}` : "has no projected payoff";
    return `The what-if ${result(scenario.curves.what_if?.projected_payoff_on ?? null)}. Your schedule ${result(scenario.projected_payoff_on)}.`;
  }
  const payoffText = months === 0
    ? "The what-if has the same payoff month as your schedule"
    : `The what-if is ${payoffDifference(months, false)} than your schedule`;
  return payoffText + (interestText
    ? ` and ${sameInterest ? "the same interest" : `${interestText} interest`}.`
    : ".");
}

export function useLoanWhatIf(
  payoff: PayoffOut | null | undefined,
  baselineRevision: number | null,
  baselineError: boolean,
  inputs: WhatIfInputs,
) {
  const adjustable = payoff?.rate_type === "adjustable";
  const debouncedInputs = useDebouncedValue(inputs, 250);
  const requested = whatIfQuery(inputs, adjustable);
  const debounced = whatIfQuery(debouncedInputs, adjustable);
  // Pair the displayed result with the visible inputs even during the debounce.
  const query = payoff && baselineRevision != null && requested &&
    JSON.stringify(debounced) === JSON.stringify(requested) ? requested : null;
  // A balance or schedule write invalidates both reads. Tie the scenario
  // to the newly settled baseline so an earlier result cannot return.
  const scenario = useQuery({
    ...loanPayoffQuery(payoff?.account_id ?? "", payoff?.as_of ?? "", query ?? undefined, query ? baselineRevision : null),
    enabled: query != null,
    retry: false,
  });
  const data = query && scenario.isSuccess && !scenario.isFetching ? scenario.data : null;
  return {
    data,
    revision: data ? scenario.dataUpdatedAt : undefined,
    updating: requested != null && !baselineError && (query == null || scenario.isFetching),
    error: query ? scenario.error?.message : null,
  };
}

export function LoanPayoffCard({
  payoff,
  whatIf,
  inputs,
  onInputsChange,
  onPickMonth,
}: {
  payoff: PayoffOut;
  whatIf: ReturnType<typeof useLoanWhatIf>;
  inputs: WhatIfInputs;
  onInputsChange: (next: WhatIfInputs) => void;
  onPickMonth: (day: string) => void;
}) {
  const summaryId = useId();
  const adjustable = payoff.rate_type === "adjustable";
  const hasInputs = inputs !== EMPTY_WHAT_IF;
  const { required, scheduled, original, what_if: whatIfCurve } = payoff.curves;
  const whatIfRow = payoff.comparison.find((row) => row.kind === "what_if");
  const history = useMemo(() => chartPoints(payoff.history), [payoff.history]);
  const lines = useMemo(() => [
    ...curveLines("original", original),
    ...curveLines("scheduled", scheduled),
    ...curveLines("required", required),
    ...(whatIfCurve ? curveLines("what_if", whatIfCurve) : []),
    interestLine("history", payoff.history),
  ], [original, required, scheduled, whatIfCurve, payoff.history]);
  const chartKeys: Series[] = [
    "history",
    "scheduled",
    "required",
    ...(whatIfCurve ? ["what_if"] as const : []),
    "original",
  ];
  const comparisonSummary = scenarioSummary(payoff);

  const money = (amount: string | null) => formatMoney(amount, { currency: payoff.currency });
  // Up to today: what was recorded against what the original schedule would
  // have been (decision 350); after it, every projection.
  const hoverRows = (date: string) => (date <= payoff.as_of ? ["history", "original"] as Series[] : chartKeys.slice(1)).map((id) => {
    const curve = id === "history" ? null : payoff.curves[id];
    // The original schedule's interest counts from the loan's start, not from today.
    const paid = id === "original" ? "0" : payoff.interest_paid_to_date;
    const point = id === "history" ? payoff.history.find((p) => p.date === date)
      : curve ? valueOn(curve, date, paid) : undefined;
    return {
      label: STYLE[id].label,
      balance: money(point?.balance_owed ?? null),
      interest: money(point?.cumulative_interest ?? null),
    };
  });
  const datedBalance = `From the balance on ${formatDate(payoff.as_of)} (${money(payoff.balance_owed)}).`;
  const setInput = <K extends keyof WhatIfInputs>(key: K, value: WhatIfInputs[K]) => onInputsChange({ ...inputs, [key]: value });
  const canRecast = Boolean(inputs.once_amount.trim() && inputs.once_on);

  return (
    <Card role="region" aria-label="Payoff" className="space-y-4">
      <div>
        <h2 className="text-base font-semibold">Payoff</h2>
        <p className="mt-1 text-sm text-muted-foreground">{datedBalance} Past months open in the register.</p>
        {payoff.assumes_no_draws && <p className="text-sm text-muted-foreground">Projected payoff assumes no new draws.</p>}
      </div>
      <TrendChart
        points={history}
        additionalLines={lines}
        additionalDrawKey={whatIf.revision}
        lineColor={stroke("history")}
        fill={false}
        currency={payoff.currency}
        label="Loan payoff and balance history. Use the arrow keys to read balances and interest, and Enter to open a past month."
        drawKey={payoff.account_id}
        todayLine
        height={288}
        valueSteps
        header={(point) => point && (
          <span className="text-xs text-muted-foreground">
            {formatDate(point.date)}
            <span className="sr-only">
              {hoverRows(point.date).map((row) => ` ${row.label}, balance ${row.balance}, interest ${row.interest}.`).join("")}
            </span>
          </span>
        )}
        dayCard={(point) => (
          <table className="w-full text-xs tabular-nums" aria-label={formatDate(point.date)}>
            <caption className="mb-1 text-left font-semibold">{formatDate(point.date)}</caption>
            <thead className="text-muted-foreground">
              <tr>
                <td />
                <th scope="col" className="pl-2 text-right font-medium">Balance</th>
                <th scope="col" className="pl-2 text-right font-medium">Interest</th>
              </tr>
            </thead>
            <tbody>
              {hoverRows(point.date).map((row) => (
                <tr key={row.label}>
                  <th scope="row" className="py-0.5 text-left font-medium">{row.label}</th>
                  <td className="whitespace-nowrap pl-2 text-right">{row.balance}</td>
                  <td className="whitespace-nowrap pl-2 text-right">{row.interest}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        onPick={(date) => {
          if (date < payoff.as_of) onPickMonth(date);
        }}
      />
      <div aria-label="Chart legend" role="group" className="space-y-2 text-xs text-muted-foreground">
        <PayoffLegend label="Balance" series={chartKeys} />
        <PayoffLegend label="Interest" series={chartKeys} interest />
      </div>
      <PayoffComparison payoff={payoff} whatIfRow={whatIfRow} whatIfCurve={whatIfCurve} onceAmount={payoff.what_if?.once_amount} />
      <section aria-labelledby={summaryId} className="space-y-3 rounded-lg bg-loan-scenario/10 p-3 sm:p-4">
        <h3 id={summaryId} className="text-sm font-semibold text-loan-scenario">What-if, on top of your schedule</h3>
        <div className="grid grid-cols-2 gap-3 sm:flex sm:flex-wrap sm:items-end">
          <label className="grid min-w-0 gap-1 text-xs text-muted-foreground sm:w-36">
            Extra each payment
            <Input value={inputs.extra} inputMode="decimal" onChange={(e) => setInput("extra", e.target.value)} />
          </label>
          <label className="grid min-w-0 gap-1 text-xs text-muted-foreground sm:w-36">
            One-time payment
            <Input value={inputs.once_amount} inputMode="decimal" onChange={(e) => setInput("once_amount", e.target.value)} />
          </label>
          <label className="grid min-w-0 grid-cols-1 gap-1 text-xs text-muted-foreground sm:w-40">
            On
            <Input className="loan-date min-w-0 px-2" type="date" aria-label="On" value={inputs.once_on} onChange={(e) => setInput("once_on", e.target.value)} />
          </label>
          {adjustable && (
            <label className="grid min-w-0 gap-1 text-xs text-muted-foreground sm:w-40">
              Rate from next change (%)
              <Input value={inputs.rate} inputMode="decimal" onChange={(e) => setInput("rate", e.target.value)} />
            </label>
          )}
          <label className="col-span-2 flex items-start gap-2 text-sm sm:mb-2">
            <input
              type="checkbox"
              className="mt-0.5 shrink-0"
              checked={canRecast && inputs.recast}
              disabled={!canRecast}
              onChange={(e) => setInput("recast", e.target.checked)}
            />
            Recast after it (lower the required payment, keep the end date)
          </label>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div aria-live="polite" className="text-sm text-loan-scenario">
            {comparisonSummary && <p>{comparisonSummary}</p>}
            {whatIf.updating && <p>Updating what-if…</p>}
            <ErrorText>{whatIf.error}</ErrorText>
          </div>
          <Button type="button" size="sm" variant="outline" className="ml-auto" disabled={!hasInputs} onClick={() => onInputsChange(EMPTY_WHAT_IF)}>
            Clear
          </Button>
        </div>
        <p className="text-xs text-muted-foreground">
          Change your payments under <Link to="/schedules" className="font-medium text-loan-scenario underline">Bills &amp; income</Link>.
        </p>
      </section>
    </Card>
  );
}

function PayoffLegend({ label, series, interest = false }: {
  label: string;
  series: Series[];
  interest?: boolean;
}) {
  return (
    <div className="flex flex-wrap items-start gap-x-3 gap-y-1">
      <span className="w-12 font-medium text-foreground">{label}</span>
      <ul aria-label={`${label} lines`} className="flex min-w-0 flex-1 flex-wrap gap-x-3 gap-y-1">
        {series.map((id) => (
          <li key={id} className="flex items-center gap-1.5">
            <svg aria-hidden="true" width="23" height="8">
              <line x1={1} x2={22} y1={4} y2={4} stroke={stroke(id, interest)} strokeWidth={2} strokeDasharray={STYLE[id].dash} />
            </svg>
            {STYLE[id].label}
          </li>
        ))}
      </ul>
    </div>
  );
}

function PayoffComparison({
  payoff,
  whatIfRow,
  whatIfCurve,
  onceAmount,
}: {
  payoff: PayoffOut;
  whatIfRow?: ComparisonRow;
  whatIfCurve?: PayoffCurve | null;
  onceAmount?: string | null;
}) {
  const rows = payoff.comparison.filter((row) => row.kind !== "what_if" && (row.kind !== "scheduled" || payoff.has_payment_schedule));
  const currency = payoff.currency;
  const money = (amount: string | null) => formatMoney(amount, { currency });
  const perMonth = payoff.payment_frequency === "monthly" &&
    (!payoff.has_payment_schedule || payoff.scheduled_cadence?.toLowerCase() === "monthly");
  return (
    <div role="region" aria-label="Payoff comparison" tabIndex={0} className="overflow-x-auto rounded focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
      <table className="w-full min-w-[40rem] text-sm tabular-nums">
        <thead className="text-xs text-muted-foreground">
          <tr className="border-b border-border">
            <th scope="col" className="py-2 pr-2 text-left font-medium">From today</th>
            <th scope="col" className="px-2 py-2 text-right font-medium">Paid per {perMonth ? "month" : "period"}</th>
            <th scope="col" className="px-2 py-2 text-right font-medium">Projected payoff</th>
            <th scope="col" className="px-2 py-2 text-right font-medium">Interest still to pay</th>
            <th scope="col" className="py-2 pl-2 text-right font-medium">Against required</th>
          </tr>
        </thead>
        <tbody>
          {[...rows, ...(whatIfRow ? [whatIfRow] : [])].map((row) => {
            const curve = row.kind === "what_if" ? whatIfCurve : payoff.curves[row.kind];
            const style = STYLE[row.kind];
            const against = [
              payoffDifference(row.months_sooner ?? null, true),
              interestDifference(row.interest_less ?? null, currency),
            ].filter(Boolean).join(" · ");
            const once = row.kind === "what_if" && onceAmount != null ? `${money(onceAmount)} once` : null;
            const paid = [row.paid_per_period == null ? "" : money(row.paid_per_period), once].filter(Boolean).join(" + ");
            return (
              <tr key={row.kind} className={`border-b border-border ${row.kind === "what_if" ? "text-loan-scenario" : ""}`}>
                <th scope="row" className="py-2 pr-2 text-left align-top font-medium">
                  <span aria-hidden="true" className="mr-2 inline-block size-2 rounded-full" style={{ backgroundColor: stroke(row.kind) }} />
                  {style.label}
                  {row.balance_grows && (
                    <span className="mt-1 block max-w-56 text-xs font-normal text-warning">This payment does not cover the interest; the balance grows.</span>
                  )}
                </th>
                <td className="px-2 py-2 text-right align-top">{paid || "—"}</td>
                <td className="px-2 py-2 text-right align-top">
                  {payoffMonth(row.projected_payoff_on)}
                  {curve?.balloon && (
                    <span className="mt-1 block text-xs text-muted-foreground">
                      Balloon of {money(curve.balloon.amount)} due {formatDate(curve.balloon.date)}
                    </span>
                  )}
                </td>
                <td className="px-2 py-2 text-right align-top">{money(row.interest_still_to_pay)}</td>
                <td className="py-2 pl-2 text-right align-top">{against || "—"}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
