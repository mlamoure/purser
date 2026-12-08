import { useQuery } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import type { components, operations } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { absMoney, formatMoney, negateMoney, percentOf, sumMoney } from "../../lib/money";
import { postingAccountsQuery, readPostingAccounts, writePostingAccounts } from "../../lib/postingAccounts";

export type SpendingSummary = components["schemas"]["SpendingSummaryOut"];
export type SpendingGroup = components["schemas"]["SpendingGroupOut"];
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

/** All figures on the Spending page share the account filters in the address. */
export function useFilteredSpendingSummary(query: SummaryQuery) {
  const [params] = useSearchParams();
  return useSpendingSummary({ ...query, ...postingAccountsQuery(readPostingAccounts(params)) });
}

/** The difference `current - previous`, exactly (two server totals). */
export const moneyDifference = (current: string, previous: string) =>
  sumMoney([current, negateMoney(previous)]);

/** "$46.30 more than October", "$18.20 less than October", "the same as
 * October": the change from the period before, its sign in the words. */
export function changeText(current: string, previous: string, previousName: string): string {
  const diff = moneyDifference(current, previous);
  const amount = formatMoney(absMoney(diff));
  if (formatMoney(diff) === formatMoney("0")) return `the same as ${previousName}`;
  return diff.startsWith("-")
    ? `${amount} less than ${previousName}`
    : `${amount} more than ${previousName}`;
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
