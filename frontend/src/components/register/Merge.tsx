/* Split entries and merges (#1042, decision 185). A split's `[Account]` line
 * is a split entry: it counts on that destination account at once, and the
 * destination's own bank row settles it when it arrives. One row for one
 * entry Purser matches by itself when certain (a split_backing card
 * otherwise); one row, or a set of rows, for several entries is a merge a
 * person makes here. The rows then become the record in the destination's
 * register, on the bank's dates and amounts, and list what they cover;
 * Unmerge undoes it exactly.
 *
 * Shared by the account register (its Merge… action, a record row's Unmerge
 * and the account reconciliation, with Keep) and Needs attention (the "Split
 * entries to merge" type: each supported combination with its evidence and
 * Review, #1186). "Merge" names only this; transfers keep "Confirm
 * transfer". Money stays a decimal string: totals are exact (sumMoney). */

import { useId, useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { invalidateBalanceChart } from "../../lib/accountChart";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { compareMoney, formatMoney, negateMoney, sumMoney } from "../../lib/money";
import { cn } from "../../lib/utils";
import { attentionCardId, linkedCardClass, useScrollToCard } from "../attentionLink";
import { Explainer } from "../Tooltip";
import { LinkRuleOptions, NO_RULE, type LinkFlags } from "../LinkRule";
import { Badge, Button, ErrorText } from "../ui";

export type SplitEntries = components["schemas"]["SplitEntriesOut"];
type WaitingEntry = components["schemas"]["WaitingEntryOut"];
type Combination = components["schemas"]["CombinationOut"];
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
  follows_balance: {
    label: "follows the balance",
    why: "This account follows the balance its bank feed reports: the line counts here and each sync keeps the account on that balance. A bank row of exactly this amount still settles it.",
  },
  imported: {
    label: "imported",
    why: "Imported with the account's history, not entered by a person: no bank row is waited for.",
  },
};

const entryKey = (e: { transaction_id: string | null; line: number }) => `${e.transaction_id}:${e.line}`;
const entryIn = (e: { transaction_id: string; line: number }): EntryIn => ({
  transaction_id: e.transaction_id,
  line: e.line,
});
const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;
const entryName = (e: { payee?: string | null; memo?: string | null }) => e.payee || e.memo || "Split";

/** Everything a merge, an unmerge or a keep changes. */
export function refreshAfterMerge(qc: QueryClient) {
  for (const key of ["merges", "register", "transaction", "transactions", "accounts", "account", "suggestions", "search"])
    void qc.invalidateQueries({ queryKey: [key] });
  invalidateBalanceChart(qc);
}

/** GET /merges: waiting split entries per destination account, with the
 * bank rows that could settle them, the combinations the evidence supports
 * (#1186) and which entries are the account reconciliation's
 * (`no_counterpart`). `account` (a path or an id) narrows it to one account. */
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

/** The accounts Needs attention lists (#1186, decision 227): those with a
 * supported combination (one bank row and the waiting entries that sum
 * exactly to it), or a merge the bank's change of a pending row took back
 * this week. */
export const listedForAttention = (groups: SplitEntries[]) =>
  groups.filter((g) => (g.combinations ?? []).length > 0 || (g.undone ?? []).length > 0);

/** What the merge panel opens with ticked: a combination's entries and row. */
export type MergeSelection = { entries: { transaction_id: string; line: number }[]; rowIds: string[] };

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
 * component for the register's Merge… (nothing ticked) and Needs
 * attention's Review (`preselect`: one combination's entries and row,
 * ticked; nothing merges before the person's Merge). */
export function MergePanel({
  account,
  currency,
  preselect,
  onClose,
  onDone,
}: {
  /** The destination account: its path or id. */
  account: string;
  currency?: string | null;
  /** What is ticked when the panel opens. */
  preselect?: MergeSelection;
  onClose: () => void;
  onDone?: (result: MergeOut) => void;
}) {
  const qc = useQueryClient();
  const headingId = useId();
  const read = useSplitEntries(account);
  const group = read.data?.find((g) => g.account_id === account || g.account === account) ?? read.data?.[0];
  const [entries, setEntries] = useState<string[]>(() => (preselect?.entries ?? []).map(entryKey));
  const [rows, setRows] = useState<string[]>(() => preselect?.rowIds ?? []);
  const [preview, setPreview] = useState<{ key: string; result: MergeOut } | null>(null);
  const [error, setError] = useState<string | null>(null);

  const chosenEntries = group?.entries.filter((e) => e.transaction_id && entries.includes(entryKey(e))) ?? [];
  const chosenRows = group?.rows.filter((r) => rows.includes(r.transaction_id)) ?? [];
  const entriesTotal = sumMoney(chosenEntries.map((e) => e.amount));
  const rowsTotal = sumMoney(chosenRows.map((r) => r.amount));
  const difference = sumMoney([rowsTotal, negateMoney(entriesTotal)]);
  const agree = compareMoney(entriesTotal, rowsTotal) === 0;
  const ready = chosenEntries.length > 0 && chosenRows.length > 0;
  const anyTicked = chosenEntries.length > 0 || chosenRows.length > 0;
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
    mutationFn: async (flags: LinkFlags) => {
      const { data, error: err } = await api.POST("/merges", { body: { ...body(false), ...flags } });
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
            {/* The rows' total less the entries', as each box is ticked. */}
            {anyTicked && ` · Difference ${formatMoney(difference, { currency })}`}
            {ready && agree && " · The two sides agree."}
          </p>
          {previewed && (
            <div className="mt-2 rounded-md border border-border bg-background p-2">
              <MergeResult result={previewed} currency={currency} />
            </div>
          )}
          {previewed && (chosenEntries.length !== 1 || chosenRows.length !== 1) && (
            <div className="mt-2">
              {/* Several entries or rows: never settled on their own (decision
                  185), so no rule is offered. */}
              <Button size="sm" disabled={merge.isPending} onClick={() => merge.mutate(NO_RULE)}>
                Merge
              </Button>
            </div>
          )}
          {previewed && chosenEntries.length === 1 && chosenRows.length === 1 && (
            <div className="mt-2">
              {/* Decision 241: one entry and one row are a link, and offer its rule. */}
              <LinkRuleOptions
                key={selectionKey}
                ids={[...new Set(chosenEntries.map((e) => e.transaction_id!)), ...chosenRows.map((r) => r.transaction_id)]}
                label="Merge"
                busy={merge.isPending}
                onLink={async (flags) => (await merge.mutateAsync(flags)).link_rule?.rule_id}
              />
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

/** "2 days before the row", "the same day as the row": a split entry's
 * date against its combination's bank row (`days_from_row`, the entry's
 * date less the row's). */
export function daysFromRow(days: number): string {
  if (days === 0) return "the same day as the row";
  return `${plural(Math.abs(days), "day", "days")} ${days < 0 ? "before" : "after"} the row`;
}

/** One supported combination (#1186, decision 227) with its evidence: the
 * bank row, the entries that sum exactly to it with how far each is dated
 * from the row, their total and its difference from the row. Review opens
 * the merge panel with exactly these ticked. */
function CombinationItem({ group, combination: c }: { group: SplitEntries; combination: Combination }) {
  const [reviewing, setReviewing] = useState(false);
  const [done, setDone] = useState<string | null>(null);
  const rowName = `${formatDate(c.row.date)} ${formatMoney(c.row.amount)}`;
  return (
    <li className="min-w-0 space-y-2 rounded-md border border-border p-2">
      <div className="grid gap-3 text-xs md:grid-cols-2">
        <div className="min-w-0">
          <p className="font-medium text-muted-foreground">Bank row</p>
          <p className="mt-1 flex flex-wrap items-center gap-x-2">
            <span>{formatDate(c.row.date)}</span>
            <span className="break-words">{c.row.description ?? ""}</span>
            <span className="tabular-nums">{formatMoney(c.row.amount)}</span>
            <span className="text-muted-foreground">{c.row.status}</span>
          </p>
        </div>
        <div className="min-w-0">
          <p className="font-medium text-muted-foreground">Split entries that add up to it</p>
          <ul className="mt-1 space-y-0.5">
            {c.entries.map((e) => (
              <li key={entryKey(e)} className="flex flex-wrap items-center gap-x-2">
                <span>{formatDate(e.date)}</span>
                <span className="break-words">{entryName(e)}</span>
                <span className="tabular-nums">{formatMoney(e.amount)}</span>
                <span className="text-muted-foreground">{daysFromRow(e.days_from_row)}</span>
              </li>
            ))}
          </ul>
        </div>
      </div>
      <p className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
        <span>
          Entries total {formatMoney(c.total)} · Difference from the row {formatMoney(c.difference)}
        </span>
        {c.same_payee && <Badge>same payee</Badge>}
      </p>
      {!reviewing && (
        <Button
          size="sm"
          aria-label={`Review: ${group.account_name}, ${rowName}`}
          onClick={() => {
            setDone(null);
            setReviewing(true);
          }}
        >
          Review
        </Button>
      )}
      {reviewing && (
        <MergePanel
          account={group.account_id}
          preselect={{ entries: c.entries, rowIds: [c.row.transaction_id] }}
          onClose={() => setReviewing(false)}
          onDone={(result) => {
            setReviewing(false);
            setDone(`Merged ${plural(result.entries.length, "split entry", "split entries")}.`);
          }}
        />
      )}
      {done && (
        <p role="status" className="text-xs text-muted-foreground">
          {done}
        </p>
      )}
    </li>
  );
}

/** One destination account in Needs attention's "Split entries to merge":
 * its supported combinations, each with its evidence and Review, and a line
 * for merges the bank's change of a pending row took back this week (their
 * entries wait again; the register's Merge… lists them). */
function SplitEntriesItem({ group, focused }: { group: SplitEntries; focused: boolean }) {
  const combinations = group.combinations ?? [];
  const undone = (group.undone ?? []).length;
  return (
    <li
      id={attentionCardId(group.account_id)}
      className={cn("space-y-2 py-3 text-sm", focused && linkedCardClass)}
    >
      <p className="font-medium">{group.account_name}</p>
      {undone > 0 && (
        <p className="text-xs text-muted-foreground">
          The bank changed a pending row, which undid {plural(undone, "merge", "merges")} this week: the split
          entries wait again. When the posted row arrives,{" "}
          <Link className="text-primary underline" to={`/accounts/${group.account_id}?status=unmatched`}>
            merge them in the account&apos;s register
          </Link>
          .
        </p>
      )}
      {combinations.length > 0 && (
        <ul aria-label={`Combined matches on ${group.account_name}`} className="space-y-2">
          {combinations.map((c) => (
            <CombinationItem key={c.row.transaction_id + c.entries.map(entryKey).join()} group={group} combination={c} />
          ))}
        </ul>
      )}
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

/** The register's account reconciliation (#1186, decision 228), in its
 * Unmatched view: the waiting split entries the server says are historical
 * with no counterpart (`no_counterpart`: the row window closed and no
 * unconfirmed bank row fits, alone or in a combination). Keep leaves one as
 * recorded and stops waiting for a row. */
export function AccountReconciliation({ group, currency }: { group: SplitEntries; currency?: string | null }) {
  const qc = useQueryClient();
  const headingId = useId();
  const [kept, setKept] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const entries = group.entries.filter((e) => e.no_counterpart);
  const keep = useMutation({
    mutationFn: async (entry: WaitingEntry) => {
      const { error: err } = await api.POST("/merges/keep", {
        body: { entries: [entryIn(entry)], dry_run: false },
      });
      if (err) throw new Error(errorDetail(err));
      return entry;
    },
    onSuccess: (entry) => {
      setError(null);
      setKept(`Kept ${entryName(entry)}, ${formatDate(entry.date)}: it stays as recorded.`);
      refreshAfterMerge(qc);
    },
    onError: (e: Error) => setError(e.message),
  });
  if (!entries.length && !kept) return null;
  return (
    <section aria-labelledby={headingId} className="space-y-2 border-b border-border px-4 py-3 text-sm sm:px-6">
      <h3 id={headingId} className="font-medium">
        Account reconciliation
      </h3>
      {entries.length > 0 && (
        <>
          <p className="text-xs text-muted-foreground">
            These are older split entries no bank row fits. Keep leaves an entry as recorded and stops
            waiting for a row; Unmerge in the split editor takes a Keep back.
          </p>
          <ul className="space-y-1 text-xs">
            {entries.map((e) => (
              <li key={entryKey(e)} className="flex flex-wrap items-center gap-x-3 gap-y-1">
                <span>{formatDate(e.date)}</span>
                <span className="break-words">{entryName(e)}</span>
                <span className="tabular-nums">{formatMoney(e.amount, { currency })}</span>
                <Button
                  size="sm"
                  variant="outline"
                  className="h-7 px-2.5"
                  aria-label={`Keep ${entryName(e)}, ${formatDate(e.date)}`}
                  disabled={keep.isPending}
                  onClick={() => keep.mutate(e)}
                >
                  Keep
                </Button>
              </li>
            ))}
          </ul>
        </>
      )}
      {kept && (
        <p role="status" className="text-xs text-muted-foreground">
          {kept}
        </p>
      )}
      {error && <ErrorText>{error}</ErrorText>}
    </section>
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
