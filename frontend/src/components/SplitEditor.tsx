/** The split editor (issue #590, decision 118): one bank row spread over
 * category lines and Quicken-style `[Account]` lines that add up to the
 * row's amount. The row keeps the bank's amount; the editor shows how much
 * is left to assign and saves only when nothing is. An account line is a
 * split entry (#1042): it counts on that account at once, until that
 * account's own bank row settles it. The rows can be chosen here
 * (checkboxes: the split's `backing_ids`, the same merge the register's
 * Merge… makes), so the money is counted once. Each saved account line says
 * whether it is waiting for its bank row, settled by a bank row (Unmerge),
 * matched automatically when its row arrived (#627, decision 180, with
 * Detach), or kept (its row never comes).
 *
 * Each line takes tags of its own (#1728); a change of tags alone is saved
 * without a review, as a memo is.
 *
 * Money stays a decimal string throughout: sums are exact integer
 * arithmetic on ten-thousandths (NUMERIC(20,4)), never a float. */

import { useEffect, useId, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "../api/schema";
import { invalidateBalanceChart } from "../lib/accountChart";
import { api, errorDetail } from "../lib/api";
import { formatDate } from "../lib/dates";
import { formatMoney, moneyEditText, negateMoney } from "../lib/money";
import { usePathNames } from "../lib/names";
import CategorySelect from "./CategorySelect";
import { Link } from "react-router-dom";
import { EditFailure, EditReview, previewEdit, type EditReceipt } from "./register/EditPosted";
import { sameTags, tagIds, type TagBrief } from "../lib/tags";
import { TagsField, tagsFinished } from "./TagsField";
import { Hint } from "./Tooltip";
import { Button, ErrorText, Input } from "./ui";

type SplitLineIn = components["schemas"]["SplitLineIn"];
type SplitLineOut = components["schemas"]["SplitLineOut"];

export type EditorLine = {
  /** Category path, or `[account path]` for an account line. */
  category: string;
  amount: string;
  memo: string;
  backing: string[];
  takesDifference?: boolean;
  /** The line's own tags (#1728). */
  tags?: readonly TagBrief[];
};

type Line = EditorLine & { key: number };

const UNITS = /^([+-])?(\d*)(?:\.(\d{0,4}))?$/;

/** A decimal string in ten-thousandths, or null when it is not a number
 * with at most four places. */
export function toUnits(value: string): bigint | null {
  const m = UNITS.exec(value.trim());
  if (!m || (!m[2] && !m[3])) return null;
  const units = BigInt(m[2] || "0") * 10000n + BigInt((m[3] ?? "").padEnd(4, "0") || "0");
  return m[1] === "-" ? -units : units;
}

/** Ten-thousandths back to a decimal string, cents unless finer. */
export function fromUnits(units: bigint): string {
  const negative = units < 0n;
  const abs = negative ? -units : units;
  const int = abs / 10000n;
  const frac = (abs % 10000n).toString().padStart(4, "0");
  const shown = frac.endsWith("00") ? frac.slice(0, 2) : frac;
  return `${negative ? "-" : ""}${int}.${shown}`;
}

const isAccountLine = (category: string) => /^\[.+\]$/.test(category);

export function DifferenceLineControl({
  label = "Takes any difference", checked, onChange,
}: {
  label?: string;
  checked: boolean;
  onChange: (checked: boolean) => void;
}) {
  return (
    <label className="flex items-center gap-2 text-xs">
      <input
        type="checkbox"
        checked={checked}
        onChange={(event) => onChange(event.target.checked)}
      />
      {label}
    </label>
  );
}

let nextKey = 1;
const line = (over: Partial<EditorLine> = {}): Line => ({
  key: nextKey++,
  category: "",
  amount: "",
  memo: "",
  backing: [],
  ...over,
});

function BackingCandidates({
  txId,
  account,
  amount,
  selected,
  currency,
  onChange,
}: {
  txId: string;
  account: string;
  amount: string;
  selected: string[];
  currency?: string | null;
  onChange: (ids: string[]) => void;
}) {
  // The leg the line books on that account: its amount, negated.
  const leg = negateMoney(amount);
  const candidates = useQuery({
    queryKey: ["split-candidates", txId, account, leg],
    queryFn: async () => {
      const { data, error } = await api.GET("/transactions/{tx_id}/split/candidates", {
        params: { path: { tx_id: txId }, query: { account, amount: leg } },
      });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
  });
  const rows = candidates.data?.candidates ?? [];
  return (
    <fieldset className="mt-1 rounded-md border border-border p-2 text-xs">
      <legend className="px-1 text-muted-foreground">
        Bank transactions on this account that match this split entry (counted once)
      </legend>
      {candidates.isPending && <p role="status">Loading bank transactions…</p>}
      {candidates.error && <ErrorText>{candidates.error.message}</ErrorText>}
      {candidates.isSuccess && !rows.length && (
        <p className="text-muted-foreground">
          No bank transaction on this account near the date. Until one arrives, the line is a
          split entry there, waiting for it.
        </p>
      )}
      <ul className="space-y-1">
        {rows.map((c) => (
          <li key={c.id}>
            <label className="flex flex-wrap items-center gap-2">
              <input
                type="checkbox"
                checked={selected.includes(c.id)}
                onChange={(e) =>
                  onChange(
                    e.target.checked ? [...selected, c.id] : selected.filter((id) => id !== c.id),
                  )
                }
              />
              <span>{formatDate(c.date)}</span>
              <span>{formatMoney(c.amount, { currency })}</span>
              <span className="max-w-48 truncate">{c.payee ?? c.description ?? ""}</span>
              <span className="text-muted-foreground">{c.backing ? "matched to it" : c.status}</span>
            </label>
          </li>
        ))}
      </ul>
    </fieldset>
  );
}

/** What a saved account line's state is (#627, decision 180; #1042): a
 * split entry waiting for its bank row; settled by bank rows (a merge, with
 * Unmerge, which puts the entry back waiting); matched automatically when
 * its row arrived, with Detach, which brings the row back as it was and is
 * remembered; or kept, its row never coming (Unmerge takes that back). A
 * line that lists bank rows with no merge of them, or with a Keep, was
 * matched before merges: its rows are folded into the split, so it counts
 * once and waits for nothing; a person's Keep has no rows. Shown only while
 * the line is as saved. */
export function LineState({
  saved,
  account,
  onDetached,
}: {
  saved: SplitLineOut;
  account: string;
  onDetached: () => void;
}) {
  const pathName = usePathNames();
  const [error, setError] = useState<string | null>(null);
  const auto = saved.backed_automatically;
  const detach = useMutation({
    mutationFn: async () => {
      const { error: err } = await api.POST("/suggestions/{suggestion_id}/undo", {
        params: { path: { suggestion_id: auto!.suggestion_id } },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setError(null);
      onDetached();
    },
    onError: (e: Error) => setError(e.message),
  });
  const unmerge = useMutation({
    mutationFn: async () => {
      const { error: err } = await api.DELETE("/merges/{merge_id}", {
        params: { path: { merge_id: saved.merge_id! } },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setError(null);
      onDetached();
    },
    onError: (e: Error) => setError(e.message),
  });
  const count = saved.backing_ids?.length ?? 0;
  const beforeMerges = count > 0 && !auto && saved.merge_kind !== "feed_rows";
  const unmergeHint = beforeMerges
    ? `Undo Keep ${saved.merge_id}: only the note that the line was kept goes; it stays matched`
    : `Undo match ${saved.merge_id}: the split entry is back on ${pathName(account)}, waiting for its bank transaction`;
  const unmergeConfirm = beforeMerges
    ? "Undo Keep? Only the note that this line was kept goes. Its bank transaction stays folded into this split, and the line stays matched."
    : "Undo match? The split entry is back on its account, waiting for its bank transaction.";
  const unmergeButton = saved.merge_id && (
    <Hint text={unmergeHint}>
      <Button
        size="sm"
        variant="ghost"
        disabled={unmerge.isPending}
        onClick={() => {
          if (window.confirm(unmergeConfirm)) unmerge.mutate();
        }}
      >
        {beforeMerges || saved.merge_kind === "kept" ? "Undo Keep" : "Undo match"}
      </Button>
    </Hint>
  );
  return (
    <p role="status" className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
      {beforeMerges ? (
        <>
          <span>
            Matched in an earlier version of Purser: its bank {count === 1 ? "transaction is" : "transactions are"} folded into this
            split, so the money on {pathName(account)} counts once and the entry waits for nothing. Unchecking{" "}
            {count === 1 ? "it" : "them"} brings {count === 1 ? "it" : "them"} back, and the entry then waits.
          </span>
          {unmergeButton}
        </>
      ) : saved.merge_kind === "kept" ? (
        <>
          <span>Kept: a split entry on {pathName(account)} whose bank transaction will not come.</span>
          {unmergeButton}
        </>
      ) : saved.unbacked ? (
        <>
          <span>A split entry on {pathName(account)}, waiting for its bank transaction.</span>
          {saved.suggestion_id && (
            <Link
              className="underline"
              to={`/needs-attention?type=possible_transfers&card=${saved.suggestion_id}`}
            >
              A bank transaction may match it
            </Link>
          )}
        </>
      ) : auto ? (
        <>
          <span>Matched to a bank transaction on {pathName(account)}, automatically on {formatDate(auto.at.slice(0, 10))}.</span>
          <Hint text="The bank transaction comes back as it was and is never matched to this entry again automatically">
            <Button size="sm" variant="ghost" disabled={detach.isPending} onClick={() => detach.mutate()}>
              Undo match
            </Button>
          </Hint>
        </>
      ) : (
        <>
          <Hint focusable text={saved.merge_id && `Match ${saved.merge_id}`}>
            <span>
              Matched to {count <= 1 ? "a bank transaction" : `${count} bank transactions`} on {pathName(account)}.
            </span>
          </Hint>
          {unmergeButton}
        </>
      )}
      {error && <ErrorText>{error}</ErrorText>}
    </p>
  );
}

/** The editor. For a row that is already a split it loads the lines (and
 * the split's own account and amount) from the transaction detail and offers
 * "Remove split", asking first (#606); for a flat row it starts from the
 * row's category. `onSave`
 * replaces the default save (PUT /transactions/{id}/split), e.g. for a
 * "split like last time" card that accepts with edited lines. */
export default function SplitEditor({
  txId,
  amount,
  accountPath,
  category,
  currency,
  isSplit,
  showDifference = false,
  initialLines,
  reviewHistoricalEdit = false,
  onEditApplied,
  onSave,
  onClose,
  onDone,
}: {
  txId: string;
  /** The row's amount on its own account (a flat row's; a split loads its own). */
  amount?: string | null;
  accountPath?: string | null;
  /** A flat row's category: the first line starts with it. */
  category?: string | null;
  currency?: string | null;
  isSplit: boolean;
  showDifference?: boolean;
  initialLines?: EditorLine[];
  reviewHistoricalEdit?: boolean;
  onEditApplied?: (receipt: EditReceipt) => void;
  onSave?: (lines: SplitLineIn[]) => Promise<void>;
  onClose: () => void;
  onDone?: () => void;
}) {
  const qc = useQueryClient();
  const section = useRef<HTMLElement>(null);
  const headingId = useId();
  const confirmId = useId();
  const [error, setError] = useState<string | null>(null);
  // "Remove split" asks first. Focus moves to the safe choice when the
  // question opens and back to "Remove split" when it is dismissed.
  const [confirmingRemove, setConfirmingRemove] = useState(false);
  const [refocusRemove, setRefocusRemove] = useState(false);
  const keepSplit = () => {
    setConfirmingRemove(false);
    setRefocusRemove(true);
  };
  const [lines, setLines] = useState<Line[]>(() =>
    initialLines?.length
      ? initialLines.map((l) => line(l))
      : isSplit
        ? []
        : [
            line({ category: category ?? "", amount: amount ? moneyEditText(amount) : "" }),
            line(),
          ],
  );
  const detail = useQuery({
    queryKey: ["transaction", txId],
    queryFn: async () => {
      const { data, error: err } = await api.GET("/transactions/{tx_id}", {
        params: { path: { tx_id: txId } },
      });
      if (err) throw new Error(errorDetail(err));
      return data;
    },
    enabled: isSplit,
  });
  const loaded = detail.data?.split;
  useEffect(() => {
    if (isSplit && loaded && !initialLines?.length) {
      setLines(
        loaded.lines.map((l) =>
          line({
            category: l.target,
            amount: moneyEditText(l.amount),
            memo: l.memo ?? "",
            backing: l.backing_ids ?? [],
            takesDifference: l.takes_difference,
            tags: l.tags ?? [],
          }),
        ),
      );
    }
  }, [isSplit, loaded, initialLines]);

  /** The saved line a line still is (same target, amount and backing), whose
   * state the editor shows. */
  const savedAs = (l: Line, i: number): SplitLineOut | null => {
    const saved = loaded?.lines[i];
    if (!saved || initialLines?.length) return null;
    const same =
      saved.target === l.category &&
      toUnits(saved.amount) === toUnits(l.amount) &&
      [...(saved.backing_ids ?? [])].sort().join() === [...l.backing].sort().join();
    return same ? saved : null;
  };

  const [editedAmount, setEditedAmount] = useState<string | null>(null);
  const originalAmount = isSplit ? (detail.data?.amount ?? null) : (amount ?? null);
  const rowAmount = editedAmount ?? originalAmount;
  const ownAccount = isSplit ? (loaded?.account_path ?? accountPath ?? "") : (accountPath ?? "");
  const total = toUnits(rowAmount ?? "");
  const parsed = lines.map((l) => toUnits(l.amount));
  const assigned = parsed.reduce<bigint>((sum, u) => sum + (u ?? 0n), 0n);
  const left = total === null ? null : total - assigned;
  const linesValid =
    lines.length >= 2 &&
    lines.every((l, i) => l.category !== "" && parsed[i] !== null && parsed[i] !== 0n);
  const canSave = left === 0n && linesValid;

  const update = (key: number, patch: Partial<EditorLine>) =>
    setLines((ls) => ls.map((l) => (l.key === key ? { ...l, ...patch } : l)));

  const putRest = () => {
    if (left === null || left === 0n) return;
    const category = left < 0n ? "expenses.uncategorized" : "income.uncategorized";
    setLines((ls) => {
      const existing = ls.find((l) => l.category === category);
      if (!existing) return [...ls, line({ category, amount: fromUnits(left) })];
      const next = (toUnits(existing.amount) ?? 0n) + left;
      if (next === 0n) return ls.filter((l) => l !== existing);
      return ls.map((l) => (l === existing ? { ...l, amount: fromUnits(next) } : l));
    });
  };

  const body = (): SplitLineIn[] =>
    lines.map((l) => ({
      category: l.category,
      amount: fromUnits(toUnits(l.amount) ?? 0n),
      ...(l.memo.trim() ? { memo: l.memo.trim() } : {}),
      backing_ids: isAccountLine(l.category) ? l.backing : [],
      ...(l.takesDifference ? { takes_difference: true } : {}),
      // A suggested split takes no tags: its lines are copied without them.
      ...(onSave ? {} : { tags: tagIds(l.tags ?? []) }),
    }));

  // An existing shared merge may cover other paychecks. Omit its bank
  // IDs when the user left them selected so the server can preserve it
  // or explain why the edited amount requires releasing it.
  const editedBody = () =>
    body().map((entry, i) => {
      const saved = loaded?.lines[i];
      if (saved?.merge_id && entry.category === saved.target &&
          [...(saved.backing_ids ?? [])].sort().join() === [...(entry.backing_ids ?? [])].sort().join()) {
        const { backing_ids: _unchanged, ...line } = entry;
        return line;
      }
      return entry;
    });

  /** Only tags differ from the saved split: they are annotations (decision
   * 510), so a posted split saves them at once, with nothing to review. */
  const onlyTags =
    !!loaded && editedAmount === null && loaded.lines.length === lines.length &&
    lines.every((l, i) => {
      const saved = savedAs(l, i);
      return !!saved && l.memo.trim() === (saved.memo ?? "") && !!l.takesDifference === !!saved.takes_difference;
    }) &&
    lines.some((l, i) => !sameTags(l.tags ?? [], loaded.lines[i].tags ?? []));
  const reviewed = reviewHistoricalEdit && !onlyTags;

  const finish = () => {
    setError(null);
    qc.invalidateQueries({ queryKey: ["register"] });
    qc.invalidateQueries({ queryKey: ["transaction"] });
    qc.invalidateQueries({ queryKey: ["accounts"] });
    qc.invalidateQueries({ queryKey: ["account"] });
    qc.invalidateQueries({ queryKey: ["suggestions"] });
    invalidateBalanceChart(qc);
    onDone?.();
    onClose();
  };
  const review = useMutation({
    mutationFn: async () => {
      const edit = {
        account: ownAccount, lines: editedBody(),
        ...(editedAmount !== null && { amount: editedAmount }),
      };
      return { body: edit, preview: await previewEdit(txId, edit) };
    },
  });
  const save = useMutation({
    mutationFn: async () => {
      if (onSave) return onSave(body());
      const { error: err } = await api.PUT("/transactions/{tx_id}/split", {
        params: { path: { tx_id: txId } },
        body: { lines: onlyTags ? editedBody() : body(), dry_run: false },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: finish,
    onError: (e: Error) => setError(e.message),
  });
  const remove = useMutation({
    mutationFn: async () => {
      const { error: err } = await api.DELETE("/transactions/{tx_id}/split", {
        params: { path: { tx_id: txId } },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: finish,
    onError: (e: Error) => setError(e.message),
  });

  if (review.data) return <EditReview txId={txId} {...review.data} onBack={review.reset} onReload={finish} onDone={(receipt) => { onEditApplied?.(receipt); finish(); }} />;
  if (isSplit && detail.isPending) return <p role="status">Loading the split…</p>;
  if (isSplit && detail.error) return <ErrorText>{detail.error.message}</ErrorText>;

  return (
    <section
      ref={section}
      aria-labelledby={headingId}
      className="min-w-0 rounded-lg border border-border bg-card p-3 text-sm max-sm:max-w-[calc(100vw_-_4rem)]"
    >
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h3 id={headingId} className="font-medium">
          Split {formatMoney(rowAmount, { currency })}
        </h3>
        <span className="text-xs text-muted-foreground">
          Lines are this row's share: negative is money out. An account in brackets moves money
          to that account.
        </span>
      </div>
      {reviewHistoricalEdit && <label className="mt-2 flex items-center gap-2">
        Transaction amount
        <Input className="w-32" inputMode="decimal" value={editedAmount ?? moneyEditText(originalAmount ?? "")}
          onChange={(e) => setEditedAmount(e.target.value)} />
      </label>}
      <ul className="mt-2 space-y-2">
        {lines.map((l, i) => (
          <li key={l.key} className="flex flex-col gap-1">
            <div className="flex flex-wrap items-center gap-2">
              <div className="min-w-0 grow sm:max-w-64">
                <CategorySelect
                  value={l.category}
                  currentAccountPath={ownAccount}
                  transfers
                  includeClosed={reviewHistoricalEdit}
                  onChange={(category) => update(l.key, {
                    category, backing: [], takesDifference: !isAccountLine(category) && l.takesDifference,
                  })}
                  aria-label={`Line ${i + 1} category or account`}
                />
              </div>
              <Input
                className="h-8 w-28 text-xs"
                inputMode="decimal"
                aria-label={`Line ${i + 1} amount`}
                aria-invalid={l.amount !== "" && parsed[i] === null}
                value={l.amount}
                onChange={(e) => update(l.key, { amount: e.target.value })}
              />
              <Input
                className="h-8 min-w-0 grow text-xs sm:max-w-48"
                aria-label={`Line ${i + 1} memo`}
                placeholder="Memo"
                maxLength={500}
                value={l.memo}
                onChange={(e) => update(l.key, { memo: e.target.value })}
              />
              {!onSave && (
                <TagsField
                  label={`Line ${i + 1} tags`}
                  showLabel={false}
                  placeholder="Tags"
                  className="min-w-36 flex-1 sm:max-w-72"
                  boxClassName="min-h-8 text-xs"
                  value={l.tags ?? []}
                  onChange={(tags) => update(l.key, { tags })}
                />
              )}
              <Button
                size="sm"
                variant="ghost"
                aria-label={`Remove line ${i + 1}`}
                onClick={() => setLines((ls) => ls.filter((x) => x.key !== l.key))}
              >
                ✕
              </Button>
            </div>
            {showDifference && l.category && !isAccountLine(l.category) && (
              <DifferenceLineControl
                checked={!!l.takesDifference}
                onChange={(checked) => setLines((current) => current.map((item) => ({
                  ...item, takesDifference: item.key === l.key && checked,
                })))}
              />
            )}
            {isAccountLine(l.category) && savedAs(l, i) && (
              <LineState
                saved={savedAs(l, i)!}
                account={l.category.slice(1, -1)}
                onDetached={() => {
                  for (const key of ["transaction", "register", "accounts", "account", "auto-confirmed", "suggestions"])
                    qc.invalidateQueries({ queryKey: [key] });
                  invalidateBalanceChart(qc);
                  update(l.key, { backing: [] });
                }}
              />
            )}
            {isAccountLine(l.category) && parsed[i] !== null && parsed[i] !== 0n && (
              <BackingCandidates
                txId={txId}
                account={l.category.slice(1, -1)}
                amount={fromUnits(parsed[i] as bigint)}
                selected={l.backing}
                currency={currency}
                onChange={(backing) => update(l.key, { backing })}
              />
            )}
          </li>
        ))}
      </ul>
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <Button size="sm" variant="outline" onClick={() => setLines((ls) => [...ls, line()])}>
          Add line
        </Button>
        <span
          role="status"
          className={`text-xs ${left === 0n ? "text-success" : "text-warning"}`}
        >
          Left to assign: {left === null ? "—" : formatMoney(fromUnits(left), { currency })}
        </span>
        {left !== null && left !== 0n && (
          <Button size="sm" variant="ghost" onClick={putRest}>
            Put the rest on Uncategorized
          </Button>
        )}
      </div>
      <div className="mt-3 flex flex-wrap gap-2">
        <Button
          size="sm"
          disabled={!canSave || save.isPending || review.isPending}
          disabledReason={canSave ? null : "The lines must add up to the row's amount (two or more)"}
          onClick={() => {
            if (!tagsFinished(section.current)) return;
            if (reviewed) review.mutate();
            else save.mutate();
          }}
        >
          {reviewed ? "Review split edit" : "Save split"}
        </Button>
        <Button size="sm" variant="ghost" onClick={onClose}>
          Cancel
        </Button>
        {isSplit && !onSave && !confirmingRemove && (
          <Hint text="Back to one category; the bank transactions that backed account lines come back">
            <Button
              size="sm"
              variant="destructive"
              autoFocus={refocusRemove}
              onClick={() => setConfirmingRemove(true)}
            >
              Remove split
            </Button>
          </Hint>
        )}
      </div>
      {isSplit && !onSave && confirmingRemove && (
        <div
          role="group"
          aria-labelledby={confirmId}
          className="mt-3 rounded-md border border-destructive p-2"
          onKeyDown={(e) => {
            if (e.key === "Escape") {
              e.stopPropagation();
              keepSplit();
            }
          }}
        >
          <p id={confirmId} className="text-sm">
            Remove this split? The row goes back to one category, Uncategorized, and the bank transactions
            that backed its account lines come back as they were.
          </p>
          <div className="mt-2 flex flex-wrap gap-2">
            <Button
              size="sm"
              variant="destructive"
              disabled={remove.isPending}
              onClick={() => remove.mutate()}
            >
              Remove split
            </Button>
            <Button size="sm" variant="outline" autoFocus onClick={keepSplit}>
              Keep split
            </Button>
          </div>
        </div>
      )}
      {review.error && <EditFailure error={review.error} onReload={finish} />}
      {error && <ErrorText>{error}</ErrorText>}
    </section>
  );
}
