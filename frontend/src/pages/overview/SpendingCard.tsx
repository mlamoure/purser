import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api, errorDetail } from "../../lib/api";
import { absMoney, formatMoney, moneySign } from "../../lib/money";
import { Card, ErrorText } from "../../components/ui";
import { StatTile } from "../../components/StatTile";
import { Hint } from "../../components/Tooltip";
import { monthName, monthStart } from "./format";
import { useSettledToday } from "../../lib/clock";

/** How many top-level categories get their own bar. */
const TOP = 5;

type Bar = { key: string; name: string; total: string; share: number | null | undefined };

/** The month-to-date spending card (#826): the total, the largest top-level
 * categories as bars with "Everything else", the budgeted categories against
 * the budget when exactly one is active, and income against spending. Every figure comes from the server:
 * the spending chart read (#1333) and the budget's status. */
export function SpendingCard() {
  const today = useSettledToday();
  const start = today ? monthStart(today) : null;

  // One read (#1333): the bars with their shares, everything else, income
  // and what is left over, all the server's.
  const spending = useQuery({
    queryKey: ["spending", "chart", "overview", start, today],
    queryFn: async () => {
      const { data, error } = await api.GET("/charts/spending", {
        params: { query: { start: start!, end: today!, limit: TOP } },
      });
      if (error) throw new Error(errorDetail(error));
      return data!;
    },
    enabled: today != null,
  });
  const budgets = useQuery({
    queryKey: ["budgets", "overview"],
    queryFn: async () => {
      const { data, error } = await api.GET("/budgets", { params: { query: {} } });
      if (error) throw new Error(errorDetail(error));
      return data ?? [];
    },
  });
  const active = (budgets.data ?? []).filter((b) => b.is_active);
  // With several active budgets no one of them is "the" budget.
  const budgetId = active.length === 1 ? active[0].id : null;
  const status = useQuery({
    queryKey: ["budget-status", budgetId, "overview"],
    queryFn: async () => {
      const { data, error } = await api.GET("/budgets/{budget_id}/status", {
        params: { path: { budget_id: budgetId! }, query: {} },
      });
      if (error) throw new Error(errorDetail(error));
      return data!;
    },
    enabled: budgetId != null,
  });

  const data = spending.data;
  const total = data?.total ?? null;
  const bars: Bar[] = (data?.bars ?? []).map((g) => ({ key: g.key, name: g.name, total: g.total, share: g.share_pct }));
  if (data?.everything_else) {
    bars.push({ key: "__rest", name: "Everything else", total: data.everything_else.total, share: data.everything_else.share_pct });
  }

  const received = data?.tiles.income ?? null;
  const leftOver = data?.tiles.left_over ?? null;

  const expense = status.data?.totals.expense;
  const variance = expense?.variance ?? null; // budget - actual: negative is over

  return (
    <Card role="region" aria-label="Spending this month" className="flex flex-col gap-4">
      <div className="flex items-baseline justify-between gap-2">
        <h2 className="text-base font-semibold">{today ? `Spending in ${monthName(today)}` : "Spending this month"}</h2>
        <Link to="/spending" className="text-sm font-medium text-primary hover:underline">
          Spending report
        </Link>
      </div>

      {spending.error && <ErrorText>{`Could not load spending: ${spending.error.message}`}</ErrorText>}
      {spending.isLoading && (
        <p role="status" className="text-sm text-muted-foreground">
          Loading spending…
        </p>
      )}

      {data && (
        <div className="flex flex-col gap-1">
          <span className="text-2xl font-semibold tracking-tight">{formatMoney(total)}</span>
          {/* The headline is every category; the budget line compares only
              the budgeted ones (the status route's expense totals), so its
              three figures subtract. */}
          {expense && variance != null && (
            <p className="text-sm text-muted-foreground" data-testid="budget-line">
              Budget: {formatMoney(expense.actual)} of {formatMoney(expense.budget)},{" "}
              {moneySign(variance) < 0 ? (
                <span className="text-destructive">{formatMoney(absMoney(variance))} over</span>
              ) : (
                <>{formatMoney(variance)} left</>
              )}
            </p>
          )}
        </div>
      )}
      {status.error && <ErrorText>{`Could not load the budget: ${status.error.message}`}</ErrorText>}

      {data && bars.length === 0 && (
        <p className="text-sm text-muted-foreground">No spending yet this month.</p>
      )}
      {bars.length > 0 && (
        <ul className="flex flex-col gap-3.5" aria-label="Largest categories">
          {bars.map((bar) => {
            const share = bar.share ?? 0;
            const width = moneySign(bar.total) > 0 ? Math.min(100, Math.max(share, 1)) : 0;
            const rest = bar.key === "__rest";
            const amount = formatMoney(bar.total);
            const row = (
              <>
                <div className="flex justify-between gap-2 text-sm">
                  <span className={rest ? "text-muted-foreground" : "font-medium group-hover:underline group-focus-visible:underline"}>
                    {bar.name}
                  </span>
                  <span className="font-semibold">{amount}</span>
                </div>
                <div className="h-2 overflow-hidden rounded-full bg-muted" aria-hidden="true">
                  <div
                    className={rest ? "h-full rounded-full bg-muted-foreground/40" : "h-full rounded-full bg-primary"}
                    style={{ width: `${width}%` }}
                  />
                </div>
              </>
            );
            return (
              <li key={bar.key}>
                {rest ? (
                  <div className="flex flex-col gap-1.5">{row}</div>
                ) : (
                  <Hint text="Open Spending" announced>
                    <Link
                      to={{ pathname: "/spending", search: new URLSearchParams({ chart: bar.key }).toString() }}
                      aria-label={`${bar.name}, ${amount}. Open Spending`}
                      className="group flex flex-col gap-1.5 rounded-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    >
                      {row}
                    </Link>
                  </Hint>
                )}
              </li>
            );
          })}
        </ul>
      )}

      <div className="mt-auto flex flex-wrap gap-x-8 gap-y-3 border-t border-border pt-4">
        <StatTile label="Income" value={received != null ? formatMoney(received) : "—"} />
        <StatTile label="Spending" value={formatMoney(total)} />
        <StatTile
          label="Left over"
          value={leftOver != null ? formatMoney(leftOver, { signDisplay: "always" }) : "—"}
          tone={leftOver == null ? "default" : moneySign(leftOver) < 0 ? "negative" : moneySign(leftOver) > 0 ? "positive" : "default"}
        />
      </div>
      {budgets.error && <ErrorText>{`Could not load budgets: ${budgets.error.message}`}</ErrorText>}
    </Card>
  );
}
