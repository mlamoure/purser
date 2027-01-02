import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { formatMoney } from "../../lib/money";
import { usePathNames } from "../../lib/names";
import { DetailCard } from "../Tooltip";
import { Badge, Button, ErrorText } from "../ui";

type Transaction = components["schemas"]["TransactionOut"];
type Side = components["schemas"]["TransferSide"];

const reasons = {
  no_bank_connection: "no bank connection",
  loan: "loan",
  property: "property",
  before_feed: "before the connection's history",
  imported_history: "imported history",
  closed_account: "account closed",
} satisfies Record<NonNullable<Side["reason"]>, string>;

export function TransferClearingBadge({ t, open, onToggle }: {
  t: Transaction;
  open: boolean;
  onToggle: () => void;
}) {
  const clearing = t.transfer_clearing;
  if (!clearing?.label) return null;
  const accounts = [...new Set(clearing.sides.filter((side) => side.overdue).map((side) => side.account_name))];
  return (
    <DetailCard card={<ul>{accounts.map((account) => <li key={account}>{account}</li>)}</ul>}>
      <button type="button" className="rounded-full focus-visible:ring-2 focus-visible:ring-ring"
        aria-expanded={open} onClick={onToggle}>
        <Badge variant="amber">{clearing.label}</Badge>
      </button>
    </DetailCard>
  );
}

export function TransferClearingDetails({ t, accountId, canEditSplit, onEditSplit }: {
  t: Transaction;
  accountId?: string;
  canEditSplit: boolean;
  onEditSplit: () => void;
}) {
  const qc = useQueryClient();
  const pathName = usePathNames();
  const key = ["transfer-clearing", t.id];
  const detail = useQuery({
    queryKey: key,
    queryFn: async () => {
      const { data, error } = await api.GET("/transactions/{tx_id}", {
        params: { path: { tx_id: t.id } },
      });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
  });
  const write = useMutation({
    mutationFn: async (action: { account: string; cleared: boolean } | { keep: string }) => {
      if ("keep" in action) {
        const { error } = await api.DELETE("/merges/{merge_id}", {
          params: { path: { merge_id: action.keep } },
        });
        if (error) throw new Error(errorDetail(error));
        return;
      }
      const { data, error } = await api.PUT("/transactions/{tx_id}/cleared", {
        params: { path: { tx_id: t.id } },
        body: action,
      });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
    onSuccess: (data) => {
      if (data) qc.setQueryData(key, data);
      void qc.invalidateQueries();
    },
  });

  const clearing = detail.data?.transfer_clearing ?? t.transfer_clearing;
  if (!clearing) return null;
  const lines = detail.data?.split?.lines;
  const split = t.split_lines > 0;
  const primary = clearing.sides.find((side) => split ? side.line == null : side.account_id === accountId)
    ?? clearing.sides[0];
  const shownActions = new Set<string>();
  const renderSide = (side: Side) => {
    const line = side.line == null ? undefined : lines?.[side.line - 1];
    const kept = side.cleared_by === "kept" && line?.merge_kind === "kept" ? line.merge_id : null;
    const actionKey = kept ? `keep:${kept}` : side.action && `${side.action}:${side.account_id}`;
    const showAction = actionKey && !shownActions.has(actionKey);
    if (actionKey) shownActions.add(actionKey);
    const amount = formatMoney(line?.amount ?? side.amount, { currency: side.currency, signDisplay: "always" });
    return (
      <div key={side.line ?? side.account_id} className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-3 gap-y-1 border-t border-border py-2 sm:grid-cols-[minmax(0,1fr)_minmax(0,1.35fr)_auto]">
        <span>{side !== primary ? (side.direction === "in" ? "To " : "From ") : ""}{side.account_name}</span>
        <div className="col-span-2 row-start-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground sm:col-span-1 sm:col-start-2 sm:row-start-1">
          {side.state === "cleared" && <><span className="font-medium text-success">✓ Cleared</span>
            <span>{formatDate(side.cleared_on)}{side.cleared_by !== "bank" && ", by you"}</span></>}
          {side.state === "waiting" && <span className="font-medium text-warning">Waiting</span>}
          {side.state === "not_tracked" && <span>Not tracked{side.reason && ` · ${reasons[side.reason]}`}</span>}
          {showAction && kept && (
            <Button size="sm" variant="ghost" disabled={write.isPending} onClick={() => write.mutate({ keep: kept })}>
              Undo Keep
            </Button>
          )}
          {showAction && side.action && (
            <Button size="sm" variant={side.action === "mark_cleared" ? "outline" : "ghost"}
              disabled={write.isPending}
              onClick={() => write.mutate({ account: side.account_id, cleared: side.action === "mark_cleared" })}>
              {side.action === "mark_cleared" ? "Mark cleared" : "Undo"}
            </Button>
          )}
        </div>
        <span className="col-start-2 row-start-1 text-right tabular-nums sm:col-start-3">{amount}</span>
      </div>
    );
  };

  const categories = lines?.filter((line) => line.kind === "category");
  return (
    <section aria-label="Transfer clearing" className="w-[min(100%,calc(100vw-3rem))] max-w-3xl rounded-lg bg-muted/55 p-3 text-sm sm:p-4">
      <p className="mb-2 font-semibold" aria-live="polite">{clearing.summary}</p>
      {primary && <>
        <p className="py-1 text-xs font-medium text-muted-foreground">
          {primary.account_id === accountId ? "This account" : "Account"}
        </p>
        {renderSide(primary)}
        <p className="mt-2 py-1 text-xs font-medium text-muted-foreground">Transfers</p>
      </>}
      {clearing.sides.filter((side) => side !== primary).map(renderSide)}
      {!!categories?.length && <>
        <p className="mt-2 py-1 text-xs font-medium text-muted-foreground">Income and expenses</p>
        {categories.map((line, index) => (
          <div key={index} className="flex justify-between gap-3 border-t border-border py-2">
            <span>{pathName(line.target)}</span>
            <span className="tabular-nums">{formatMoney(line.amount, {
              currency: clearing.sides[0]?.currency, signDisplay: "always",
            })}</span>
          </div>
        ))}
      </>}
      {canEditSplit && <Button size="sm" variant="outline" onClick={onEditSplit}>Edit split</Button>}
      {detail.error && <ErrorText>{detail.error.message}</ErrorText>}
      {write.error && <ErrorText>{write.error.message}</ErrorText>}
    </section>
  );
}
