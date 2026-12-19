/* Find transfer… on a bank row with no inline recommendation (#1491,
 * decision 417): a row shows only its open transfer card (pairs of the last
 * 60 days the matching pass has seen), so an older pair is found here, read
 * for this row alone over its whole history
 * (`GET /matching/transfer-candidates?transaction=`) only when opened. Link
 * transfer and Not a transfer work as on the inline recommendation. */

import { useQuery } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { negateMoney } from "../../lib/money";
import { transferWords, type TransferSide } from "../Recommended";
import { Button, ErrorText } from "../ui";

type TransferCandidateOut = components["schemas"]["TransferCandidateOut"];

/** The other side of a pair seen from row `rowId` (#1229): its account and
 * date, "from" it when the row is the money in, "to" it when the row is the
 * money out, and that other row's own amount. */
export function sideOf(pair: TransferCandidateOut, rowId: string): TransferSide {
  const outgoing = pair.outgoing_id === rowId;
  return {
    direction: outgoing ? "to" : "from",
    account: outgoing ? pair.incoming_account_name : pair.outgoing_account_name,
    date: outgoing ? pair.incoming_date : pair.outgoing_date,
    text: outgoing ? pair.incoming_description : pair.outgoing_description,
    amount: outgoing ? pair.amount : negateMoney(pair.amount),
  };
}

export function RowTransferFinder({
  rowId,
  currency,
  busy,
  onLink,
  onReject,
  onCancel,
}: {
  rowId: string;
  currency?: string | null;
  busy: boolean;
  onLink: (pair: TransferCandidateOut) => void;
  onReject: (pair: TransferCandidateOut) => void;
  onCancel: () => void;
}) {
  const pairs = useQuery({
    queryKey: ["transfer-candidates", { transaction: rowId }],
    queryFn: async () => {
      const { data, error } = await api.GET("/matching/transfer-candidates", {
        params: { query: { transaction: rowId } },
      });
      if (error) throw new Error(errorDetail(error));
      return data ?? [];
    },
  });
  return (
    <div role="group" aria-label="Find transfer" className="flex flex-col gap-2 text-sm">
      {pairs.isPending && <span className="text-muted-foreground">Looking for the other side…</span>}
      {pairs.error && <ErrorText>{pairs.error.message}</ErrorText>}
      {pairs.data?.length === 0 && (
        <span className="text-muted-foreground">
          No row on another account has this amount the other way round.
        </span>
      )}
      {pairs.data && pairs.data.length > 0 && (
        <ul className="flex flex-col gap-1.5">
          {pairs.data.map((pair) => {
            const words = transferWords(sideOf(pair, rowId), currency);
            return (
              <li key={`${pair.outgoing_id}:${pair.incoming_id}`} className="flex flex-wrap items-center gap-2">
                <span>{words.charAt(0).toUpperCase() + words.slice(1)}</span>
                <Button size="sm" className="h-7 px-2.5" disabled={busy} onClick={() => onLink(pair)}>
                  Link transfer…
                </Button>
                <Button size="sm" variant="outline" className="h-7 px-2.5" disabled={busy} onClick={() => onReject(pair)}>
                  Not a transfer
                </Button>
              </li>
            );
          })}
        </ul>
      )}
      <span>
        <Button size="sm" variant="ghost" onClick={onCancel}>
          Close
        </Button>
      </span>
    </div>
  );
}
