/** The "Split" box of the schedule form (#1079, decision 189): the lines a
 * matched bank transaction is split into, written as a split's lines are (a
 * category or a `[Account]` target, an amount in the schedule's sign, a
 * memo, tags of its own), and what happens when the bank amount differs from their total.
 * "Use a transaction's split" copies one of the payee's recent splits on the
 * schedule's account. The occurrence itself stays
 * one row in the schedule's category, so nothing here changes the forecast.
 *
 * Money stays a decimal string; totals are exact integer arithmetic on
 * ten-thousandths (`toUnits`), never a float. */

import { useEffect, useId, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, errorDetail } from "../../lib/api";
import CategorySelect from "../../components/CategorySelect";
import { TagsField } from "../../components/TagsField";
import { DifferenceLineControl, fromUnits, toUnits } from "../../components/SplitEditor";
import { Button, ErrorText, Input, Label } from "../../components/ui";
import { formatDate } from "../../lib/dates";
import { formatMoney, moneySign } from "../../lib/money";
import { accountNamesQuery, usePathNames } from "../../lib/names";
import { tagIds, type TagBrief } from "../../lib/tags";
import { selectClass } from "./cadence";

export type ScheduleLine = {
  /** Keeps the row's fields its own when another line is removed. */
  key?: number;
  category: string;
  amount: string;
  memo: string;
  takesDifference?: boolean;
  fromLoanTerms?: boolean;
  /** Put on the line of each transaction's split (#1728). */
  tags?: readonly TagBrief[];
};

let nextKey = 1;
export const scheduleLine = (over: Partial<ScheduleLine> = {}): ScheduleLine => ({
  key: nextKey++,
  category: "",
  amount: "",
  memo: "",
  ...over,
});
export type OnDifference = "line" | "category" | "uncategorized" | "ask";

export type LinesState = {
  lines: ScheduleLine[];
  /** "" on a new split nobody chose for: the server's default (decision 492),
   * which `shownRule` names. */
  on_difference: OnDifference | "";
  /** line: a line's target ("" = the largest line); category: a category path. */
  difference_target: string;
};

/** The rule the form shows. Left alone, a new split leaves the difference
 * uncategorized; a marked line or a loan payment puts it on a line. */
export function shownRule(state: LinesState, paysLoan: boolean): OnDifference {
  if (state.on_difference) return state.on_difference;
  return paysLoan || state.lines.some((l) => l.takesDifference || l.fromLoanTerms)
    ? "line"
    : "uncategorized";
}

/** Lines that can be sent: none, or two or more each with a target and a
 * non-zero amount. */
export function linesProblem(state: LinesState): string | null {
  if (state.lines.length === 0) return null;
  if (state.lines.length < 2) return "A split needs two or more lines.";
  if (state.lines.some((l) => !l.category || !toUnits(l.amount))) {
    return "Each line needs a category or account and an amount.";
  }
  const marked = state.lines.filter((l) => l.fromLoanTerms);
  if (marked.length && (marked.length !== 2 || marked.filter((l) => l.category.startsWith("[")).length !== 1)) {
    return "Mark the loan account and its interest category.";
  }
  if (state.on_difference === "category" && !state.difference_target) {
    return "Choose the category the difference goes to.";
  }
  return null;
}

/** What the form sends for the lines and the difference rule. */
export function linesBody(state: LinesState) {
  return {
    lines: state.lines.map((l) => ({
      category: l.category,
      amount: l.amount.trim(),
      memo: l.memo.trim() || null,
      ...(l.takesDifference && (state.on_difference || "line") === "line"
        ? { takes_difference: true }
        : {}),
      ...(l.fromLoanTerms ? { from_loan_terms: true } : {}),
      tags: tagIds(l.tags ?? []),
    })),
    ...(state.on_difference
      ? {
          on_difference: state.on_difference,
          difference_target:
            ["ask", "uncategorized"].includes(state.on_difference) || state.difference_target === ""
              ? null
              : state.difference_target,
        }
      : {}),
  };
}

function total(lines: ScheduleLine[]): bigint {
  return lines.reduce((sum, l) => sum + (toUnits(l.amount) ?? 0n), 0n);
}

const DIFFERENCE_LABELS: Record<OnDifference, string> = {
  uncategorized: "Leave it uncategorized",
  line: "Add it to a line",
  category: "Put it in its own category",
  ask: "Ask me",
};

function TransactionPicker({
  account,
  payee,
  onPick,
}: {
  account: string;
  payee: string;
  onPick: (lines: ScheduleLine[]) => void;
}) {
  const pathName = usePathNames();
  const [error, setError] = useState<string | null>(null);
  const recent = useQuery({
    queryKey: ["schedule-lines-from", account, payee],
    queryFn: async () => {
      const { data, error: err } = await api.GET("/transactions", {
        params: { query: { account, payee: payee || undefined, limit: 50 } },
      });
      if (err) throw new Error(errorDetail(err));
      return (data?.items ?? []).filter((t) => (t.split_lines ?? 0) > 0);
    },
  });
  const pick = async (id: string) => {
    const { data, error: err } = await api.GET("/transactions/{tx_id}", {
      params: { path: { tx_id: id } },
    });
    if (err || !data?.split) {
      setError(err ? errorDetail(err) : "That transaction is no longer a split.");
      return;
    }
    onPick(
      data.split.lines.map((l) =>
        scheduleLine({
          category: l.target, amount: l.amount, memo: l.memo ?? "",
          takesDifference: l.takes_difference, tags: l.tags,
        }),
      ),
    );
  };
  if (recent.isLoading) return <p className="text-xs text-muted-foreground">Looking for splits…</p>;
  const rows = recent.data ?? [];
  if (rows.length === 0) {
    return (
      <p className="text-xs text-muted-foreground">
        No split transactions{payee ? ` from ${payee}` : ""} on {pathName(account)} yet.
      </p>
    );
  }
  return (
    <div>
      <ul className="space-y-1 text-xs">
        {rows.map((t) => (
          <li key={t.id}>
            <button type="button" className="underline" onClick={() => pick(t.id)}>
              {formatDate(t.date)} · {formatMoney(t.amount)} · {t.split_lines} lines
            </button>
          </li>
        ))}
      </ul>
      {error && <ErrorText>{error}</ErrorText>}
    </div>
  );
}

export default function ScheduleLines({
  state,
  onChange,
  account,
  payee,
  amount,
  amountType,
}: {
  state: LinesState;
  onChange: (state: LinesState) => void;
  account: string;
  payee: string;
  /** The schedule's amount, as the form holds it. */
  amount: string;
  amountType: "fixed" | "estimated";
}) {
  const id = useId();
  const [open, setOpen] = useState(state.lines.length > 0);
  const [picking, setPicking] = useState(false);
  // "Remove split" goes with the box, so focus moves to the button that opens it.
  const opener = useRef<HTMLButtonElement>(null);
  const removed = useRef(false);
  useEffect(() => {
    if (open || !removed.current) return;
    removed.current = false;
    opener.current?.focus();
  }, [open]);
  const accounts = useQuery({ ...accountNamesQuery, enabled: open });
  const lines = state.lines;
  const loanTargets = new Set(accounts.data?.filter((item) => item.type === "loan").map((item) => `[${item.path}]`));
  const hasLoanLine = lines.some((line) => loanTargets.has(line.category));
  const rule = shownRule(state, hasLoanLine);
  const setLines = (next: ScheduleLine[]) => {
    const targets = new Set(next.map((l) => l.category));
    const keep =
      rule !== "line" || targets.has(state.difference_target)
        ? state.difference_target
        : "";
    onChange({ ...state, lines: next, difference_target: keep });
  };
  const setLine = (i: number, over: Partial<ScheduleLine>) =>
    setLines(lines.map((l, j) => (j === i ? { ...l, ...over } : l)));

  if (!open) {
    return (
      <div>
        <Button
          ref={opener}
          type="button"
          variant="outline"
          size="sm"
          onClick={() => {
            setOpen(true);
            if (lines.length === 0) setLines([scheduleLine(), scheduleLine()]);
          }}
        >
          Split…
        </Button>
      </div>
    );
  }

  const sum = total(lines);
  const expected = toUnits(amount);
  const problem = linesProblem(state);
  return (
    <fieldset className="min-w-0 rounded-lg border border-border p-3">
      <legend className="px-1 text-sm font-medium">Split</legend>
      <p className="text-xs text-muted-foreground">
        When the bank transaction is matched, it is split into these lines.
      </p>
      {lines.some((l) => l.fromLoanTerms) && (
        <p className="mt-1 text-xs text-muted-foreground">
          Mark the loan account and its interest category. Their amounts set the payment toward
          the loan. Purser calculates the split when the occurrence enters.
        </p>
      )}
      {/* Fixed widths: a field of tags would take the amount's and the memo's room. */}
      <table className="mt-2 block w-full text-sm sm:table sm:table-fixed">
        <thead className="hidden sm:table-header-group">
          <tr className="text-left text-xs text-muted-foreground">
            <th className="w-1/4 font-normal">Category or account</th>
            <th className="w-26 font-normal">Amount</th>
            <th className="w-1/5 font-normal">Memo</th>
            <th className="font-normal">Tags</th>
            <th className="w-11" />
          </tr>
        </thead>
        <tbody className="block sm:table-row-group">
          {lines.map((l, i) => (
            <tr key={l.key ?? `line-${i}`} className="grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto] items-end gap-2 py-2 sm:table-row sm:align-top">
              <td className="col-span-3 min-w-0 sm:py-1 sm:pr-2">
                <CategorySelect
                  id={`${id}-line-${i}`}
                  aria-label={`Line ${i + 1} category or account`}
                  className="w-full min-w-0"
                  value={l.category}
                  currentAccountPath={account}
                  direction={moneySign(l.amount) > 0 ? "credit" : "debit"}
                  onChange={(v) => setLine(i, {
                    category: v, takesDifference: !v.startsWith("[") && l.takesDifference,
                  })}
                />
                {(l.fromLoanTerms || (hasLoanLine && l.category && (!l.category.startsWith("[") || loanTargets.has(l.category)))) && (
                  <label className="mt-1 flex items-center gap-1.5 text-xs text-muted-foreground">
                    <input
                      type="checkbox"
                      aria-label={`Line ${i + 1} from the loan's terms`}
                      checked={!!l.fromLoanTerms}
                      onChange={(e) => setLine(i, { fromLoanTerms: e.target.checked })}
                    />
                    From the loan's terms
                  </label>
                )}
                {rule === "line" && l.category && !l.category.startsWith("[") && (
                  <DifferenceLineControl
                    label="Takes the difference"
                    checked={!!l.takesDifference}
                    onChange={(checked) => onChange({
                      ...state,
                      lines: lines.map((item, index) => ({
                        ...item, takesDifference: index === i && checked,
                      })),
                      difference_target: "",
                    })}
                  />
                )}
              </td>
              <td className="min-w-0 sm:py-1 sm:pr-2">
                <label htmlFor={`${id}-line-${i}-amount`} className="text-xs text-muted-foreground sm:hidden">Amount</label>
                <Input
                  id={`${id}-line-${i}-amount`}
                  aria-label={`Line ${i + 1} amount`}
                  inputMode="decimal"
                  value={l.amount}
                  onChange={(e) => setLine(i, { amount: e.target.value })}
                />
              </td>
              <td className="min-w-0 sm:py-1 sm:pr-2">
                <label htmlFor={`${id}-line-${i}-memo`} className="text-xs text-muted-foreground sm:hidden">Memo</label>
                <Input
                  id={`${id}-line-${i}-memo`}
                  aria-label={`Line ${i + 1} memo`}
                  value={l.memo}
                  maxLength={500}
                  onChange={(e) => setLine(i, { memo: e.target.value })}
                />
              </td>
              <td className="col-span-3 row-start-3 min-w-0 sm:py-1 sm:pr-2">
                <TagsField
                  label={`Line ${i + 1} tags`}
                  showLabel={false}
                  placeholder="Tags"
                  boxClassName="text-xs"
                  value={l.tags ?? []}
                  onChange={(tags) => setLine(i, { tags })}
                />
              </td>
              <td className="sm:py-1">
                <Button
                  variant="ghost"
                  aria-label={`Remove line ${i + 1}`}
                  onClick={() => setLines(lines.filter((_, j) => j !== i))}
                >
                  ✕
                </Button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={() => setLines([...lines, scheduleLine()])}
        >
          Add a line
        </Button>
        <Button type="button" variant="outline" size="sm" onClick={() => setPicking((p) => !p)}>
          Use a transaction's split…
        </Button>
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={() => {
            setLines([]);
            setPicking(false);
            removed.current = true;
            setOpen(false);
          }}
        >
          Remove split
        </Button>
      </div>
      {picking && (
        <div className="mt-2">
          <TransactionPicker
            account={account}
            payee={payee}
            onPick={(picked) => {
              setLines(picked);
              setPicking(false);
            }}
          />
        </div>
      )}
      {lines.length > 0 && (
        <p className="mt-2 text-xs text-muted-foreground" role="status">
          The lines add up to {formatMoney(fromUnits(sum))}
          {expected !== null && expected !== sum
            ? amountType === "estimated"
              ? `; the schedule expects about ${formatMoney(fromUnits(expected))}.`
              : `; the schedule expects ${formatMoney(fromUnits(expected))}.`
            : "."}
        </p>
      )}
      {lines.length > 0 && (
        <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-2">
          <div>
            <Label htmlFor={`${id}-on-difference`}>When the amount differs</Label>
            <select
              id={`${id}-on-difference`}
              className={`${selectClass} w-full`}
              value={rule}
              onChange={(e) =>
                onChange({
                  ...state,
                  on_difference: e.target.value as OnDifference,
                  difference_target: "",
                })
              }
            >
              {(Object.keys(DIFFERENCE_LABELS) as OnDifference[]).map((k) => (
                <option key={k} value={k}>
                  {DIFFERENCE_LABELS[k]}
                </option>
              ))}
            </select>
          </div>
          {rule === "uncategorized" && (
            <p className="text-xs text-muted-foreground">
              The difference gets its own line with no category, and the transaction asks for review.
            </p>
          )}
          {rule === "line" && (
            <p className="text-xs text-muted-foreground">
              {!state.on_difference && lines.some((l) => l.fromLoanTerms)
                ? "The interest line takes the difference when you leave every line unmarked."
                : "The largest category line in the transaction's direction takes the difference when you leave every line unmarked."}
            </p>
          )}
          {rule === "category" && (
            <div>
              <Label htmlFor={`${id}-difference-category`}>Category for the difference</Label>
              <CategorySelect
                id={`${id}-difference-category`}
                value={state.difference_target}
                currentAccountPath={account}
                transfers={false}
                direction={moneySign(amount) > 0 ? "credit" : "debit"}
                onChange={(v) => onChange({ ...state, difference_target: v })}
              />
            </div>
          )}
          {rule === "ask" && (
            <p className="text-xs text-muted-foreground">
              Nothing is split on its own when the amount differs: you get a card with these lines and
              the difference, to accept or edit.
            </p>
          )}
        </div>
      )}
      {problem && <ErrorText>{problem}</ErrorText>}
    </fieldset>
  );
}
