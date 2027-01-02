import { useQuery } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import type { components, operations } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { absMoney, formatMoney } from "../../lib/money";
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

/** What the address limits every figure on the page to: the account filters
 * and the tag whose report it is (#1728). */
function useReportFilters() {
  const [params] = useSearchParams();
  const tag = params.get("tag");
  return { ...postingAccountsQuery(readPostingAccounts(params)), ...(tag ? { tag } : {}) };
}

/** The spending chart read (#1333) for a period and the one before it:
 * the Income, Spending and Left over tiles and Where it went by category
 * read the same answer. */
export function useSpendingChart(range: DayRange, previous: DayRange) {
  const filters = useReportFilters();
  const query = {
    ...filters,
    start: range.start,
    end: range.end,
    previous_start: previous.start,
    previous_end: previous.end,
    limit: SPENDING_CHART_LIMIT,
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

/** A figure on the Spending page, with the page's filters. */
export function useFilteredSpendingSummary(query: SummaryQuery) {
  return useSpendingSummary({ ...useReportFilters(), ...query });
}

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

/** A whole percent the server sent, as a share label and a bar width:
 * "<1%" for a positive part whose share rounds to 0. */
export function sharePercent(pct: number | null | undefined, part: string): { label: string; width: number } | null {
  if (pct == null) return null;
  const positive = formatMoney(part) !== formatMoney("0") && !part.trim().startsWith("-");
  return { label: pct === 0 && positive ? "<1%" : `${pct}%`, width: Math.min(100, Math.max(0, pct)) };
}

/** A Transactions link for the rows a figure counts (#828). */
export function useSpendingTransactionsLink() {
  const [current] = useSearchParams();
  const postingAccounts = readPostingAccounts(current);
  const tag = current.get("tag");
  return (filters: Record<string, string>) => {
    const params = new URLSearchParams(filters);
    if (tag && !params.has("tag")) params.set("tag", tag);
    writePostingAccounts(params, postingAccounts);
    return `/transactions?${params.toString()}`;
  };
}
