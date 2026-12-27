import { useQueries, useQuery } from "@tanstack/react-query";
import type { components } from "../api/schema";
import { balanceChartQuery } from "./accountChart";
import { api, errorDetail } from "./api";
import { negateMoney, sumMoney } from "./money";
import type { SortOrder } from "./registerSort";

type Row = Pick<components["schemas"]["TransactionOut"], "id" | "date">;

// A page boundary or search can hide part of a day. Only in that case
// read the whole day's register order, including overdue items for Today.
async function dayRows(account: string, date: string, today: string, direction: SortOrder["direction"]) {
  const rows: Row[] = [];
  const limit = 100;
  for (;;) {
    const { data, error } = await api.GET("/transactions", {
      params: {
        query: {
          account,
          status: ["upcoming"],
          start: date === today ? undefined : date,
          end: date,
          sort: "date",
          direction,
          limit,
          offset: rows.length,
          include_total: false,
        },
      },
    });
    if (error) throw new Error(errorDetail(error));
    rows.push(...data.items);
    if (data.items.length < limit) return rows;
  }
}

export function useUpcomingBalances(account: string, rows: Row[] | undefined, order: SortOrder) {
  const enabled = !!rows?.length && order.sort === "date";
  const { data: chart } = useQuery({ ...balanceChartQuery(account, "off", 365), enabled });
  const today = chart?.today ?? "";
  const visible = new Map<string, Row[]>();
  if (enabled && chart) {
    for (const row of rows) {
      const date = row.date < today ? today : row.date;
      const group = visible.get(date) ?? [];
      group.push(row);
      visible.set(date, group);
    }
  }

  const days = chart?.points.filter((p) => p.forecast && visible.has(p.date)) ?? [];
  const missing = days.filter((day) => day.events?.some((event) =>
    event.transaction_id && !visible.get(day.date)!.some((row) => row.id === event.transaction_id),
  ));
  const complete = useQueries({
    queries: missing.map(({ date }) => ({
      queryKey: ["register", account, "upcoming-day", date, today, order.direction],
      queryFn: () => dayRows(account, date, today, order.direction),
    })),
  });

  const balances = new Map<string, string>();
  for (const day of days) {
    const index = missing.indexOf(day);
    const group = index < 0 ? visible.get(day.date) : complete[index].data;
    if (!group) continue;
    const amounts = new Map<string, string>();
    for (const { transaction_id: id, amount } of day.events ?? []) {
      // Several lines of a split can refer to the same transaction.
      if (id) amounts.set(id, sumMoney([amounts.get(id), amount]));
    }
    // Walk back from the chart's close in reverse display order. Rule-only
    // events stay in the close, and already-settled rows move nothing.
    let balance = chart?.owed ? negateMoney(day.value) : day.value;
    // Overdue dates land together today. Keep display order within each date.
    const ordered = [...group].sort((a, b) => a.date.localeCompare(b.date));
    for (const row of ordered.reverse()) {
      balances.set(row.id, balance);
      const amount = amounts.get(row.id);
      if (amount != null) balance = sumMoney([balance, negateMoney(amount)]);
    }
  }
  return balances;
}
