import { usePickable } from "../../agent-ui/Pickable";
import { useId } from "react";
import { QueryState } from "../../components/QueryState";
import { Card } from "../../components/ui";
import { compareMoney, formatMoney, moneySign, percentOf } from "../../lib/money";
import { cn } from "../../lib/utils";
import { chartMonths, longMonth, monthLabel, monthOf, monthRange, type DayRange } from "./periods";
import { EXPENSES, useFilteredSpendingSummary } from "./summary";

/** Month by month (#828): a bar per month for the twelve months ending with
 * the period (every month of a longer one), the period's months marked.
 * Each bar is a button that opens its month; the amount shows on hover and
 * focus, and a visually hidden table carries the same numbers. A category
 * picker narrows the bars to one top-level category. */
export function MonthChart({
  period,
  category,
  onCategory,
  onMonth,
}: {
  period: DayRange;
  /** The top-level category path the bars show, or "" for all spending. */
  category: string;
  onCategory: (path: string) => void;
  onMonth: (month: string) => void;
}) {
  const months = chartMonths(period);
  const span = { start: monthRange(months[0]).start, end: period.end };
  const series = useFilteredSpendingSummary({
    group_by: "month",
    start: span.start,
    end: span.end,
    category: category || EXPENSES,
    limit: months.length,
  });
  // The picker offers the categories with spending in the chart's months.
  const categories = useFilteredSpendingSummary({
    group_by: "category",
    rollup: true,
    start: span.start,
    end: span.end,
    limit: 200,
  });
  const selectId = useId();
  const options = categories.data?.groups ?? [];
  const chosenName = options.find((g) => g.key === category)?.name;
  const what = chosenName ?? "Spending";
  const first = monthOf(period.start);
  const last = monthOf(period.end);

  const chart = usePickable<HTMLDivElement>(
    { kind: "chart", chart: "spending", ...(category ? { category } : {}), range: span, series: [what] },
    `Chart · ${what} by month · ${longMonth(months[0])} to ${longMonth(months[months.length - 1])}`,
  );
  return (
    <Card {...chart.props} className="space-y-4">
      <section aria-labelledby={`${selectId}-title`} className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
            <h2 id={`${selectId}-title`} className="text-base font-semibold">
              Month by month
            </h2>
          </div>
          <select
            id={selectId}
            aria-label="Category shown in the chart"
            value={category}
            onChange={(e) => onCategory(e.target.value)}
            className="h-8 rounded-md border border-border bg-card px-2 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <option value="">All spending</option>
            {/* A category in the address that has no spending in these months
                still shows as chosen. */}
            {category && !chosenName && <option value={category}>{category}</option>}
            {options.map((g) => (
              <option key={g.key} value={g.key}>
                {g.name}
              </option>
            ))}
          </select>
        </div>
        <QueryState query={series} what="spending by month">
          {(data) => {
            const byMonth = new Map(data.groups.map((g) => [g.key, g.total]));
            const totals = months.map((month) => ({ month, total: byMonth.get(month) ?? "0" }));
            const max = totals.reduce((m, t) => (compareMoney(t.total, m) > 0 ? t.total : m), "0");
            if (moneySign(max) <= 0) {
              return (
                <p className="text-sm text-muted-foreground">
                  {chosenName ? `No ${chosenName} spending in these months.` : "No spending in these months."}
                </p>
              );
            }
            const dense = months.length > 24;
            return (
              <>
                <div
                  role="group"
                  aria-label={`${what} by month, ${longMonth(months[0])} to ${longMonth(months[months.length - 1])}`}
                  className="flex h-40 items-end gap-1 border-b border-border sm:gap-2"
                >
                  {totals.map(({ month, total }) => {
                    const height = moneySign(total) > 0 ? Math.min(100, percentOf(total, max) ?? 0) : 0;
                    const chosen = month >= first && month <= last;
                    const amount = formatMoney(total);
                    return (
                      <button
                        key={month}
                        type="button"
                        onClick={() => onMonth(month)}
                        aria-label={`${longMonth(month)}: ${amount}`}
                        aria-current={chosen ? "true" : undefined}
                        className="group relative flex h-full min-w-0 flex-1 items-end rounded-t-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                      >
                        <span
                          aria-hidden="true"
                          className="pointer-events-none absolute bottom-full left-1/2 z-10 mb-1 hidden -translate-x-1/2 whitespace-nowrap rounded-md border border-border bg-card px-2 py-1 text-xs font-medium text-foreground shadow-sm group-hover:block group-focus-visible:block"
                        >
                          {monthLabel(month, true)} · {amount}
                          <span className="block font-normal text-muted-foreground">Click to open</span>
                        </span>
                        <span
                          aria-hidden="true"
                          data-testid={`bar-${month}`}
                          style={{ height: `${height}%` }}
                          className={cn(
                            "block w-full rounded-t-md transition-colors",
                            height > 0 && "min-h-0.5",
                            chosen ? "bg-primary" : "bg-primary/35 group-hover:bg-primary/60",
                          )}
                        />
                      </button>
                    );
                  })}
                </div>
                <div aria-hidden="true" className="flex gap-1 text-center text-xs text-muted-foreground sm:gap-2">
                  {months.map((month, i) => {
                    const january = month.endsWith("-01");
                    const label = dense
                      ? january
                        ? month.slice(0, 4)
                        : ""
                      : monthLabel(month, i === 0 || january);
                    const chosen = month >= first && month <= last;
                    return (
                      <span
                        key={month}
                        className={cn("min-w-0 flex-1 truncate", chosen && "font-semibold text-foreground")}
                      >
                        {label}
                      </span>
                    );
                  })}
                </div>
                <table className="sr-only">
                  <caption>{what} by month</caption>
                  <thead>
                    <tr>
                      <th scope="col">Month</th>
                      <th scope="col">{what}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {totals.map(({ month, total }) => (
                      <tr key={month}>
                        <th scope="row">{longMonth(month)}</th>
                        <td>{formatMoney(total)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </>
            );
          }}
        </QueryState>
      </section>
    </Card>
  );
}
