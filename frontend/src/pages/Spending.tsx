import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { PageHeader } from "../components/PageHeader";
import { PostingAccountFilters } from "../components/PostingAccountFilters";
import { QueryState } from "../components/QueryState";
import { StatTile } from "../components/StatTile";
import { Card, CardTitle, ErrorText, Input, Label } from "../components/ui";
import { useSettledToday } from "../lib/clock";
import { formatMoney, moneySign } from "../lib/money";
import { readPostingAccounts, writePostingAccounts } from "../lib/postingAccounts";
import { MonthChart } from "./spending/MonthChart";
import {
  PERIOD_OPTIONS,
  customRange,
  describeRange,
  paramsForMonth,
  previousName,
  resolvePeriod,
  type Period,
  type PeriodKey,
} from "./spending/periods";
import { changeWords, useSpendingChart, useSpendingSummary } from "./spending/summary";
import { WhereItWent, type WhereView } from "./spending/WhereItWent";

/* The address carries the page's state (#828), so a link or a reload opens
 * the same view: `period` (this-month when absent), `start`/`end` for a
 * custom period, `view=payees` for Where it went by payee and `chart=<path>`
 * for the month chart narrowed to one category. */

function PeriodPicker({ period, onChange }: { period: Period; onChange: (next: URLSearchParams) => void }) {
  const [params] = useSearchParams();
  const [from, setFrom] = useState(period.start);
  const [to, setTo] = useState(period.end);
  // The date inputs follow the address (a chosen bar, the back button).
  useEffect(() => {
    setFrom(period.start);
    setTo(period.end);
  }, [period.start, period.end]);

  const choose = (key: PeriodKey) => {
    const next = new URLSearchParams(params);
    next.delete("start");
    next.delete("end");
    if (key === "this-month") next.delete("period");
    else next.set("period", key);
    if (key === "custom") {
      // Custom starts from the dates on screen.
      next.set("start", period.start);
      next.set("end", period.end);
    }
    onChange(next);
  };
  const setDates = (start: string, end: string) => {
    setFrom(start);
    setTo(end);
    if (!customRange(start, end)) return;
    const next = new URLSearchParams(params);
    next.set("period", "custom");
    next.set("start", start);
    next.set("end", end);
    onChange(next);
  };
  const backwards = period.key === "custom" && from && to && from > to;

  return (
    <div className="flex flex-wrap items-end gap-3">
      {period.key === "custom" && (
        <>
          <div className="flex flex-col gap-1">
            <Label htmlFor="spending-from" className="text-xs text-muted-foreground">
              From
            </Label>
            <Input
              id="spending-from"
              type="date"
              value={from}
              max={to || undefined}
              onChange={(e) => setDates(e.target.value, to)}
              className="h-8 w-auto"
            />
          </div>
          <div className="flex flex-col gap-1">
            <Label htmlFor="spending-to" className="text-xs text-muted-foreground">
              To
            </Label>
            <Input
              id="spending-to"
              type="date"
              value={to}
              min={from || undefined}
              onChange={(e) => setDates(from, e.target.value)}
              className="h-8 w-auto"
            />
          </div>
        </>
      )}
      <select
        aria-label="Period"
        value={period.key}
        onChange={(e) => choose(e.target.value as PeriodKey)}
        className="h-8 rounded-md border border-border bg-card px-2 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        {PERIOD_OPTIONS.map((o) => (
          <option key={o.value} value={o.value}>
            {o.label}
          </option>
        ))}
      </select>
      {backwards && (
        <div className="basis-full text-right">
          <ErrorText>The first day is after the last day.</ErrorText>
        </div>
      )}
    </div>
  );
}

// The tiles' figures are the board's large ones; StatTile's own figure is the
// small Overview size, so its second line is enlarged here.
const TILE = "[&>span:first-child]:text-sm [&>span:nth-child(2)]:text-2xl [&>span:nth-child(2)]:tracking-tight [&>span:last-child]:text-sm";

/** Income, Spending and Left over for the period, each with the change from
 * the period before (#828): the spending chart read's tiles (#1333). */
function Tiles({ period, before }: { period: Period; before: string }) {
  const chart = useSpendingChart(period, period.previous);
  if (chart.error) return <QueryState query={chart} what="income and spending" />;
  if (!chart.data) {
    return (
      <p role="status" className="text-sm text-muted-foreground">
        Loading income and spending…
      </p>
    );
  }
  const { spending: spent, income: received, left_over: left, left_over_pct: leftShare, previous } = chart.data.tiles;
  const leftSign = moneySign(left);
  const change = (diff: string | undefined) => (diff != null ? changeWords(diff, before) : null);
  // Balance adjustments (decision 182) correct a balance: never spending, so
  // the server leaves them out of every total and names them on their own.
  const adjustments = chart.data.balance_adjustments;
  return (
    <div className="space-y-2">
      <div className="grid gap-5 sm:grid-cols-3">
        <Card className="py-4 sm:py-5">
          <section aria-label="Income">
            <StatTile
              className={TILE}
              label="Income"
              value={formatMoney(received)}
              hint={change(previous?.income_change) ?? undefined}
            />
          </section>
        </Card>
        <Card className="py-4 sm:py-5">
          <section aria-label="Spending">
            <StatTile
              className={TILE}
              label="Spending"
              value={formatMoney(spent)}
              hint={change(previous?.spending_change) ?? undefined}
            />
          </section>
        </Card>
        <Card className="py-4 sm:py-5">
          <section aria-label="Left over">
            <StatTile
              className={TILE}
              label="Left over"
              value={formatMoney(left, { signDisplay: "always" })}
              tone={leftSign > 0 ? "positive" : leftSign < 0 ? "negative" : "default"}
              hint={[leftShare != null ? `${leftShare}% of income` : null, change(previous?.left_over_change)]
                .filter(Boolean)
                .join(" · ")}
            />
          </section>
        </Card>
      </div>
      {adjustments && adjustments.transaction_count > 0 && (
        <p className="text-sm text-muted-foreground" data-testid="balance-adjustments">
          Balance adjustments, not counted as spending: {formatMoney(adjustments.total)} (
          {adjustments.transaction_count} {adjustments.transaction_count === 1 ? "transaction" : "transactions"})
        </p>
      )}
    </div>
  );
}

/** Spending (#828): income against spending, month by month, and where the
 * money went by category or payee, for a period kept in the address. Every
 * figure comes from the server: the spending chart read (#1333) for the
 * tiles and Where it went by category, GET /spending/summary for the rest. */
export default function Spending() {
  const [params, setParams] = useSearchParams();
  // The periods are ledger days: wait for GET /clock rather than ask for the
  // browser's month first (a failed clock falls back to the browser's day).
  const today = useSettledToday();
  const view: WhereView = params.get("view") === "payees" ? "payees" : "categories";
  const chartCategory = params.get("chart") ?? "";
  // Is there any categorized spending at all? A new instance gets one plain
  // empty state instead of a page of zeros.
  const anything = useSpendingSummary({ group_by: "category", rollup: true, limit: 1 });
  if (today === null) {
    return (
      <p role="status" className="text-sm text-muted-foreground">
        Loading…
      </p>
    );
  }
  const period = resolvePeriod(params, today);
  const before = previousName(period.previous, today);

  const update = (change: (next: URLSearchParams) => void) => {
    const next = new URLSearchParams(params);
    change(next);
    setParams(next);
  };

  const header = (
    <PageHeader
      title="Spending"
      subtitle={describeRange(period)}
      actions={
        <>
          <PostingAccountFilters
            filters={readPostingAccounts(params)}
            onChange={(filters) => update((next) => writePostingAccounts(next, filters))}
          />
          <PeriodPicker period={period} onChange={setParams} />
        </>
      }
    />
  );

  if (anything.data && anything.data.group_count === 0) {
    return (
      <div className="space-y-6">
        {header}
        <Card className="max-w-xl">
          <CardTitle>No categorized spending yet</CardTitle>
          <p className="text-sm text-muted-foreground">
            This page adds up transactions by category. Once spending has categories, it shows where the money
            went, month by month. Categorize transactions in{" "}
            <Link to="/transactions" className="font-medium text-primary hover:underline">
              Transactions
            </Link>{" "}
            or with{" "}
            <Link to="/settings/rules" className="font-medium text-primary hover:underline">
              rules
            </Link>
            .
          </p>
        </Card>
      </div>
    );
  }

  return (
    <div className="space-y-5">
      {header}
      {anything.error && <QueryState query={anything} what="spending" />}
      <Tiles period={period} before={before} />
      <MonthChart
        period={period}
        category={chartCategory}
        onCategory={(path) => update((next) => (path ? next.set("chart", path) : next.delete("chart")))}
        onMonth={(month) => setParams(paramsForMonth(month, today, params))}
      />
      <WhereItWent
        view={view}
        onView={(v) => update((next) => (v === "payees" ? next.set("view", v) : next.delete("view")))}
        range={period}
        previous={period.previous}
        previousName={before}
      />
    </div>
  );
}
