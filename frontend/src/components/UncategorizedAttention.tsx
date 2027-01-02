import { useEffect } from "react";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import { ATTENTION_KEY, type AttentionType } from "../lib/attention";
import { formatMoney, moneySign } from "../lib/money";
import { accountNamesQuery, useAccountNames } from "../lib/names";
import { useSettledToday } from "../lib/clock";
import { AttentionMore, AttentionRow } from "./AttentionRow";
import { MenuItem } from "./Menu";
import { Button, buttonVariants, ErrorText } from "./ui";
import CategorySelect from "./CategorySelect";
import { categoryBody } from "./register/RegisterRow";
import { uncategorizedOtherPath } from "./AttentionTypes";
import { useScrollToCard } from "./attentionLink";

export type ReviewRow = components["schemas"]["ReviewBatchRow"];
const size = 25;

export function UncategorizedAttention({
  type, account, days, focus, filed, onFile,
}: {
  type: AttentionType; account: string; days: number; focus: string | null;
  filed: ReadonlyMap<string, ReviewRow>; onFile: (key: string, row: ReviewRow) => void;
}) {
  const ledgerDay = useSettledToday();
  const pages = useInfiniteQuery({
    queryKey: ["needs-review", "attention", account, days],
    initialPageParam: 0,
    enabled: type.count > 0 || !!focus,
    queryFn: async ({ pageParam }) => {
      const { data, error } = await api.GET("/transactions/review-batch", {
        params: { query: {
          reason: "uncategorized", attention: true, limit: size, offset: pageParam,
          ...(account ? { account } : {}),
        } },
      });
      if (error) throw new Error(errorDetail(error));
      return data!;
    },
    getNextPageParam: (last, all) => {
      const loaded = all.reduce((n, page) => n + page.rows.length, 0);
      const remaining = last.older ? last.remaining : Math.min(last.remaining, type.counted - loaded);
      return remaining > 0 ? loaded : undefined;
    },
  });
  const first = pages.data?.pages[0];
  const read = pages.data?.pages.flatMap((page) => page.rows) ?? [];
  const recent = first?.older ? read : read.slice(0, type.counted);
  const filedIds = new Set([...filed].flatMap(([id, row]) => [id, row.id]));
  const rows = [...recent.filter((row) => !filedIds.has(row.id)).map((row) => [row.id, row] as const), ...filed];
  rows.sort(([aId, a], [bId, b]) => b.date.localeCompare(a.date) || bId.localeCompare(aId));
  const found = rows.some(([, row]) => row.id === focus);
  useEffect(() => {
    if (focus && !found && pages.hasNextPage && !pages.isFetching && !pages.isError)
      void pages.fetchNextPage();
  }, [focus, found, pages]);
  useScrollToCard(focus, found);

  const cutoff = new Date(ledgerDay ? `${ledgerDay}T00:00:00Z` : NaN);
  cutoff.setUTCDate(cutoff.getUTCDate() - days);
  const older = first?.older ?? {
    count: Math.max(0, type.count - type.counted),
    q: "category:uncategorized is:needs-review status:pending,posted" +
      (Number.isNaN(cutoff.valueOf()) ? "" : ` date:<${cutoff.toISOString().slice(0, 10)}`),
  };
  const remaining = Math.max(0, (first?.older ? first.total : type.counted) - recent.length);
  return (
    <>
      {pages.isLoading && <p role="status" className="px-3 py-2 text-sm">Loading transactions…</p>}
      {pages.error && (
        <div className="flex items-center gap-2 px-3 py-2">
          <ErrorText>{pages.error.message}</ErrorText>
          <Button size="sm" variant="outline" onClick={() => void pages.refetch()}>Retry transactions</Button>
        </div>
      )}
      {rows.map(([key, row]) => (
        <UncategorizedRow
          key={key} row={row}
          onFile={(saved) => onFile(key, saved)}
        />
      ))}
      {pages.hasNextPage && remaining > 0 && (
        <Button className="m-2" variant="outline" size="sm" disabled={pages.isFetching}
          onClick={() => void pages.fetchNextPage()}>
          Show {Math.min(size, remaining)} more
        </Button>
      )}
      {older.count > 0 && (
        <p className="border-t border-border/70 px-3 py-2 text-sm text-muted-foreground">
          {older.count} older {older.count === 1 ? "transaction has" : "transactions have"} no category ·{" "}
          <Link className="text-primary underline" to={uncategorizedOtherPath(older.q, account)}>Show in Transactions</Link>
        </p>
      )}
    </>
  );
}

function UncategorizedRow({ row, onFile }: { row: ReviewRow; onFile: (row: ReviewRow) => void }) {
  const qc = useQueryClient();
  const accounts = useQuery(accountNamesQuery);
  const accountName = useAccountNames();
  const account = accounts.data?.find((a) => a.path === row.account);
  const accountId = row.account_id ?? account?.id;
  const name = row.payee || row.description || "Transaction";
  const register = accountId ? `/accounts/${accountId}?transaction=${row.id}` : `/transactions?needs_review=true`;
  const file = useMutation({
    mutationFn: async (category: string) => {
      const { data, error } = await api.PATCH("/transactions/{tx_id}", {
        params: { path: { tx_id: row.id } },
        body: categoryBody(category, row.account!),
      });
      if (error) throw new Error(errorDetail(error));
      return data!;
    },
    onSuccess: (saved) => {
      onFile({ ...row, id: saved.id, category: saved.category_path });
      for (const key of ["needs-review", "register", "transactions", "transaction", "suggestions"])
        void qc.invalidateQueries({ queryKey: [key] });
      void qc.invalidateQueries({ queryKey: ATTENTION_KEY });
    },
  });
  return (
    <>
      <AttentionRow
        id={row.id} name={name} why={row.account_name ?? accountName(row.account)}
        date={row.date} negative={moneySign(row.amount) < 0}
        amount={formatMoney(row.amount, { currency: row.currency ?? account?.currency })}
        actions={<>
          {row.is_split !== false || !row.account ? (
            <Link className={buttonVariants({ size: "sm", variant: "outline" })} to={register}>Open in register</Link>
          ) : (
            <CategorySelect
              value={row.category?.endsWith(".uncategorized") ? "" : row.category ?? ""}
              currentAccountPath={row.account} transfers={false}
              direction={moneySign(row.amount) > 0 ? "credit" : "debit"}
              aria-label={`Category for ${name}`} placeholder="Choose category"
              className="w-auto min-w-0 max-w-full"
              disabled={file.isPending} onChange={(category) => { if (category) file.mutate(category); }}
            />
          )}
          <AttentionMore name={name}>
            <MenuItem asChild><Link to={register}>Open in register</Link></MenuItem>
          </AttentionMore>
        </>}
      />
      {file.error && <ErrorText>{file.error.message}</ErrorText>}
    </>
  );
}
