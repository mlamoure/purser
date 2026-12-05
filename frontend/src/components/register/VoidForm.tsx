/* Voiding a row that should not count (#637, decision 174): the reason a
 * voided row shows in its category cell, and the Void… panel a register row
 * opens from its "More actions" menu. */

import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { formatMoney } from "../../lib/money";
import { Button, ErrorText, Input } from "../ui";

type TransactionOut = components["schemas"]["TransactionOut"];

const selectClass = "h-9 rounded-md border border-border bg-card px-2 text-sm";

type VoidReason = "duplicate" | "information_only" | "other";

const VOID_REASONS: { value: VoidReason; label: string }[] = [
  { value: "duplicate", label: "Duplicate of another row" },
  { value: "information_only", label: "Information only (already counted in another row)" },
  { value: "other", label: "Other reason" },
];

export function voidReasonLabel(reason: string | null | undefined): string {
  if (reason === "duplicate") return "Voided: duplicate";
  if (reason === "information_only") return "Voided: information only";
  return "Voided";
}

/** Which rows may be voided (#637, decision 174): a pending or posted bank
 * row that should not count — a duplicate, or a row the bank lists only for
 * information. Transfers, splits, trade cash and Purser's own entries have
 * their own undo; an agent's pending row keeps its plain Void decision. A
 * reconciliation's adjustment is voided like any row (decision 198). */
export function canVoid(t: TransactionOut): boolean {
  return (
    (t.status === "posted" || t.status === "pending") &&
    !t.void &&
    !t.is_transfer &&
    t.split_lines === 0 &&
    !t.merge &&
    !t.securities_trade &&
    !t.value_change &&
    !t.starting_balance &&
    !t.balance_adjustment &&
    !(t.origin === "agent" && t.status === "pending")
  );
}

function shiftDate(day: string, days: number): string {
  const d = new Date(`${day}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

/** The Void… panel (#637, decision 174): why the row should not count. A
 * duplicate names the row it repeats (same account and amount, within 7
 * days); "other" needs a note. A posted row is corrected to zero and stays
 * as history; Restore undoes it. */
export function VoidForm({
  t,
  accountPath,
  currency,
  onCancel,
  onDone,
}: {
  t: TransactionOut;
  accountPath: string;
  currency?: string | null;
  onCancel: () => void;
  onDone: () => void;
}) {
  const [reason, setReason] = useState<VoidReason>("duplicate");
  const [duplicateOf, setDuplicateOf] = useState("");
  const [note, setNote] = useState("");
  const [error, setError] = useState<string | null>(null);
  const candidates = useQuery({
    queryKey: ["void-candidates", accountPath, t.id, t.date, t.amount],
    queryFn: async () => {
      const { data, error: err } = await api.GET("/transactions", {
        params: {
          query: {
            account: accountPath,
            status: ["pending", "posted"],
            start: shiftDate(t.date, -7),
            end: shiftDate(t.date, 7),
            limit: 50,
          },
        },
      });
      if (err) throw new Error(errorDetail(err));
      return (data?.items ?? []).filter((row) => row.id !== t.id && row.amount === t.amount && !row.void);
    },
    enabled: reason === "duplicate",
  });
  const submit = useMutation({
    mutationFn: async () => {
      const trimmed = note.trim();
      const { error: err } = await api.POST("/transactions/{tx_id}/void", {
        params: { path: { tx_id: t.id } },
        body: {
          reason,
          dry_run: false,
          ...(reason === "duplicate" ? { duplicate_of: duplicateOf } : {}),
          ...(trimmed ? { note: trimmed } : {}),
        },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: onDone,
    onError: (e) => setError(e.message),
  });
  const ready = reason === "duplicate" ? !!duplicateOf : reason === "other" ? note.trim() !== "" : true;
  return (
    <form
      aria-label="Void this transaction"
      className="space-y-2 text-sm"
      onSubmit={(e) => {
        e.preventDefault();
        if (ready) submit.mutate();
      }}
    >
      <p className="text-muted-foreground">
        Void {formatMoney(t.amount, { currency })} on {formatDate(t.date)}? It will count zero and stay in the
        register as history; no sync brings it back. Void only a row that should not exist: a real row in the
        wrong category is recategorized instead.
      </p>
      <div className="flex flex-wrap items-center gap-2">
        <select
          className={selectClass}
          aria-label="Why it should not count"
          value={reason}
          onChange={(e) => setReason(e.target.value as VoidReason)}
        >
          {VOID_REASONS.map((r) => (
            <option key={r.value} value={r.value}>
              {r.label}
            </option>
          ))}
        </select>
        {reason === "duplicate" && (
          <select
            className={selectClass}
            aria-label="The row it duplicates"
            value={duplicateOf}
            onChange={(e) => setDuplicateOf(e.target.value)}
          >
            <option value="">
              {candidates.isLoading
                ? "Loading…"
                : (candidates.data ?? []).length === 0
                  ? "No row of this amount within 7 days"
                  : "Pick the row it repeats"}
            </option>
            {(candidates.data ?? []).map((row) => (
              <option key={row.id} value={row.id}>
                {formatDate(row.date)} · {row.payee || row.description || "(no payee)"} ·{" "}
                {formatMoney(row.amount, { currency })}
              </option>
            ))}
          </select>
        )}
        <Input
          className="h-8 w-full sm:w-72"
          aria-label={reason === "other" ? "Why (required)" : "Note (optional)"}
          placeholder={reason === "other" ? "Why it should not count" : "Note (optional)"}
          maxLength={500}
          value={note}
          onChange={(e) => setNote(e.target.value)}
        />
        <Button size="sm" type="submit" variant="destructive" disabled={!ready || submit.isPending}>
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
