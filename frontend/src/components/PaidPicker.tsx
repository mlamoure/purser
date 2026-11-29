/** Posted rows on the account within ten days of a scheduled date — the
 * candidates "Mark paid" (the register) and "Pick the right one" (a review
 * card, #705) can settle the expectation against (#236). */

import { useQuery } from "@tanstack/react-query";
import { api, errorDetail } from "../lib/api";
import { addDays, formatDate } from "../lib/dates";
import { formatMoney } from "../lib/money";
import { QueryState } from "./QueryState";
import { Button } from "./ui";

export default function PaidPicker({
  accountPath,
  currency,
  around,
  onPick,
  onCancel,
}: {
  accountPath: string;
  currency?: string | null;
  around: string;
  onPick: (postedId: string) => void;
  onCancel: () => void;
}) {
  const candidates = useQuery({
    queryKey: ["paid-candidates", accountPath, around],
    queryFn: async () => {
      const { data, error } = await api.GET("/transactions", {
        params: {
          query: {
            account: accountPath,
            status: ["posted", "pending"],
            start: addDays(around, -10),
            end: addDays(around, 10),
            limit: 25,
          },
        },
      });
      if (error) throw new Error(errorDetail(error));
      // A trade's cash moves only with its trade (#390, decision 103): it
      // never settles a bill, so it is never offered here.
      return (data?.items ?? []).filter(
        (c) => !c.schedule_id && !c.securities_trade && !c.value_change && !c.starting_balance,
      );
    },
  });
  return (
    <div className="rounded-md border border-border p-2 text-sm">
      <p className="mb-1 text-muted-foreground">Which bank row paid this? (±10 days)</p>
      <QueryState
        query={candidates}
        what="nearby transactions"
        empty="No posted rows near that date."
      >
        {(rows) => (
          <div className="flex flex-col gap-1">
            {rows.map((c) => (
              <button
                key={c.id}
                className="flex items-center gap-3 rounded px-2 py-1 text-left hover:bg-muted"
                onClick={() => onPick(c.id)}
              >
                <span className="w-28 whitespace-nowrap">{formatDate(c.date)}</span>
                <span className="grow truncate">{c.payee ?? c.description ?? "—"}</span>
                <span className="font-mono">{formatMoney(c.amount, { currency })}</span>
              </button>
            ))}
          </div>
        )}
      </QueryState>
      <Button size="sm" variant="ghost" className="mt-2" onClick={onCancel}>
        Cancel
      </Button>
    </div>
  );
}
