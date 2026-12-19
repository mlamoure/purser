import { useQuery } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import type { components, operations } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { absMoney, formatMoney, negateMoney, percentOf, sumMoney } from "../../lib/money";
import { postingAccountsQuery, readPostingAccounts, writePostingAccounts } from "../../lib/postingAccounts";
import type { DayRange } from "./periods";

export type SpendingSummary = components["schemas"]["SpendingSummaryOut"];
export type SpendingGroup = components["schemas"]["SpendingGroupOut"];
export type SpendingChart = components["schemas"]["SpendingChartOut"];

/** Every top-level category: far more than a ledger has (the route's cap). */
const SPENDING_CHART_LIMIT = 200;
type SummaryQuery = NonNullable<operations["spending_summary_spending_summary_get"]["parameters"]["query"]>;

/** Where every expense category lives (the spending total's subtree). */
export const EXPENSES = "expenses";

/** GET /spending/summary (#819): every number on the page comes from it. */
export function useSpendingSummary(query: SummaryQuery, enabled = true) {
  return useQuery({
    queryKey: ["spending-summary", query],
    queryFn: async () => {
      const { data, error } = await api.GET("/spending/summary", { params: { query } });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
    enabled,
  });
}

/** The spending chart read (#1333) for a period and the one before it:
 * the Income, Spending and Left over tiles and Where it went by category
 * read the same answer. */
export function useSpendingChart(range: DayRange, previous: DayRange) {
  const [params] = useSearchParams();
  const query = {
    start: range.start,
    end: range.end,
    previous_start: previous.start,
    previous_end: previous.end,
    limit: SPENDING_CHART_LIMIT,
    ...postingAccountsQuery(readPostingAccounts(params)),
  };
  return useQuery({
    queryKey: ["spending", "chart", query],
    queryFn: async () => {
      const { data, error } = await api.GET("/charts/spending", { params: { query } });
      if (error) throw new Error(errorDetail(error));
      return data as SpendingChart;
    },
  });
}

/** All figures on the Spending page share the account filters in the address. */
export function useFilteredSpendingSummary(query: SummaryQuery) {
  const [params] = useSearchParams();
  return useSpendingSummary({ ...query, ...postingAccountsQuery(readPostingAccounts(params)) });
}

/** The difference `current - previous`, exactly (two server totals). */
export const moneyDifference = (current: string, previous: string) =>
  sumMoney([current, negateMoney(previous)]);

/** "$46.30 more than October", "$18.20 less than October", "the same as
 * October": a change from the period before (the server's), its sign in
 * the words. */
export function changeWords(diff: string, previousName: string): string {
  const amount = formatMoney(absMoney(diff));
  if (formatMoney(diff) === formatMoney("0")) return `the same as ${previousName}`;
  return diff.startsWith("-")
    ? `${amount} less than ${previousName}`
    : `${amount} more than ${previousName}`;
}

/** The change from `previous` to `current` in words (two server totals,
 * for the payee list, which no chart read covers). */
export const changeText = (current: string, previous: string, previousName: string) =>
  changeWords(moneyDifference(current, previous), previousName);

/** A whole percent the server sent, as a share label and a bar width:
 * "<1%" for a positive part whose share rounds to 0. */
export function sharePercent(pct: number | null | undefined, part: string): { label: string; width: number } | null {
  if (pct == null) return null;
  const positive = formatMoney(part) !== formatMoney("0") && !part.trim().startsWith("-");
  return { label: pct === 0 && positive ? "<1%" : `${pct}%`, width: Math.min(100, Math.max(0, pct)) };
}

/** A group's share of the total in whole percent, by magnitude: null when
 * the total is not positive; "<1%" for a positive share that rounds to 0. */
export function shareOf(part: string, total: string): { label: string; width: number } | null {
  if (!/^\+?\d/.test(total.trim()) || formatMoney(total) === formatMoney("0")) return null;
  const percent = part.trim().startsWith("-") ? 0 : (percentOf(part, total) ?? 0);
  const positive = formatMoney(part) !== formatMoney("0") && !part.trim().startsWith("-");
  return {
    label: percent === 0 && positive ? "<1%" : `${percent}%`,
    width: Math.min(100, Math.max(0, percent)),
  };
}

/** A Transactions link for the rows a figure counts (#828). */
export function useSpendingTransactionsLink() {
  const [current] = useSearchParams();
  const postingAccounts = readPostingAccounts(current);
  return (filters: Record<string, string>) => {
    const params = new URLSearchParams(filters);
    writePostingAccounts(params, postingAccounts);
    return `/transactions?${params.toString()}`;
  };
}
