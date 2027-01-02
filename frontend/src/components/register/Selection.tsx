/* Selecting rows of a register to add them up (#1590) and to tag them (#1728): the state both the
 * account register and the Transactions page hold, the "Select" button, a
 * row's checkbox and the line that says what is selected and its total.
 *
 * Every figure is the server's (`POST /transactions/selection/totals`): the
 * rows ticked one by one are sent by id, Select All as the list's own
 * filters with the ids taken out again, never thousands of ids. The line
 * changes only when an answer arrives, so the count and the total always
 * belong together and a screen reader hears each change once. */

import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import type { components, paths } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { liveBridge } from "../../lib/live";
import { formatMoney, moneySign } from "../../lib/money";
import { transferLabel, usePathNames } from "../../lib/names";
import { useDebouncedValue } from "../../lib/useDebouncedValue";
import { cn } from "../../lib/utils";
import { Hint } from "../Tooltip";
import { Button, ErrorText } from "../ui";
import { TagSelection } from "./TagSelection";

type TransactionOut = components["schemas"]["TransactionOut"];
/** What the list is asked for, without its page: the rows Select All takes. */
export type ListFilters = NonNullable<
  paths["/transactions/selection/totals"]["post"]["parameters"]["query"]
>;

/** The total is asked for once ticking pauses this long. */
export const TOTALS_PAUSE_MS = 150;
const NOT_ADDED = "Void transactions and ones with no amount are not added.";

/** The rows ticked, or with `all` every row of the view but `ids`. `round`
 * counts the times it was emptied: a total read for an earlier round is never
 * shown for this one. */
type Picked = { filters: ListFilters; all: boolean; ids: ReadonlySet<string>; round: number };

const nothing = (filters: ListFilters, round = 0): Picked => ({ filters, all: false, ids: new Set(), round });
const isNothing = (picked: Picked) => !picked.all && picked.ids.size === 0;
const count = (n: number) => n.toLocaleString("en-US");

/** The selection as every call about it takes it: the rows ticked one by one
 * by id, Select All as the list's own filters with the ids taken out again. */
const selectionRequest = ({ filters, all, ids }: Omit<Picked, "round">) => {
  const listed = [...ids].sort();
  const { account } = filters;
  return {
    params: { query: all ? filters : account ? { account } : {} },
    body: all ? { excluded_ids: listed } : { transaction_ids: listed },
  };
};
export type SelectionRequest = ReturnType<typeof selectionRequest>;

export type RowSelection = ReturnType<typeof useRowSelection>;

/** Select mode of a list read with `filters`. Paging and sorting are not
 * filters, so they keep the selection; other filters list other rows, so a
 * change of them clears it. */
export function useRowSelection(filters: ListFilters) {
  const button = useRef<HTMLButtonElement>(null);
  const [on, setOn] = useState(false);
  const [picked, setPicked] = useState(() => nothing(filters));
  if (JSON.stringify(picked.filters) !== JSON.stringify(filters)) setPicked(nothing(filters, picked.round + 1));
  const clear = () => setPicked(nothing(filters, picked.round + 1));
  return {
    on,
    picked,
    button,
    start: () => setOn(true),
    stop: () => {
      setOn(false);
      clear();
      // What had focus (Done, a row's checkbox) is gone.
      button.current?.focus({ preventScroll: true });
    },
    clear,
    selectAll: () => setPicked((current) => ({ ...current, all: true, ids: new Set() })),
    has: (id: string) => picked.all !== picked.ids.has(id),
    set: (rows: readonly string[], selected: boolean) =>
      setPicked((current) => {
        const ids = new Set(current.ids);
        for (const id of rows) {
          if (selected !== current.all) ids.add(id);
          else ids.delete(id);
        }
        return { ...current, ids };
      }),
  };
}

/** The button that opens and leaves select mode, among a page's filters. */
export function SelectButton({ selection }: { selection: RowSelection }) {
  return (
    <Button
      ref={selection.button}
      type="button"
      variant="outline"
      aria-pressed={selection.on}
      className={cn(selection.on && "border-primary bg-primary/10")}
      onClick={selection.on ? selection.stop : selection.start}
    >
      Select
    </Button>
  );
}

// The scroll margin keeps a checkbox reached by Tab clear of what sticks above.
const CHECKBOX = "size-4 cursor-pointer align-middle accent-primary scroll-mt-40 lg:scroll-mt-16";

/** One row's checkbox; `onChange` says whether Shift was held. */
export function RowCheckbox({
  t,
  currency,
  checked,
  onChange,
}: {
  t: TransactionOut;
  currency?: string | null;
  checked: boolean;
  onChange: (checked: boolean, extend: boolean) => void;
}) {
  const names = usePathNames();
  // Named as the row reads: a transfer by its other account.
  const what = t.is_transfer && t.transfer_account_path
    ? transferLabel(names(t.transfer_account_path), moneySign(t.amount) > 0 ? "credit" : "debit")
    : t.payee || t.description || "transaction";
  const name = [what, formatDate(t.date), t.amount && formatMoney(t.amount, { currency })];
  return (
    <input
      type="checkbox"
      className={CHECKBOX}
      aria-label={`Select ${name.filter(Boolean).join(", ")}`}
      checked={checked}
      onChange={(e) => onChange(e.target.checked, (e.nativeEvent as MouseEvent).shiftKey === true)}
    />
  );
}

/** The header's checkbox: the rows on the page shown. */
export function PageCheckbox({ selection, rows }: { selection: RowSelection; rows: readonly string[] }) {
  const ticked = rows.filter(selection.has).length;
  const every = rows.length > 0 && ticked === rows.length;
  return (
    <input
      type="checkbox"
      ref={(el) => {
        if (el) el.indeterminate = ticked > 0 && !every;
      }}
      className={CHECKBOX}
      aria-label="Select every row on this page"
      checked={every}
      onChange={() => selection.set(rows, !every)}
    />
  );
}

/** Fields where Escape already means something to the person typing. */
const typing = (target: EventTarget | null) =>
  target instanceof HTMLElement && target.matches("input:not([type=checkbox]), select, textarea");

/** What is selected and what it adds up to, directly above the table and kept
 * in view while the page scrolls: under the window's top edge, or under the
 * bar with the menu button that sticks there on a narrow window (Sidebar.tsx,
 * 3.5rem and its border). `total` is how many rows the view has, once counted. */
export function SelectionLine({ selection, total }: { selection: RowSelection; total: number | undefined }) {
  const { picked, stop } = selection;
  const settled = useDebouncedValue(picked, TOTALS_PAUSE_MS);
  const ids = [...settled.ids].sort();
  const answer = useQuery({
    queryKey: ["selection-totals", settled.round, settled.filters, settled.all, ids],
    queryFn: async () => {
      if (isNothing(settled)) return null;
      liveBridge.refreshOnChange();
      const { data, error } = await api.POST("/transactions/selection/totals", selectionRequest(settled));
      if (error) throw new Error(errorDetail(error));
      return { ...data, everything: settled.all && ids.length === 0 };
    },
    // The last answer stays on screen until the next one.
    placeholderData: (last, query) => (query?.queryKey[1] === settled.round ? last : undefined),
  });

  const leave = useRef(stop);
  useEffect(() => {
    leave.current = stop;
  });
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      // A menu, a tooltip or a form that Escape closes comes first.
      if (event.key !== "Escape" || event.defaultPrevented || typing(event.target)) return;
      leave.current();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, []);

  const everything = picked.all && picked.ids.size === 0;
  const totals = settled.round === picked.round ? answer.data : undefined;
  const failed = !isNothing(picked) && settled.round === picked.round && answer.error;
  // The first answer is still to come: said on screen only, so that a screen
  // reader hears the answer and nothing before it.
  const waiting = !isNothing(picked) && !failed && !totals;
  let line = failed || waiting ? "" : "Select transactions to add them up.";
  let notAdded = 0;
  if (!isNothing(picked) && !failed && totals && totals.count > 0) {
    line = [
      `${totals.everything ? "All " : ""}${count(totals.count)} selected`,
      ...totals.totals.map((t) => formatMoney(t.total, { currency: t.currency })),
    ].join(" · ");
    notAdded = totals.without_amount;
  }
  return (
    <div
      role="group"
      aria-label="Selection"
      className="sticky top-[calc(3.5rem+1px)] z-10 flex flex-wrap items-center gap-x-3 gap-y-2 border-b border-border bg-card px-4 py-2 text-[13px] sm:px-6 lg:top-0"
    >
      {failed ? (
        <>
          <ErrorText>{`Could not add up the selection: ${failed.message}`}</ErrorText>
          <Button type="button" size="sm" variant="outline" onClick={() => void answer.refetch()}>
            Try again
          </Button>
        </>
      ) : null}
      {waiting && <span aria-hidden="true">Adding up…</span>}
      <p aria-live="polite" aria-atomic="true" className="tabular-nums text-foreground">
        {line}
        {notAdded > 0 && (
          <>
            {" · "}
            <Hint text={NOT_ADDED} focusable>
              <span>{count(notAdded)} not added</span>
            </Hint>
          </>
        )}
      </p>
      <span className="flex gap-2">
        <TagSelection request={selectionRequest(picked)} disabled={isNothing(picked)} />
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={total === 0}
          onClick={everything ? selection.clear : selection.selectAll}
        >
          {everything ? "Clear" : `Select All${total === undefined ? "" : ` ${count(total)}`}`}
        </Button>
        <Button type="button" size="sm" variant="outline" onClick={stop}>
          Done
        </Button>
      </span>
    </div>
  );
}
