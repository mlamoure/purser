import { useId, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import { formatDate } from "../lib/dates";
import { formatMoney } from "../lib/money";
import { MergePanel } from "./register/Merge";
import { Button, buttonVariants, ErrorText } from "./ui";

type Item = components["schemas"]["LateTransfer"];

export function LateTransfers({ account = "", limit = 50, preview = false }: {
  account?: string;
  limit?: number;
  preview?: boolean;
}) {
  const qc = useQueryClient();
  const [page, setPage] = useState(0);
  const [matching, setMatching] = useState<string | null>(null);
  const [lastMark, setLastMark] = useState<Item | null>(null);
  const read = useQuery({
    queryKey: ["late-transfers", account, limit, page],
    queryFn: async () => {
      const { data, error } = await api.GET("/attention/late-transfers", {
        params: { query: { ...(account ? { account } : {}), limit, offset: page * limit } },
      });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
  });
  const mark = useMutation({
    mutationFn: async ({ item, cleared }: { item: Item; cleared: boolean }) => {
      const { error } = await api.PUT("/transactions/{tx_id}/cleared", {
        params: { path: { tx_id: item.transaction_id } },
        body: { account: item.account_id, cleared },
      });
      if (error) throw new Error(errorDetail(error));
    },
    onSuccess: (_data, variables) => {
      setLastMark(variables.cleared ? variables.item : null);
      setMatching(null);
      void qc.invalidateQueries();
    },
  });
  return (
    <div className="space-y-2">
      {lastMark && <div className="flex flex-wrap items-center gap-2 text-sm" role="status">
        Marked cleared in {lastMark.account_name}
        <Button variant="ghost" size="sm" disabled={mark.isPending}
          onClick={() => mark.mutate({ item: lastMark, cleared: false })}>Undo</Button>
      </div>}
      {mark.error && <ErrorText>{mark.error.message}</ErrorText>}
      {read.error && <ErrorText>{read.error.message}</ErrorText>}
      {read.isPending && <p role="status" className="text-sm text-muted-foreground">Loading late transfers…</p>}
      {read.data?.items.map((item) => (
        <article key={item.id} aria-label={item.headline} className="space-y-2 rounded-lg border border-border p-3">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <Link className="text-sm font-semibold hover:underline"
                to={`/accounts/${item.account_id}?transaction=${item.transaction_id}`}>
                {item.headline}
              </Link>
              <p className="text-sm text-muted-foreground">
                {item.context_prefix && item.other_account_name && `${item.context_prefix} ${item.other_account_name}, `}
                {formatDate(item.date)}{item.payee && ` · ${item.payee}`}
              </p>
            </div>
            <div className="flex flex-wrap gap-2">
              {item.find_transaction && <Button size="sm" aria-expanded={matching === item.id}
                onClick={() => setMatching(matching === item.id ? null : item.id)}>Find transaction</Button>}
              <Button size="sm" variant={item.find_transaction ? "outline" : "default"} disabled={mark.isPending}
                onClick={() => mark.mutate({ item, cleared: true })}>Mark cleared</Button>
              <Link className={buttonVariants({ size: "sm", variant: "outline" })}
                to={`/accounts/${item.account_id}?transfer_settings=1`}>Transfer settings…</Link>
            </div>
          </div>
          {matching === item.id && item.find_transaction === "split_entry" && item.line != null && (
            <MergePanel account={item.account_id} currency={item.currency}
              preselect={{ entries: [{ transaction_id: item.transaction_id, line: item.line }], rowIds: [] }}
              onClose={() => setMatching(null)} onDone={() => { setMatching(null); void qc.invalidateQueries(); }} />
          )}
          {matching === item.id && item.find_transaction && item.find_transaction !== "split_entry" && (
            <FindTransfer item={item} onClose={() => setMatching(null)} />
          )}
        </article>
      ))}
      {!preview && (page > 0 || (read.data?.total ?? 0) > limit) && (
        <nav aria-label="Late transfer pages" className="flex justify-end gap-2">
          <Button variant="outline" size="sm" disabled={!page} onClick={() => setPage(page - 1)}>Previous</Button>
          <Button variant="outline" size="sm" disabled={(page + 1) * limit >= (read.data?.total ?? 0)}
            onClick={() => setPage(page + 1)}>Next</Button>
        </nav>
      )}
    </div>
  );
}

function FindTransfer({ item, onClose }: { item: Item; onClose: () => void }) {
  const qc = useQueryClient();
  const heading = useId();
  const [days, setDays] = useState<number>();
  const matches = useQuery({
    queryKey: ["late-transfer-candidates", item.id, item.account_id, days],
    queryFn: async () => {
      if (item.find_transaction === "expected") {
        const { data, error } = await api.GET("/expected/{transaction_id}/candidates", {
          params: { path: { transaction_id: item.transaction_id }, query: { account: item.account_id, days } },
        });
        if (error) throw new Error(errorDetail(error));
        return { rows: data?.rows.map((row) => ({ ...row, id: row.transaction_id })) ?? [], wider: data?.wider_days };
      }
      const { data, error } = await api.GET("/matching/transfer-partners", {
        params: { query: { transaction_id: item.transaction_id, account: item.account_id } },
      });
      if (error) throw new Error(errorDetail(error));
      return { rows: data?.rows ?? [], wider: null };
    },
  });
  const confirm = useMutation({
    mutationFn: async (id: string) => {
      const result = item.find_transaction === "expected"
        ? await api.POST("/expected/{transaction_id}/link", {
          params: { path: { transaction_id: item.transaction_id } }, body: { posted_id: id },
        })
        : await api.POST("/matching/confirm-transfer", { body: item.direction === "in"
          ? { outgoing_id: item.transaction_id, incoming_id: id }
          : { outgoing_id: id, incoming_id: item.transaction_id },
        });
      if (result.error) throw new Error(errorDetail(result.error));
    },
    onSuccess: () => {
      void qc.invalidateQueries();
      onClose();
    },
  });
  return (
    <section aria-labelledby={heading} className="space-y-2 rounded-lg border border-border p-3 text-sm">
      <h3 id={heading} className="font-semibold">Find transaction in {item.account_name}</h3>
      {matches.isPending && <p role="status">Searching bank transactions…</p>}
      {matches.error && <ErrorText>{matches.error.message}</ErrorText>}
      {confirm.error && <ErrorText>{confirm.error.message}</ErrorText>}
      {matches.data?.rows.length === 0 && <p>No matching bank transactions found.</p>}
      {matches.data?.rows.map((row) => (
        <div key={row.id} className="flex flex-wrap items-center justify-between gap-2 border-t border-border pt-2">
          <span>{row.payee || row.description || "Bank transaction"} · {formatDate(row.date)} · {formatMoney(row.amount, { currency: item.currency })}</span>
          <Button size="sm" variant="outline" disabled={confirm.isPending} onClick={() => confirm.mutate(row.id)}>Match</Button>
        </div>
      ))}
      <div className="flex flex-wrap gap-2">
        {matches.data?.wider != null && <Button size="sm" variant="outline"
          onClick={() => setDays(matches.data?.wider ?? undefined)}>Search more dates</Button>}
        <Button size="sm" variant="ghost" onClick={onClose}>Close</Button>
      </div>
    </section>
  );
}
