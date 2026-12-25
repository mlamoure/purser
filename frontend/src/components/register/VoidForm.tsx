/* Voiding a row that should not count (#637, decisions 174 and 427): the
 * Void… panel a register row opens from its "More actions" menu. */

import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { formatMoney } from "../../lib/money";
import { Button, ErrorText, Input } from "../ui";

type TransactionOut = components["schemas"]["TransactionOut"];

/** Which rows may be voided (#637, decision 174): a pending or posted row
 * that should not count — a duplicate, or a row the bank lists only for
 * information. Transfers, splits, trade cash and Purser's own entries have
 * their own undo. Who entered a pending row makes no difference (#1186). A
 * reconciliation's adjustment is voided like any row (decision 198). */
export function canVoid(t: TransactionOut): boolean {
  return (
    (t.status === "posted" || t.status === "pending") &&
    (!t.waiting_for_bank || !!t.schedule_id || (t.is_transfer && t.transfer_editable)) &&
    !t.void &&
    (!t.is_transfer || t.transfer_editable) &&
    t.split_lines === 0 &&
    !t.merge &&
    !t.securities_trade &&
    !t.value_change &&
    !t.starting_balance &&
    !t.balance_adjustment
  );
}

/** The Void… panel (#637, decisions 174 and 427): confirm, with an optional
 * note. A posted row is corrected to zero and stays as history; Restore
 * undoes it. */
export function VoidForm({
  t,
  currency,
  onCancel,
  onDone,
}: {
  t: TransactionOut;
  currency?: string | null;
  onCancel: () => void;
  onDone: () => void;
}) {
  const [note, setNote] = useState("");
  const [error, setError] = useState<string | null>(null);
  const submit = useMutation({
    mutationFn: async () => {
      const trimmed = note.trim();
      const { error: err } = await api.POST("/transactions/{tx_id}/void", {
        params: { path: { tx_id: t.id } },
        body: { dry_run: false, ...(trimmed ? { note: trimmed } : {}) },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: onDone,
    onError: (e) => setError(e.message),
  });
  return (
    <form
      aria-label="Void this transaction"
      className="space-y-2 text-sm"
      onSubmit={(e) => {
        e.preventDefault();
        submit.mutate();
      }}
    >
      <p className="text-muted-foreground">
        Void {formatMoney(t.amount, { currency })} on {formatDate(t.date)}? It will count zero and stay in the
        register as history; no sync brings it back. Void only a row that should not exist: a real row in the
        wrong category is recategorized instead.
      </p>
      <div className="flex flex-wrap items-center gap-2">
        <Input
          className="h-8 w-full sm:w-72"
          aria-label="Note (optional)"
          placeholder="Note (optional)"
          maxLength={500}
          value={note}
          onChange={(e) => setNote(e.target.value)}
        />
        <Button size="sm" type="submit" variant="destructive" disabled={submit.isPending}>
          Void
        </Button>
        <Button size="sm" type="button" variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
      </div>
      {error && <ErrorText>{error}</ErrorText>}
    </form>
  );
}
