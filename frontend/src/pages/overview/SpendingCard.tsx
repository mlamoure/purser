import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api, errorDetail } from "../../lib/api";
import { absMoney, formatMoney, moneySign, negateMoney, percentOf, sumMoney } from "../../lib/money";
import { Card, ErrorText } from "../../components/ui";
import { StatTile } from "../../components/StatTile";
import { monthName, monthStart } from "./format";
import { useSettledToday } from "../../lib/clock";

/** How many top-level categories get their own bar. */
const TOP = 5;

type Bar = { key: string; name: string; total: string };

/** The month-to-date spending card (#826): the total, the largest top-level
 * categories as bars with "Everything else", the budgeted categories against
 * the budget when exactly one is active, and income against spending. Every figure comes from the server or
 * is a decimal sum (lib/money). */
export function SpendingCard() {
  const today = useSettledToday();
  const start = today ? monthStart(today) : null;

  const spending = useQuery({
    queryKey: ["spending", "summary", "overview", start, today],
    queryFn: async () => {
      const { data, error } = await api.GET("/spending/summary", {
        params: { query: { group_by: "category", rollup: true, start: start!, end: today!, limit: TOP } },
      });
      if (error) throw new Error(errorDetail(error));
      return data!;
    },
    enabled: today != null,
  });
  const income = useQuery({
    queryKey: ["spending", "summary", "overview-income", start, today],
    queryFn: async () => {
      const { data, error } = await api.GET("/spending/summary", {
        params: { query: { group_by: "category", category: "income", start: start!, end: today!, limit: 1 } },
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
  const total = data?.grand_total ?? null;
  const bars: Bar[] = (data?.groups ?? []).map((g) => ({ key: g.key, name: g.name, total: g.total }));
  if (data && data.group_count > bars.length) {
    const rest = sumMoney([data.grand_total, ...bars.map((b) => negateMoney(b.total))]);
    if (moneySign(rest) !== 0) bars.push({ key: "__rest", name: "Everything else", total: rest });
  }

  const received = income.data ? negateMoney(income.data.grand_total) : null;
  const leftOver = received != null && total != null ? sumMoney([received, negateMoney(total)]) : null;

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
            const share = total ? (percentOf(bar.total, total) ?? 0) : 0;
            const width = moneySign(bar.total) > 0 ? Math.min(100, Math.max(share, 1)) : 0;
            return (
              <li key={bar.key} className="flex flex-col gap-1.5">
                <div className="flex justify-between gap-2 text-sm">
                  <span className={bar.key === "__rest" ? "text-muted-foreground" : "font-medium"}>
                    {bar.name}
                  </span>
                  <span className="font-semibold">{formatMoney(bar.total)}</span>
                </div>
                <div className="h-2 overflow-hidden rounded-full bg-muted" aria-hidden="true">
                  <div
                    className={bar.key === "__rest" ? "h-full rounded-full bg-muted-foreground/40" : "h-full rounded-full bg-primary"}
                    style={{ width: `${width}%` }}
                  />
                </div>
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
      {income.error && <ErrorText>{`Could not load income: ${income.error.message}`}</ErrorText>}
      {budgets.error && <ErrorText>{`Could not load budgets: ${budgets.error.message}`}</ErrorText>}
    </Card>
  );
}
