/* Split entries and merges (#1042, decision 185). A split's `[Account]` line
 * is a split entry: it counts on that destination account at once, and the
 * destination's own bank row settles it when it arrives. One row for one
 * entry Purser matches by itself when certain (a split_backing card
 * otherwise); one row, or a set of rows, for several entries is a merge a
 * person makes here. The rows then become the record in the destination's
 * register, on the bank's dates and amounts, and list what they cover;
 * Unmerge undoes it exactly. Keep marks entries whose row the feed will
 * never send.
 *
 * Shared by the account register (its Merge… action and a record row's
 * Unmerge) and Needs attention (the "Split entries to merge" type, with
 * Merge and Keep). "Merge" names only this; transfers keep "Confirm
 * transfer". Money stays a decimal string: totals are exact (sumMoney). */

import { useId, useState } from "react";
import { useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { invalidateBalanceChart } from "../../lib/accountChart";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { compareMoney, formatMoney, negateMoney, sumMoney } from "../../lib/money";
import { cn } from "../../lib/utils";
import { attentionCardId, linkedCardClass, useScrollToCard } from "../attentionLink";
import { Explainer, Hint } from "../Tooltip";
import { Badge, Button, ErrorText } from "../ui";

export type SplitEntries = components["schemas"]["SplitEntriesOut"];
type WaitingEntry = components["schemas"]["WaitingEntryOut"];
type MergeOut = components["schemas"]["MergeOut"];
type MergeRecord = components["schemas"]["MergeRecordOut"];
type EntryIn = components["schemas"]["EntryIn"];

/** What a split row seen from its destination account says about its entry
 * (`TransactionOut.split_entry`): a short label and why. */
export const SPLIT_ENTRY_STATES: Record<string, { label: string; why: string }> = {
  waiting: {
    label: "waiting for its bank row",
    why: "This split's line counts on this account now. When this account's own bank row arrives it settles the entry: Purser matches it when certain, or you merge it.",
  },
  kept: {
    label: "kept",
    why: "Kept as it is: the bank feed will not send a row for it. Unmerge in the split editor takes it back.",
  },
  covered_by_starting_balance: {
    label: "covered by the starting balance",
    why: "Dated before the account's starting balance, which already counts it: no bank row will settle it.",
  },
  before_feed: {
    label: "before the bank feed",
    why: "Dated before this account's bank feed began: no bank row will come for it, and the balance true-up corrects the account.",
  },
  no_feed: {
    label: "no bank feed",
    why: "This account has no bank feed, so the entry is its record here.",
  },
  imported: {
    label: "imported",
    why: "Imported with the account's history, not entered by a person: no bank row is waited for.",
  },
};

const entryKey = (e: { transaction_id: string | null; line: number }) => `${e.transaction_id}:${e.line}`;
const entryIn = (e: WaitingEntry): EntryIn => ({ transaction_id: e.transaction_id!, line: e.line });
const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;
const entryName = (e: { payee?: string | null; memo?: string | null }) => e.payee || e.memo || "Split";

/** Everything a merge, an unmerge or a keep changes. */
export function refreshAfterMerge(qc: QueryClient) {
  for (const key of ["merges", "register", "transaction", "transactions", "accounts", "account", "suggestions", "search"])
    void qc.invalidateQueries({ queryKey: [key] });
  invalidateBalanceChart(qc);
}

/** GET /merges: waiting split entries per destination account, with the
 * bank rows that could settle them, never paired. `account` (a path or an
 * id) narrows it to one account. */
export function useSplitEntries(account = "", enabled = true) {
  return useQuery({
    queryKey: ["merges", account],
    enabled,
    queryFn: async (): Promise<SplitEntries[]> => {
      const { data, error } = await api.GET("/merges", {
        params: { query: account ? { account } : {} },
      });
      if (error) throw new Error(errorDetail(error));
      return data ?? [];
    },
  });
}

/** The accounts Needs attention lists: those with bank rows that could
 * settle an entry, or an entry waiting long (the server's own test). */
export const listedForAttention = (groups: SplitEntries[]) =>
  groups.filter(
    (g) => g.rows.length > 0 || g.entries.some((e) => e.long_waiting),
  );

/** A merge's result, from a preview or the merge itself. */
function MergeResult({ result, currency }: { result: MergeOut; currency?: string | null }) {
  const rows = result.rows ?? [];
  return (
    <div className="space-y-1 text-xs">
      <p>
        {result.dry_run ? "Merging makes " : "Merged: "}
        {rows.length === 1 ? "the bank row" : `the ${rows.length} bank rows`} the record on this account
        {result.date ? `, ${formatDate(result.date)}` : ""}, {formatMoney(result.amount, { currency })},
        covering {plural(result.entries.length, "split entry", "split entries")}.
        {result.dry_run ? " The entries leave this register and are listed on the record." : ""}
      </p>
    </div>
  );
}

/** The merge panel (#1042): this account's waiting split entries and the
 * bank rows that could settle them, side by side. The person ticks both
 * sides; the totals show whether they agree; Preview asks the server
 * (`dry_run`) and shows its result or why not; Merge then makes it. One
 * component for the register's Merge… and Needs attention's Merge. */
export function MergePanel({
  account,
  currency,
  onClose,
  onDone,
}: {
  /** The destination account: its path or id. */
  account: string;
  currency?: string | null;
  onClose: () => void;
  onDone?: (result: MergeOut) => void;
}) {
  const qc = useQueryClient();
  const headingId = useId();
  const read = useSplitEntries(account);
  const group = read.data?.find((g) => g.account_id === account || g.account === account) ?? read.data?.[0];
  const [entries, setEntries] = useState<string[]>([]);
  const [rows, setRows] = useState<string[]>([]);
  const [preview, setPreview] = useState<{ key: string; result: MergeOut } | null>(null);
  const [error, setError] = useState<string | null>(null);

  const chosenEntries = group?.entries.filter((e) => e.transaction_id && entries.includes(entryKey(e))) ?? [];
  const chosenRows = group?.rows.filter((r) => rows.includes(r.transaction_id)) ?? [];
  const entriesTotal = sumMoney(chosenEntries.map((e) => e.amount));
  const rowsTotal = sumMoney(chosenRows.map((r) => r.amount));
  const difference = sumMoney([rowsTotal, negateMoney(entriesTotal)]);
  const agree = compareMoney(entriesTotal, rowsTotal) === 0;
  const ready = chosenEntries.length > 0 && chosenRows.length > 0;
  // A preview stands only for the selection it was made for.
  const selectionKey = [...entries].sort().join() + "|" + [...rows].sort().join();
  const previewed = preview?.key === selectionKey ? preview.result : null;

  const body = (dry_run: boolean) => ({
    entries: chosenEntries.map(entryIn),
    row_ids: chosenRows.map((r) => r.transaction_id),
    account: group?.account_id ?? account,
    dry_run,
  });
  const check = useMutation({
    mutationFn: async () => {
      const { data, error: err } = await api.POST("/merges", { body: body(true) });
      if (err) throw new Error(errorDetail(err));
      return data!;
    },
    onSuccess: (result) => {
      setError(null);
      setPreview({ key: selectionKey, result });
    },
    onError: (e: Error) => {
      setPreview(null);
      setError(e.message);
    },
  });
  const merge = useMutation({
    mutationFn: async () => {
      const { data, error: err } = await api.POST("/merges", { body: body(false) });
      if (err) throw new Error(errorDetail(err));
      return data!;
    },
    onSuccess: (result) => {
      setError(null);
      setEntries([]);
      setRows([]);
      setPreview(null);
      refreshAfterMerge(qc);
      onDone?.(result);
    },
    onError: (e: Error) => setError(e.message),
  });

  const toggle = (list: string[], set: (next: string[]) => void, key: string, on: boolean) =>
    set(on ? [...list, key] : list.filter((k) => k !== key));

  return (
    <section aria-labelledby={headingId} className="min-w-0 rounded-lg border border-border bg-card p-3 text-sm">
      <h3 id={headingId} className="font-medium">
        Merge split entries{group ? ` on ${group.account_name}` : ""}
      </h3>
      <p className="mt-1 text-xs text-muted-foreground">
        Tick the split entries and the bank rows that settle them; both sides add up to the same
        amount. The bank rows become the record on this account, on the bank&apos;s dates, and list
        the entries they cover. Unmerge undoes it.
      </p>
      {read.isPending && (
        <p role="status" className="mt-2 text-xs">
          Loading the split entries…
        </p>
      )}
      {read.error && <ErrorText>{`Could not load the split entries: ${read.error.message}`}</ErrorText>}
      {read.isSuccess && (!group || (!group.entries.length && !group.rows.length)) && (
        <p role="status" className="mt-2 text-xs text-muted-foreground">
          No split entry is waiting for a bank row on this account.
        </p>
      )}
      {group && (group.entries.length > 0 || group.rows.length > 0) && (
        <>
          <div className="mt-2 grid gap-3 md:grid-cols-2">
            <fieldset className="min-w-0 rounded-md border border-border p-2 text-xs">
              <legend className="px-1 text-muted-foreground">Split entries waiting for a bank row</legend>
              {!group.entries.length && <p className="text-muted-foreground">None.</p>}
              <ul className="space-y-1">
                {group.entries.map((e) => (
                  <li key={entryKey(e)}>
                    <label className="flex flex-wrap items-center gap-2">
                      <input
                        type="checkbox"
                        disabled={!e.transaction_id}
                        checked={entries.includes(entryKey(e))}
                        onChange={(ev) => toggle(entries, setEntries, entryKey(e), ev.target.checked)}
                      />
                      <span>{formatDate(e.date)}</span>
                      <span className="max-w-48 truncate">{entryName(e)}</span>
                      <span className="tabular-nums">{formatMoney(e.amount, { currency })}</span>
                      <span className="text-muted-foreground">waiting {plural(e.waiting_days, "day", "days")}</span>
                    </label>
                  </li>
                ))}
              </ul>
            </fieldset>
            <fieldset className="min-w-0 rounded-md border border-border p-2 text-xs">
              <legend className="px-1 text-muted-foreground">Bank rows on this account</legend>
              {!group.rows.length && <p className="text-muted-foreground">None yet.</p>}
              <ul className="space-y-1">
                {group.rows.map((r) => (
                  <li key={r.transaction_id}>
                    <label className="flex flex-wrap items-center gap-2">
                      <input
                        type="checkbox"
                        checked={rows.includes(r.transaction_id)}
                        onChange={(ev) => toggle(rows, setRows, r.transaction_id, ev.target.checked)}
                      />
                      <span>{formatDate(r.date)}</span>
                      <span className="max-w-48 truncate">{r.description ?? ""}</span>
                      <span className="tabular-nums">{formatMoney(r.amount, { currency })}</span>
                      <span className="text-muted-foreground">{r.status}</span>
                    </label>
                  </li>
                ))}
              </ul>
            </fieldset>
          </div>
          <p role="status" className={cn("mt-2 text-xs", ready && (agree ? "text-success" : "text-warning"))}>
            Split entries {formatMoney(entriesTotal, { currency })} · Bank rows{" "}
            {formatMoney(rowsTotal, { currency })}
            {ready && (agree ? " · The two sides agree." : ` · Difference ${formatMoney(difference, { currency })}`)}
          </p>
          {previewed && (
            <div className="mt-2 rounded-md border border-border bg-background p-2">
              <MergeResult result={previewed} currency={currency} />
            </div>
          )}
        </>
      )}
      <div className="mt-3 flex flex-wrap gap-2">
        {group && (group.entries.length > 0 || group.rows.length > 0) && (
          <>
            <Button
              size="sm"
              variant={previewed ? "outline" : "default"}
              disabled={!ready || check.isPending}
              disabledReason={ready ? null : "Tick at least one split entry and one bank row"}
              onClick={() => check.mutate()}
            >
              Preview
            </Button>
            {previewed && (
              <Button size="sm" disabled={merge.isPending} onClick={() => merge.mutate()}>
                Merge
              </Button>
            )}
          </>
        )}
        <Button size="sm" variant="ghost" onClick={onClose}>
          Cancel
        </Button>
      </div>
      {error && <ErrorText>{error}</ErrorText>}
    </section>
  );
}

/** One destination account in Needs attention's "Split entries to merge":
 * its waiting entries and the bank rows that could settle them, unpaired,
 * with Merge (the merge panel for this account) and, when an entry has
 * waited long, Keep (those entries stay as they are: their row never comes). */
function SplitEntriesItem({ group, focused }: { group: SplitEntries; focused: boolean }) {
  const qc = useQueryClient();
  const [merging, setMerging] = useState(false);
  const [done, setDone] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const long = group.entries.filter((e) => e.long_waiting && e.transaction_id);
  const keep = useMutation({
    mutationFn: async () => {
      const { data, error: err } = await api.POST("/merges/keep", {
        body: { entries: long.map(entryIn), dry_run: false },
      });
      if (err) throw new Error(errorDetail(err));
      return data!;
    },
    onSuccess: (result) => {
      setError(null);
      setDone(`Kept ${plural(result.entries.length, "split entry", "split entries")}.`);
      refreshAfterMerge(qc);
    },
    onError: (e: Error) => setError(e.message),
  });
  return (
    <li
      id={attentionCardId(group.account_id)}
      className={cn("space-y-2 py-3 text-sm", focused && linkedCardClass)}
    >
      <p className="font-medium">{group.account_name}</p>
      {(group.entries.length > 0 || group.rows.length > 0) && (
        <div className="grid gap-3 md:grid-cols-2">
          <div className="min-w-0">
            <p className="text-xs font-medium text-muted-foreground">Split entries waiting for a bank row</p>
            <ul className="mt-1 space-y-0.5 text-xs">
              {group.entries.map((e) => (
                <li key={entryKey(e)} className="flex flex-wrap items-center gap-x-2">
                  <span>{formatDate(e.date)}</span>
                  <span className="break-words">{entryName(e)}</span>
                  <span className="tabular-nums">{formatMoney(e.amount)}</span>
                  <span className="text-muted-foreground">waiting {plural(e.waiting_days, "day", "days")}</span>
                  {e.long_waiting && <Badge variant="amber">waiting long</Badge>}
                </li>
              ))}
              {!group.entries.length && <li className="text-muted-foreground">None.</li>}
            </ul>
          </div>
          <div className="min-w-0">
            <p className="text-xs font-medium text-muted-foreground">Bank rows that could settle them</p>
            <ul className="mt-1 space-y-0.5 text-xs">
              {group.rows.map((r) => (
                <li key={r.transaction_id} className="flex flex-wrap items-center gap-x-2">
                  <span>{formatDate(r.date)}</span>
                  <span className="break-words">{r.description ?? ""}</span>
                  <span className="tabular-nums">{formatMoney(r.amount)}</span>
                  <span className="text-muted-foreground">{r.status}</span>
                </li>
              ))}
              {!group.rows.length && <li className="text-muted-foreground">None yet.</li>}
            </ul>
          </div>
        </div>
      )}
      {!merging && group.entries.length > 0 && (
        <div className="flex flex-wrap gap-2">
          <Button
            size="sm"
            aria-label={`Merge: ${group.account_name}`}
            onClick={() => {
              setDone(null);
              setMerging(true);
            }}
          >
            Merge
          </Button>
          {long.length > 0 && (
            <Hint text="The bank feed will never send these entries' row (a plan that does not report the contribution): keep them as they are">
              <Button
                size="sm"
                variant="outline"
                aria-label={`Keep: ${group.account_name}`}
                disabled={keep.isPending}
                onClick={() => {
                  if (
                    window.confirm(
                      `Keep ${plural(long.length, "split entry", "split entries")} waiting long on ${group.account_name} as ${long.length === 1 ? "it is" : "they are"}? Purser stops waiting for a bank row. Unmerge takes it back.`,
                    )
                  )
                    keep.mutate();
                }}
              >
                Keep
              </Button>
            </Hint>
          )}
        </div>
      )}
      {merging && (
        <MergePanel
          account={group.account_id}
          onClose={() => setMerging(false)}
          onDone={(result) => {
            setMerging(false);
            setDone(`Merged ${plural(result.entries.length, "split entry", "split entries")}.`);
          }}
        />
      )}
      {done && (
        <p role="status" className="text-xs text-muted-foreground">
          {done}
        </p>
      )}
      {error && <ErrorText>{error}</ErrorText>}
    </li>
  );
}

/** Needs attention's "Split entries to merge" (#1042): one item per
 * destination account. */
export function SplitEntriesList({ groups, focus }: { groups: SplitEntries[]; focus: string | null }) {
  useScrollToCard(focus, groups.some((g) => g.account_id === focus));
  return (
    <ul className="divide-y divide-border">
      {groups.map((g) => (
        <SplitEntriesItem key={g.account_id} group={g} focused={g.account_id === focus} />
      ))}
    </ul>
  );
}

/** "covers: <payee> <date> <amount> + …" for a merge's record row. */
export function coversText(record: MergeRecord, currency?: string | null): string {
  return record.covers
    .map((c) => [entryName(c), formatDate(c.date), formatMoney(c.amount, { currency })].join(" "))
    .join(" + ");
}

/** A merge's record in its register (#1042): "Merged" in place of a
 * category (the row is booked to equity.split_clearing, never shown), what
 * it covers, and Unmerge, which asks first and undoes the merge exactly. */
export function MergeRecordCell({
  record,
  currency,
  name,
}: {
  record: MergeRecord;
  currency?: string | null;
  /** The row's name, for Unmerge's accessible name. */
  name: string;
}) {
  const qc = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  const unmerge = useMutation({
    mutationFn: async () => {
      const { error: err } = await api.DELETE("/merges/{merge_id}", {
        params: { path: { merge_id: record.merge_id } },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setError(null);
      refreshAfterMerge(qc);
    },
    onError: (e: Error) => setError(e.message),
  });
  return (
    <span className="flex min-w-0 flex-col gap-0.5">
      <span className="flex flex-wrap items-center gap-2 text-sm">
        <Explainer
          focusable
          name="Merged"
          body={
            record.automatic
              ? "Purser matched this bank row to the split entry it settles when it arrived (a certain one-to-one match)."
              : "This bank row settles the split entries it covers: they left this register and the row is their record."
          }
        >
          <Badge>Merged</Badge>
        </Explainer>
        {record.automatic && <span className="text-xs text-muted-foreground">matched automatically</span>}
        <button
          type="button"
          className="text-xs font-medium text-primary hover:underline disabled:opacity-50"
          disabled={unmerge.isPending}
          aria-label={`Unmerge ${name}`}
          onClick={() => {
            if (
              window.confirm(
                "Unmerge? The bank row gets its category back and each split entry it covers is back on this account, waiting again.",
              )
            )
              unmerge.mutate();
          }}
        >
          Unmerge
        </button>
      </span>
      {record.covers.length > 0 && (
        <span className="break-words text-xs text-muted-foreground">covers: {coversText(record, currency)}</span>
      )}
      {error && <span className="text-xs text-destructive">{error}</span>}
    </span>
  );
}
