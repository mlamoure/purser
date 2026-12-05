/** The "Lines" section of the schedule form (#1079, decision 189): the split
 * lines a settled occurrence's bank row is divided into, written as a
 * split's lines are (a category or a `[Account]` target, an amount in the
 * schedule's sign, a memo), and what happens when the bank amount differs
 * from their total. "Use a transaction's lines" copies one of the payee's
 * recent split rows on the schedule's account. The occurrence itself stays
 * one row in the schedule's category, so nothing here changes the forecast.
 *
 * Money stays a decimal string; totals are exact integer arithmetic on
 * ten-thousandths (`toUnits`), never a float. */

import { useId, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, errorDetail } from "../../lib/api";
import CategorySelect from "../../components/CategorySelect";
import { fromUnits, toUnits } from "../../components/SplitEditor";
import { Button, ErrorText, Input, Label } from "../../components/ui";
import { formatDate } from "../../lib/dates";
import { formatMoney, moneySign } from "../../lib/money";
import { usePathNames } from "../../lib/names";
import { selectClass } from "./cadence";

export type ScheduleLine = { category: string; amount: string; memo: string };
export type OnDifference = "line" | "category" | "ask";

export type LinesState = {
  lines: ScheduleLine[];
  on_difference: OnDifference;
  /** line: a line's target ("" = the largest line); category: a category path. */
  difference_target: string;
};

/** Lines that can be sent: none, or two or more each with a target and a
 * non-zero amount. */
export function linesProblem(state: LinesState): string | null {
  if (state.lines.length === 0) return null;
  if (state.lines.length < 2) return "A split needs two or more lines.";
  if (state.lines.some((l) => !l.category || !toUnits(l.amount))) {
    return "Each line needs a category or account and an amount.";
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
    })),
    on_difference: state.on_difference,
    difference_target:
      state.on_difference === "ask" || state.difference_target === ""
        ? null
        : state.difference_target,
  };
}

function total(lines: ScheduleLine[]): bigint {
  return lines.reduce((sum, l) => sum + (toUnits(l.amount) ?? 0n), 0n);
}

const DIFFERENCE_LABELS: Record<OnDifference, string> = {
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
      data.split.lines.map((l) => ({ category: l.target, amount: l.amount, memo: l.memo ?? "" })),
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
  const pathName = usePathNames();
  const [open, setOpen] = useState(state.lines.length > 0);
  const [picking, setPicking] = useState(false);
  const lines = state.lines;
  const setLines = (next: ScheduleLine[]) => {
    const targets = new Set(next.map((l) => l.category));
    const keep =
      state.on_difference !== "line" || targets.has(state.difference_target)
        ? state.difference_target
        : "";
    onChange({ ...state, lines: next, difference_target: keep });
  };
  const setLine = (i: number, over: Partial<ScheduleLine>) =>
    setLines(lines.map((l, j) => (j === i ? { ...l, ...over } : l)));

  if (!open) {
    return (
      <div className="md:col-span-3">
        <Button
          variant="ghost"
          onClick={() => {
            setOpen(true);
            if (lines.length === 0) {
              setLines([
                { category: "", amount: "", memo: "" },
                { category: "", amount: "", memo: "" },
              ]);
            }
          }}
        >
          Split into lines…
        </Button>
      </div>
    );
  }

  const sum = total(lines);
  const expected = toUnits(amount);
  const problem = linesProblem(state);
  return (
    <fieldset className="md:col-span-3 rounded-lg border border-border p-3">
      <legend className="px-1 text-sm font-medium">Lines</legend>
      <p className="text-xs text-muted-foreground">
        When an occurrence settles, its bank row is split into these lines. The occurrence itself
        stays one row in the category above.
      </p>
      <table className="mt-2 w-full text-sm">
        <thead>
          <tr className="text-left text-xs text-muted-foreground">
            <th className="font-normal">Category or account</th>
            <th className="font-normal">Amount</th>
            <th className="font-normal">Memo</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {lines.map((l, i) => (
            <tr key={i}>
              <td className="pr-2">
                <CategorySelect
                  id={`${id}-line-${i}`}
                  aria-label={`Line ${i + 1} category or account`}
                  value={l.category}
                  currentAccountPath={account}
                  direction={moneySign(l.amount) > 0 ? "credit" : "debit"}
                  onChange={(v) => setLine(i, { category: v })}
                />
              </td>
              <td className="pr-2">
                <Input
                  aria-label={`Line ${i + 1} amount`}
                  inputMode="decimal"
                  value={l.amount}
                  onChange={(e) => setLine(i, { amount: e.target.value })}
                />
              </td>
              <td className="pr-2">
                <Input
                  aria-label={`Line ${i + 1} memo`}
                  value={l.memo}
                  maxLength={500}
                  onChange={(e) => setLine(i, { memo: e.target.value })}
                />
              </td>
              <td>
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
        <Button variant="ghost" onClick={() => setLines([...lines, { category: "", amount: "", memo: "" }])}>
          Add line
        </Button>
        <Button variant="ghost" onClick={() => setPicking((p) => !p)}>
          Use a transaction's lines…
        </Button>
        {lines.length > 0 && (
          <Button variant="ghost" onClick={() => setLines([])}>
            Remove all lines
          </Button>
        )}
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
              value={state.on_difference}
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
          {state.on_difference === "line" && (
            <div>
              <Label htmlFor={`${id}-difference-line`}>Line that takes it</Label>
              <select
                id={`${id}-difference-line`}
                className={`${selectClass} w-full`}
                value={state.difference_target}
                onChange={(e) => onChange({ ...state, difference_target: e.target.value })}
              >
                <option value="">The largest line</option>
                {[...new Set(lines.map((l) => l.category).filter(Boolean))].map((t) => (
                  <option key={t} value={t}>
                    {/^\[.*\]$/.test(t) ? `To ${pathName(t.slice(1, -1))}` : pathName(t)}
                  </option>
                ))}
              </select>
            </div>
          )}
          {state.on_difference === "category" && (
            <div>
              <Label htmlFor={`${id}-difference-category`}>Category for the difference</Label>
              <CategorySelect
                id={`${id}-difference-category`}
                value={state.difference_target}
                currentAccountPath={account}
                direction={moneySign(amount) > 0 ? "credit" : "debit"}
                onChange={(v) => onChange({ ...state, difference_target: v })}
              />
            </div>
          )}
          {state.on_difference === "ask" && (
            <p className="text-xs text-muted-foreground">
              Nothing is split on its own when the amount differs: the row gets a split card with
              these lines and the difference, to accept or edit.
            </p>
          )}
        </div>
      )}
      {problem && <ErrorText>{problem}</ErrorText>}
    </fieldset>
  );
}
