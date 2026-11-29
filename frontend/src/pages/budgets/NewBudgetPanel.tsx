/* New budget (#706): a name, a start month and a starting point — spending
 * history (3, 6 or 12 months, prefilled from the suggest endpoint's
 * `suggested` values and editable before saving), a copy of another budget,
 * or blank. An inline panel like the page's other forms; the app has no
 * modal dialogs. */

import { useMemo, useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { api, errorDetail } from "../../lib/api";
import { formatMoney, moneyEditText, moneySign } from "../../lib/money";
import type { PathName } from "../../lib/names";
import { cn } from "../../lib/utils";
import { Button, Card, CardTitle, ErrorText, Input, Label, Table, Td, Th } from "../../components/ui";
import { QueryState } from "../../components/QueryState";
import { selectClass } from "../schedules/cadence";
import {
  basisLabel,
  firstDate,
  lineErrorText,
  monthLabel,
  type BudgetDetail,
  type BudgetLineIn,
  type BudgetOut,
  type Period,
  type SuggestionRow,
  type SuggestOut,
} from "./model";

export type StartingPoint = "history" | "copy" | "blank";

type Draft = { include: boolean; period: Period; amount: string };

/** The rows a history start offers, and which are ticked at first: each
 * category with a suggestion; the ones straight under a root ("Groceries"
 * under Expenses, with its children's spending included) are ticked, so the
 * new budget covers all the spending once and counts none twice. Ticking a
 * child as well makes it a sub-allocation of its parent. A root category
 * itself is ticked only when nothing under it has activity. */
export function historyDrafts(rows: SuggestionRow[]): Record<string, Draft> {
  const out: Record<string, Draft> = {};
  for (const row of rows) {
    if (!row.suggested) continue;
    const topLevel = row.depth === 2 || (row.depth === 1 && !row.rollup);
    out[row.category] = {
      include: topLevel && moneySign(row.suggested.amount) > 0,
      period: row.suggested.period,
      amount: moneyEditText(row.suggested.amount),
    };
  }
  return out;
}

export function NewBudgetPanel({
  budgets,
  ledgerToday,
  initialStart = "history",
  initialCopyFrom,
  name,
  onCreated,
  onCancel,
}: {
  budgets: BudgetOut[];
  ledgerToday: string;
  initialStart?: StartingPoint;
  initialCopyFrom?: string;
  name: PathName;
  onCreated: (budget: BudgetDetail) => void;
  onCancel: () => void;
}) {
  const unarchived = budgets.filter((b) => !b.archived_at);
  const [title, setTitle] = useState("");
  const [chosenStart, setChosenStart] = useState<string | null>(null);
  const [start, setStart] = useState<StartingPoint>(initialStart);
  const [lookback, setLookback] = useState<3 | 6 | 12>(12);
  const [copyFrom, setCopyFrom] = useState(initialCopyFrom ?? unarchived[0]?.id ?? "");
  // A copy starts when its source does (as the server's default), so the two
  // compare month for month; choosing a month overrides it.
  const source = start === "copy" ? unarchived.find((b) => b.id === copyFrom) : undefined;
  const startMonth = chosenStart ?? source?.starts_on.slice(0, 7) ?? ledgerToday.slice(0, 7);
  const setStartMonth = (value: string) => setChosenStart(value);
  const [activate, setActivate] = useState(!budgets.some((b) => b.is_active));
  const [drafts, setDrafts] = useState<Record<string, Record<string, Draft>>>({});
  const [nameError, setNameError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const suggest = useQuery({
    queryKey: ["budgets", "suggest", lookback],
    enabled: start === "history",
    queryFn: async () => {
      const { data, error: err } = await api.GET("/budgets/suggest", {
        params: { query: { lookback_months: lookback } },
      });
      if (err) throw new Error(errorDetail(err));
      return data as SuggestOut;
    },
  });
  // Edits are kept per lookback, so switching back and forth loses nothing.
  const initial = useMemo(() => (suggest.data ? historyDrafts(suggest.data.rows) : {}), [suggest.data]);
  const current = { ...initial, ...(drafts[lookback] ?? {}) };
  const setDraft = (category: string, change: Partial<Draft>) =>
    setDrafts((all) => ({
      ...all,
      [lookback]: { ...(all[lookback] ?? {}), [category]: { ...current[category], ...change } },
    }));

  const rows = (suggest.data?.rows ?? [])
    .filter((r) => r.suggested)
    .sort((a, b) => (a.kind === b.kind ? a.category.localeCompare(b.category) : a.kind === "expense" ? -1 : 1));
  const chosen = rows.filter((r) => current[r.category]?.include);

  const create = useMutation({
    mutationFn: async () => {
      const lines: BudgetLineIn[] =
        start === "history"
          ? chosen.map((r) => ({
              category: r.category,
              period: current[r.category].period,
              amount: current[r.category].amount.trim(),
              // From the budget's first month (a yearly line from that
              // year), not the server's default of the current month.
              effective_from: firstDate(current[r.category].period, `${startMonth}-01`),
              remove: false,
            }))
          : [];
      const { data, error: err, response } = await api.POST("/budgets", {
        body: {
          name: title.trim(),
          starts_on: `${startMonth}-01`,
          activate,
          ...(start === "copy" ? { copy_from: copyFrom } : {}),
          ...(lines.length ? { lines } : {}),
        },
      });
      if (err) {
        const detail = errorDetail(err);
        if (response.status === 409) throw Object.assign(new Error(detail), { field: "name" });
        throw new Error(detail);
      }
      return data as BudgetDetail;
    },
    onSuccess: onCreated,
    onError: (e: Error & { field?: string }) => {
      if (e.field === "name") {
        setNameError(e.message);
        setError(null);
      } else {
        setNameError(null);
        setError(lineErrorText(e.message, name));
      }
    },
  });

  const submit = () => {
    setNameError(null);
    setError(null);
    if (!title.trim()) return setNameError("Give the budget a name.");
    if (!/^\d{4}-\d{2}$/.test(startMonth)) return setError("Choose the month the budget starts.");
    if (start === "copy" && !copyFrom) return setError("Choose the budget to copy.");
    if (start === "history" && chosen.some((r) => !current[r.category].amount.trim()))
      return setError("Every ticked category needs an amount.");
    create.mutate();
  };

  return (
    <Card role="region" aria-label="New budget">
      <CardTitle>New budget</CardTitle>
      <div className="grid gap-4 sm:grid-cols-2">
        <div>
          <Label htmlFor="budget-name">Name</Label>
          <Input
            id="budget-name"
            className="mt-1"
            value={title}
            maxLength={200}
            placeholder="Household budget"
            aria-invalid={nameError ? true : undefined}
            onChange={(e) => setTitle(e.target.value)}
          />
          <ErrorText>{nameError}</ErrorText>
        </div>
        <div>
          <Label htmlFor="budget-start">Starts</Label>
          <Input
            id="budget-start"
            type="month"
            className="mt-1"
            value={startMonth}
            onChange={(e) => setStartMonth(e.target.value)}
          />
          <p className="mt-1 text-xs text-muted-foreground">
            Monthly lines have no budget before {/^\d{4}-\d{2}$/.test(startMonth) ? monthLabel(startMonth) : "it"}.
          </p>
        </div>
      </div>

      <fieldset className="mt-5">
        <legend className="text-sm font-medium">Start from</legend>
        <div className="mt-2 flex flex-col gap-2 sm:flex-row sm:flex-wrap sm:gap-5">
          {(
            [
              ["history", "Spending history"],
              ["copy", "A copy of another budget"],
              ["blank", "Blank"],
            ] as const
          ).map(([value, label]) => (
            <label key={value} className="inline-flex items-center gap-2 text-sm">
              <input
                type="radio"
                name="budget-start-from"
                value={value}
                checked={start === value}
                disabled={value === "copy" && unarchived.length === 0}
                onChange={() => setStart(value)}
              />
              {label}
            </label>
          ))}
        </div>
      </fieldset>

      {start === "history" && (
        <div className="mt-4">
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <label htmlFor="budget-lookback">Typical amounts from the last</label>
            <select
              id="budget-lookback"
              className={selectClass}
              value={lookback}
              onChange={(e) => setLookback(Number(e.target.value) as 3 | 6 | 12)}
            >
              <option value={3}>3 months</option>
              <option value={6}>6 months</option>
              <option value={12}>12 months</option>
            </select>
          </div>
          <p className="mt-1 text-xs text-muted-foreground">
            Purser suggests a typical month for regular spending and a yearly amount for spending that happens only
            a few times a year. Change any amount, or untick a category, before creating the budget.
          </p>
          <div className="mt-3">
            <QueryState
              query={suggest}
              what="spending history"
              isEmpty={(data) => data.rows.every((r) => !r.suggested)}
              empty="No complete months of spending yet, so there is nothing to suggest. Start blank instead, or come back after a month of activity."
            >
              {(data) => (
                <>
                  <p className="mb-2 text-xs text-muted-foreground">
                    {data.months < data.lookback_months
                      ? `Only ${data.months} complete month${data.months === 1 ? "" : "s"} of history so far.`
                      : `From ${data.months} complete months.`}{" "}
                    {chosen.length} of {rows.length} categories ticked.
                  </p>
                  <div className="max-h-[32rem] overflow-y-auto rounded-md border border-border">
                    <Table>
                      <thead>
                        <tr>
                          <Th className="w-8 px-2 sm:px-3">
                            <span className="sr-only">Include</span>
                          </Th>
                          <Th className="px-2 sm:px-3">Category</Th>
                          <Th className="px-2 sm:px-3">Period</Th>
                          <Th className="px-2 text-right sm:px-3">Amount</Th>
                          <Th className="hidden sm:table-cell">Based on</Th>
                        </tr>
                      </thead>
                      {(["expense", "income"] as const).map((kind) => {
                        const group = rows.filter((r) => r.kind === kind);
                        if (group.length === 0) return null;
                        const title = kind === "expense" ? "Spending" : "Income";
                        return (
                          <tbody key={kind} aria-label={title}>
                            <tr>
                              <th colSpan={5} scope="colgroup" className="px-2 pb-1 pt-3 text-left text-xs font-semibold uppercase tracking-wide text-muted-foreground sm:px-3">
                                {title}
                              </th>
                            </tr>
                            {group.map((row) => {
                              const d = current[row.category];
                              const label = name(row.category);
                              const s = row.suggested!;
                              return (
                                <tr key={row.category} className={cn(!d.include && "text-muted-foreground")}>
                                  <Td className="px-2 sm:px-3">
                                    <input
                                      type="checkbox"
                                      aria-label={`Include ${label}`}
                                      checked={d.include}
                                      onChange={(e) => setDraft(row.category, { include: e.target.checked })}
                                    />
                                  </Td>
                                  <Td className="px-2 sm:px-3" style={{ paddingLeft: `${8 + Math.max(0, row.depth - 2) * 14}px` }}>
                                    {label}
                                  </Td>
                                  <Td className="px-2 sm:px-3">
                                    <select
                                      className={cn(selectClass, "h-8 px-1 text-xs")}
                                      aria-label={`Period for ${label}`}
                                      value={d.period}
                                      onChange={(e) => setDraft(row.category, { period: e.target.value as Period })}
                                    >
                                      <option value="monthly">Monthly</option>
                                      <option value="yearly">Yearly</option>
                                    </select>
                                  </Td>
                                  <Td className="px-2 text-right sm:px-3">
                                    <Input
                                      className="ml-auto h-8 w-20 px-2 text-right font-mono sm:w-24"
                                      inputMode="decimal"
                                      aria-label={`Amount for ${label}`}
                                      value={d.amount}
                                      onChange={(e) => setDraft(row.category, { amount: e.target.value })}
                                    />
                                  </Td>
                                  <Td className="hidden text-xs text-muted-foreground sm:table-cell">
                                    {basisLabel(s.basis)}
                                    {s.basis === "median_month" &&
                                      row.low !== row.high &&
                                      ` (months ranged ${formatMoney(row.low)} to ${formatMoney(row.high)})`}
                                  </Td>
                                </tr>
                              );
                            })}
                          </tbody>
                        );
                      })}
                    </Table>
                  </div>
                </>
              )}
            </QueryState>
          </div>
        </div>
      )}

      {start === "copy" && (
        <div className="mt-4 text-sm">
          <label htmlFor="budget-copy-from" className="mr-2">
            Copy
          </label>
          <select
            id="budget-copy-from"
            className={selectClass}
            value={copyFrom}
            onChange={(e) => setCopyFrom(e.target.value)}
          >
            {unarchived.map((b) => (
              <option key={b.id} value={b.id}>
                {b.name}
                {b.is_active ? " (active)" : ""}
              </option>
            ))}
          </select>
          <p className="mt-1 text-xs text-muted-foreground">
            The copy starts when that budget does, so the two compare month for month; choose another start month to
            begin later. Every line comes across with the amount it has in the start month. The copy is a separate
            budget.
          </p>
        </div>
      )}

      {start === "blank" && (
        <p className="mt-4 text-sm text-muted-foreground">The budget starts with no lines; add categories once it exists.</p>
      )}

      <label className="mt-5 flex items-center gap-2 text-sm">
        <input type="checkbox" checked={activate} onChange={(e) => setActivate(e.target.checked)} />
        Make it the active budget
      </label>

      <div className="mt-4 flex flex-wrap gap-2">
        <Button disabled={create.isPending} onClick={submit}>
          Create budget
        </Button>
        <Button variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
      </div>
      <ErrorText>{error}</ErrorText>
    </Card>
  );
}
