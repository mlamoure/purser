import { usePickable } from "../../agent-ui/Pickable";
import { useId } from "react";
import { QueryState } from "../../components/QueryState";
import { Hint } from "../../components/Tooltip";
import { Card } from "../../components/ui";
import { absMoney, compareMoney, formatNonzeroMoney, moneySign, percentOf, sumMoney } from "../../lib/money";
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
  tagName,
  onCategory,
  onMonth,
}: {
  period: DayRange;
  /** The tag the page is the report of, if it is one's. */
  tagName: string | undefined;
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
    `Chart · ${tagName ? `${tagName} · ` : ""}${what} by month · ${longMonth(months[0])} to ${longMonth(months[months.length - 1])}`,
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
            const min = totals.reduce((m, t) => (compareMoney(t.total, m) < 0 ? t.total : m), "0");
            const extent = sumMoney([max, absMoney(min)]);
            if (moneySign(extent) === 0) {
              return (
                <p className="text-sm text-muted-foreground">
                  {chosenName ? `No ${chosenName} spending in these months.` : "No spending in these months."}
                </p>
              );
            }
            const zero = `${percentOf(max, extent)}%`;
            // Leave room for a visible mark on both sides even if one rounds to 0% of the plot.
            const baseline = moneySign(min) < 0 && moneySign(max) > 0
              ? `clamp(2px, ${zero}, calc(100% - 2px))`
              : zero;
            const dense = months.length > 24;
            return (
              <>
                <div
                  role="group"
                  aria-label={`${what} by month, ${longMonth(months[0])} to ${longMonth(months[months.length - 1])}`}
                  className="relative flex h-40 gap-1 sm:gap-2"
                >
                  <span
                    aria-hidden="true"
                    data-testid="spending-zero-line"
                    style={{ top: baseline }}
                    className="pointer-events-none absolute inset-x-0 z-10 border-t border-border"
                  />
                  {totals.map(({ month, total }) => {
                    const sign = moneySign(total);
                    const height = percentOf(total, extent) ?? 0;
                    const chosen = month >= first && month <= last;
                    const amount = formatNonzeroMoney(total, "USD");
                    return (
                      <Hint key={month} text={`${monthLabel(month, true)} · ${amount} · Click to open`} announced>
                        <button
                          type="button"
                          onClick={() => onMonth(month)}
                          aria-label={`${longMonth(month)}: ${amount}`}
                          aria-current={chosen ? "true" : undefined}
                          className="group relative h-full min-w-0 flex-1 rounded-md focus-visible:z-20 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                        >
                          <span
                            aria-hidden="true"
                            data-testid={`bar-${month}`}
                            style={{
                              top: baseline,
                              height: `${height}%`,
                              maxHeight: sign < 0 ? `calc(100% - ${baseline})` : baseline,
                            }}
                            className={cn(
                              "absolute inset-x-0 transition-colors",
                              sign < 0 ? "rounded-b-md" : "-translate-y-full rounded-t-md",
                              sign !== 0 && "min-h-0.5",
                              chosen ? "bg-primary" : "bg-primary/35 group-hover:bg-primary/60",
                            )}
                          />
                        </button>
                      </Hint>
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
                        <td>{formatNonzeroMoney(total, "USD")}</td>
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
