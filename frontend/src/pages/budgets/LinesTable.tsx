/* The Budgets page's lines table (#706): every line of the budget in
 * category-tree order — spending, income, and in month view the yearly lines
 * in their own section — with its budget (edited in place), actual, what is
 * left and the year-to-date variance; "everything else" rows for parents
 * with sub-allocations, the spending outside the budget, a per-line expander
 * for seasonal amounts and removing the line, and adding a line. It is also the chart's
 * accessible equivalent: every amount the chart draws is here as text.
 *
 * Edits apply from the period on screen (`applyDate`): viewing another month
 * prefills the version in effect then and dates the change from it. A line
 * judged on its own apart from its ancestor (another period: carved out), or
 * one that counts only part of the period, says so under its name. */

import { Fragment, useState, type KeyboardEvent } from "react";
import { useMutation } from "@tanstack/react-query";
import { Check, ChevronDown, Trash2, X } from "lucide-react";
import { api, errorDetail } from "../../lib/api";
import { absMoney, formatMoney, moneyEditText, moneySign } from "../../lib/money";
import type { PathName } from "../../lib/names";
import { cn } from "../../lib/utils";
import CategorySelect from "../../components/CategorySelect";
import { Explainer, Hint } from "../../components/Tooltip";
import { Badge, Button, ErrorText, Input, Table, Td, Th } from "../../components/ui";
import { selectClass } from "../schedules/cadence";
import {
  amountEntries,
  applyDate,
  firstDate,
  lineErrorText,
  MONTH_SHORT,
  monthLabel,
  PERIOD_LABELS,
  stateLabel,
  treeRows,
  varianceWord,
  type ApplyFrom,
  type BudgetDetail,
  type BudgetLine,
  type BudgetLineIn,
  type BudgetStatus,
  type Period,
  type StatusLine,
  type ViewMode,
  versionOn,
} from "./model";

const WIDE = "hidden sm:table-cell";
/** The period column needs the most room and the least: yearly lines have
 * their own section in month view, so it shows from lg up only. */
const PERIOD_COL = "hidden lg:table-cell";
const MONEY = "whitespace-nowrap px-2 text-right text-xs sm:px-3 sm:text-sm";

/** Below sm the Actual column folds under the budget, so a phone shows
 * category, budget (with actual), left and the expander without scrolling. */
function PhoneActual({ value, kind }: { value: string; kind?: "expense" | "income" }) {
  return (
    <span className="block whitespace-normal text-xs font-normal text-muted-foreground sm:hidden">
      {kind === "income" ? "received" : "spent"} <span className="whitespace-nowrap">{formatMoney(value)}</span>
    </span>
  );
}

type Section = {
  key: string;
  title: string;
  /** A few words under the heading. */
  note?: string;
  lines: StatusLine[];
  total?: { label: string; budget: string; actual: string; left: string };
  unbudgeted?: boolean;
};

/** The sections the table shows for a status payload. */
export function sections(status: BudgetStatus, mode: ViewMode): Section[] {
  const spending = status.lines.filter((l) => l.kind === "expense");
  const income = status.lines.filter((l) => l.kind === "income");
  const out: Section[] = [
    {
      key: "spending",
      title: "Spending",
      lines: spending,
      total: spending.length
        ? { label: "Total spending", ...pick(status.totals.expense) }
        : undefined,
      unbudgeted: true,
    },
  ];
  if (income.length)
    out.push({ key: "income", title: "Income", lines: income, total: { label: "Total income", ...pick(status.totals.income) } });
  if (mode === "month" && status.yearly_lines.length)
    out.push({
      key: "yearly",
      title: "Yearly lines",
      note: "Judged on the whole year: amounts run from January 1 to the end of this month.",
      lines: status.yearly_lines,
    });
  return out;
}

const pick = (side: { budget: string; actual: string; left: string }) => ({
  budget: side.budget,
  actual: side.actual,
  left: side.left,
});

/** What is left; below zero is the danger colour for spending only (income
 * above plan is good news). */
function LeftAmount({ value, perDay, kind }: { value: string; perDay?: string | null; kind?: "expense" | "income" }) {
  return (
    <>
      <span className={moneySign(value) < 0 && kind !== "income" ? "text-destructive" : undefined}>{formatMoney(value)}</span>
      {perDay != null && (
        <span className="block whitespace-normal text-xs font-normal text-muted-foreground">
          <span className="whitespace-nowrap">{formatMoney(perDay)}</span> a day
        </span>
      )}
    </>
  );
}

function YtdText({ line }: { line: StatusLine }) {
  if (!line.ytd) return null;
  const word = varianceWord(line.ytd.variance, line.kind);
  return (
    <span className={word === "over" ? "text-destructive" : "text-muted-foreground"}>
      {moneySign(line.ytd.variance) === 0 ? "On budget" : `${formatMoney(absMoney(line.ytd.variance))} ${word}`}
    </span>
  );
}

/** What a row says under its name: a carve-out, or counting only part of
 * the period (the coverage rule). */
function lineNotes(line: StatusLine, status: BudgetStatus, name: PathName): string[] {
  const notes: string[] = [];
  if (line.carved_from) notes.push(`Judged on its own, apart from ${name(line.carved_from)}`);
  if (line.carved_out?.length) notes.push(`Leaves out ${line.carved_out.map((p) => name(p)).join(", ")}`);
  if (line.covered_from) {
    const from = line.covered_from > status.start ? `from ${monthLabel(line.covered_from)}` : "";
    const to = line.covered_to && line.covered_to < status.end ? `to ${monthLabel(line.covered_to)}` : "";
    notes.push(`Counts ${[from, to].filter(Boolean).join(" ")} only`);
  }
  return notes;
}

export function LinesTable({
  budgetId,
  status,
  detail,
  mode,
  month,
  applyFrom,
  ledgerToday,
  name,
  onSaved,
}: {
  budgetId: string;
  status: BudgetStatus;
  /** The budget with every line version (GET /budgets/{id}?history=true). */
  detail: BudgetDetail;
  mode: ViewMode;
  /** The month on screen ("YYYY-MM"); in Year mode, a month of the year. */
  month: string;
  applyFrom: ApplyFrom;
  ledgerToday: string;
  name: PathName;
  onSaved: () => void;
}) {
  const [editing, setEditing] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [expanded, setExpanded] = useState<string | null>(null);
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [adding, setAdding] = useState<{ category: string; period: Period; amount: string }>({
    category: "",
    period: "monthly",
    amount: "",
  });

  // Upcoming lines (not started yet) can show when a later month is viewed.
  const lineFor = new Map([...(detail.upcoming_lines ?? []), ...detail.lines].map((l) => [l.category, l]));
  const startsOn = detail.starts_on;
  const ledgerMonth = ledgerToday.slice(0, 7);
  /** Where an edit to a line of `period` on screen is dated (null: the
   * server's default, the current period). */
  const from = (period: Period) => (applyFrom === "current" ? applyDate(period, mode, month, ledgerMonth, startsOn) : null);
  /** The version shown for editing: the one in effect in the viewed period. */
  const shown = (line: BudgetLine): BudgetLine => {
    const day = from(line.period as Period);
    const version = day ? versionOn(line, day) : null;
    return version && version.amount != null ? { ...line, ...version } : line;
  };
  const ytdShown = mode === "month";
  const columns = ytdShown ? 7 : 6;

  const save = useMutation({
    mutationFn: async ({ lines }: { key: string; lines: BudgetLineIn[] }) => {
      const { error } = await api.PUT("/budgets/{budget_id}/lines", {
        params: { path: { budget_id: budgetId } },
        body: { lines },
      });
      if (error) throw new Error(errorDetail(error));
    },
    onSuccess: (_data, { key }) => {
      setErrors((e) => {
        const next = { ...e };
        delete next[key];
        return next;
      });
      if (key === editing) setEditing(null);
      if (key === expanded || key === `seasonal:${expanded}`) setExpanded(null);
      if (key === "add") setAdding({ category: "", period: "monthly", amount: "" });
      onSaved();
    },
    onError: (e, { key }) => setErrors((prev) => ({ ...prev, [key]: lineErrorText(e.message, name) })),
  });

  const startEdit = (line: BudgetLine) => {
    const version = shown(line);
    setEditing(line.category);
    setDraft(version.amount != null ? moneyEditText(version.amount) : "");
  };
  const saveAmount = (line: BudgetLine) => {
    const amount = draft.trim();
    if (!amount) {
      setErrors((e) => ({ ...e, [line.category]: "Enter an amount (0 or more)." }));
      return;
    }
    save.mutate({
      key: line.category,
      lines: amountEntries(line, startsOn, applyFrom, amount, undefined, from(line.period as Period)),
    });
  };
  /** Remove a line. A monthly line ends from the month on screen; a yearly
   * line from January 1 of the year on screen (that year's target goes) or,
   * with `nextYear`, from the year after it (that year's target stays). */
  const remove = (line: BudgetLine, nextYear = false) => {
    const label = name(line.category);
    const period = line.period as Period;
    let effective: string | null = applyFrom === "start" ? firstDate(period, startsOn) : from(period);
    let when: string;
    if (applyFrom === "start") when = "? It goes from every month.";
    else if (period === "yearly") {
      const year = Number((effective ?? ledgerToday).slice(0, 4));
      if (nextYear) {
        effective = `${year + 1}-01-01`;
        when = ` from ${year + 1} on? It keeps its ${year} target.`;
      } else when = ` from ${year} on? Its ${year} target goes too; earlier years keep theirs.`;
    } else when = ` from ${monthLabel(effective ?? ledgerToday)} on? Earlier months keep it.`;
    if (!window.confirm(`Remove ${label} from this budget${when}`)) return;
    save.mutate({
      key: line.category,
      lines: [{ category: line.category, remove: true, ...(effective ? { effective_from: effective } : {}) }],
    });
  };
  /** The year a yearly line's removal starts in, for the button labels. */
  const removalYear = () => Number((from("yearly") ?? ledgerToday).slice(0, 4));

  const rowError = (key: string) =>
    errors[key] ? (
      <tr>
        <Td colSpan={columns} className="pt-0">
          <ErrorText>{errors[key]}</ErrorText>
        </Td>
      </tr>
    ) : null;

  const lineRow = (line: StatusLine, depth: number) => {
    const own = lineFor.get(line.category);
    // Editable when the line has a target in the period on screen (a line
    // ended since can still be edited in a month it covered).
    const editable = own != null && shown(own).amount != null && (!own.ended || from(own.period as Period) != null);
    const label = name(line.category);
    const state = stateLabel(line);
    const isEditing = editing === line.category && own != null;
    const keys = (e: KeyboardEvent<HTMLInputElement>) => {
      if (e.key === "Enter" && own) saveAmount(own);
      else if (e.key === "Escape") setEditing(null);
    };
    return (
      <Fragment key={line.category}>
        <tr data-testid="budget-line" data-category={line.category}>
          <Td className="pr-1 sm:pr-3" style={{ paddingLeft: `${8 + depth * 14}px` }}>
            <span className="font-medium">{label}</span>
            {state && (
              <Badge variant={state.tone} className="ml-2 whitespace-normal sm:whitespace-nowrap">
                {state.text}
              </Badge>
            )}
            {line.parent && <span className="sr-only">, part of {name(line.parent)}</span>}
            {lineNotes(line, status, name).map((note) => (
              <span key={note} className="block whitespace-normal text-xs font-normal text-muted-foreground">
                {note}
              </span>
            ))}
          </Td>
          <Td className={cn("text-muted-foreground", PERIOD_COL)}>
            {PERIOD_LABELS[line.period]}
            {own?.month_amounts && line.period === "monthly" && <span className="text-xs"> · seasonal</span>}
          </Td>
          <Td className={MONEY} data-col="budget">
            {isEditing ? (
              <span className="inline-flex items-center gap-1">
                <Input
                  autoFocus
                  inputMode="decimal"
                  className="h-8 w-24 text-right"
                  aria-label={`${PERIOD_LABELS[own.period as Period]} budget for ${label}`}
                  value={draft}
                  onChange={(e) => setDraft(e.target.value)}
                  onKeyDown={keys}
                />
                <span className="sr-only">{own.period === "yearly" ? "a year" : "a month"}</span>
                <Button size="sm" variant="ghost" className="px-2" aria-label="Save" disabled={save.isPending} onClick={() => saveAmount(own)}>
                  <Check aria-hidden="true" className="h-4 w-4" />
                </Button>
                <Button size="sm" variant="ghost" className="px-2" aria-label="Cancel" onClick={() => setEditing(null)}>
                  <X aria-hidden="true" className="h-4 w-4" />
                </Button>
              </span>
            ) : editable ? (
              <button
                type="button"
                className="rounded px-0.5 underline sm:px-1 decoration-dotted decoration-muted-foreground underline-offset-4 hover:bg-muted"
                aria-label={`Edit the budget for ${label}: ${formatMoney(line.budget)}`}
                onClick={() => startEdit(own)}
              >
                {formatMoney(line.budget)}
              </button>
            ) : (
              formatMoney(line.budget)
            )}
            {!isEditing && <PhoneActual value={line.actual} kind={line.kind} />}
          </Td>
          <Td className={cn(MONEY, WIDE)} data-col="actual">
            {formatMoney(line.actual)}
          </Td>
          <Td className={MONEY} data-col="left">
            <LeftAmount value={line.left} perDay={line.per_day} kind={line.kind} />
          </Td>
          {ytdShown && (
            <Td className={cn("whitespace-nowrap text-right text-xs", WIDE)} data-col="ytd">
              <YtdText line={line} />
            </Td>
          )}
          <Td className="w-10 px-1 text-right sm:px-3">
            {editable && (
              <Hint text={own.period === "monthly" ? "Seasonal amounts, remove" : "Remove"}>
                <Button
                  size="sm"
                  variant="ghost"
                  className="px-1.5 sm:px-2"
                  aria-label={`Options for ${label}`}
                  aria-expanded={expanded === line.category}
                  onClick={() => setExpanded(expanded === line.category ? null : line.category)}
                >
                  <ChevronDown
                    aria-hidden="true"
                    className={cn("h-4 w-4 transition-transform", expanded === line.category && "rotate-180")}
                  />
                </Button>
              </Hint>
            )}
          </Td>
        </tr>
        {rowError(line.category)}
        {expanded === line.category && own && (
          <tr>
            <Td colSpan={columns} className="bg-muted/40">
              {own.period === "monthly" ? (
                <SeasonalEditor
                  line={shown(own)}
                  label={label}
                  pending={save.isPending}
                  error={errors[`seasonal:${line.category}`]}
                  onCancel={() => setExpanded(null)}
                  onSave={(monthAmounts) =>
                    save.mutate({
                      key: `seasonal:${line.category}`,
                      lines: amountEntries(
                        own,
                        startsOn,
                        applyFrom,
                        shown(own).amount ?? "0",
                        monthAmounts,
                        from("monthly"),
                      ),
                    })
                  }
                />
              ) : (
                <p className="py-1 text-xs text-muted-foreground">
                  A yearly line is one amount for the whole calendar year.
                </p>
              )}
              <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-border pt-3">
                {own.period === "yearly" && applyFrom === "current" ? (
                  <>
                    <Button
                      size="sm"
                      variant="outline"
                      className="text-destructive"
                      aria-label={`Remove ${label} from ${removalYear()}`}
                      disabled={save.isPending}
                      onClick={() => remove(own)}
                    >
                      <Trash2 aria-hidden="true" className="h-4 w-4" />
                      Remove from {removalYear()}
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      aria-label={`Remove ${label} from ${removalYear() + 1}`}
                      disabled={save.isPending}
                      onClick={() => remove(own, true)}
                    >
                      From next year
                    </Button>
                    <span className="w-full text-xs text-muted-foreground">
                      Removing from {removalYear()} drops its {removalYear()} target too; from next year keeps it.
                    </span>
                  </>
                ) : (
                  <Button
                    size="sm"
                    variant="outline"
                    className="text-destructive"
                    aria-label={`Remove ${label}`}
                    disabled={save.isPending}
                    onClick={() => remove(own)}
                  >
                    <Trash2 aria-hidden="true" className="h-4 w-4" />
                    Remove line
                  </Button>
                )}
                {own.period === "yearly" && (
                  <Button size="sm" variant="ghost" onClick={() => setExpanded(null)}>
                    Close
                  </Button>
                )}
              </div>
            </Td>
          </tr>
        )}
      </Fragment>
    );
  };

  const restRow = (line: StatusLine, depth: number) => {
    const rest = line.everything_else!;
    return (
      <tr key={`${line.category}:rest`} className="text-muted-foreground" data-testid="budget-rest" data-category={line.category}>
        <Td style={{ paddingLeft: `${8 + depth * 14}px` }} className="italic">
          Everything else in {name(line.category)}
        </Td>
        <Td className={PERIOD_COL} />
        <Td className={MONEY}>
          {formatMoney(rest.budget)}
          <PhoneActual value={rest.actual} kind={line.kind} />
        </Td>
        <Td className={cn(MONEY, WIDE)}>{formatMoney(rest.actual)}</Td>
        <Td className={MONEY}>
          <LeftAmount value={rest.variance} kind={line.kind} />
        </Td>
        {ytdShown && <Td className={WIDE} />}
        <Td />
      </tr>
    );
  };

  const all = sections(status, mode);
  const anyLines = all.some((s) => s.lines.length > 0);
  const unbudgeted = status.unbudgeted;

  return (
    <div>
      <Table>
        <thead>
          <tr>
            <Th>Category</Th>
            <Th className={PERIOD_COL}>Period</Th>
            <Th className="px-2 text-right sm:px-3">Budget</Th>
            <Th className={cn("text-right", WIDE)}>Actual</Th>
            <Th className="px-2 text-right sm:px-3">
              <Explainer focusable name="Left" body="Budget less actual and scheduled bills still to come.">
                <span className="rounded-sm">Left</span>
              </Explainer>
            </Th>
            {ytdShown && (
              <Th className={cn("text-right", WIDE)}>
                <Explainer
                  focusable
                  name="Year to date"
                  body="Budget against actual from January 1 to the end of this month."
                >
                  <span className="rounded-sm">Year to date</span>
                </Explainer>
              </Th>
            )}
            <Th>
              <span className="sr-only">Actions</span>
            </Th>
          </tr>
        </thead>
        {all.map((section) =>
          section.lines.length === 0 && !(section.unbudgeted && unbudgeted.category_count > 0) ? null : (
            <tbody key={section.key} aria-label={section.title}>
              <tr>
                <th colSpan={columns} scope="colgroup" className="px-3 pb-1 pt-5 text-left text-base font-semibold">
                  {section.title}
                  {section.note && <span className="block text-xs font-normal text-muted-foreground">{section.note}</span>}
                </th>
              </tr>
              {treeRows(section.lines).map((row) =>
                row.type === "group" ? (
                  <tr key={row.key}>
                    <Td colSpan={columns} className="pb-1 pt-3 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                      {name(row.path)}
                    </Td>
                  </tr>
                ) : row.type === "line" ? (
                  lineRow(row.line, row.depth)
                ) : (
                  restRow(row.line, row.depth)
                ),
              )}
              {section.unbudgeted && unbudgeted.category_count > 0 && (
                <tr data-testid="budget-unbudgeted">
                  <Td>
                    <span className="font-medium">Not in this budget</span>
                    <span className="block text-xs text-muted-foreground">
                      {unbudgeted.categories
                        .slice(0, 3)
                        .map((c) => `${name(c.category)} ${formatMoney(c.actual)}`)
                        .join(", ")}
                      {unbudgeted.category_count > 3 && `, and ${unbudgeted.category_count - 3} more`}
                    </span>
                  </Td>
                  <Td className={PERIOD_COL} />
                  <Td className={cn(MONEY, "text-muted-foreground")}>
                    —
                    <PhoneActual value={unbudgeted.total} />
                  </Td>
                  <Td className={cn(MONEY, WIDE)}>{formatMoney(unbudgeted.total)}</Td>
                  <Td />
                  {ytdShown && <Td className={WIDE} />}
                  <Td />
                </tr>
              )}
              {section.total && (
                <tr className="font-semibold" data-testid={`budget-total-${section.key}`}>
                  <Td>{section.total.label}</Td>
                  <Td className={PERIOD_COL} />
                  <Td className={MONEY}>
                    {formatMoney(section.total.budget)}
                    <PhoneActual value={section.total.actual} kind={section.key === "income" ? "income" : "expense"} />
                  </Td>
                  <Td className={cn(MONEY, WIDE)}>{formatMoney(section.total.actual)}</Td>
                  <Td className={MONEY}>
                    <LeftAmount value={section.total.left} kind={section.key === "income" ? "income" : "expense"} />
                  </Td>
                  {ytdShown && <Td className={WIDE} />}
                  <Td />
                </tr>
              )}
            </tbody>
          ),
        )}
      </Table>
      {!anyLines && (
        <p className="mt-3 text-sm text-muted-foreground">No lines for this period yet. Add a category below.</p>
      )}
      {status.balance_adjustments && status.balance_adjustments.transaction_count > 0 && (
        <p className="mt-3 text-sm text-muted-foreground" data-testid="budget-balance-adjustments">
          Balance adjustments, never spending and in no line or total: {formatMoney(status.balance_adjustments.total)} (
          {status.balance_adjustments.transaction_count}{" "}
          {status.balance_adjustments.transaction_count === 1 ? "transaction" : "transactions"})
        </p>
      )}

      <form
        className="mt-5 flex flex-wrap items-end gap-2 border-t border-border pt-4"
        aria-label="Add a line"
        onSubmit={(e) => {
          e.preventDefault();
          if (!adding.category || !adding.amount.trim()) {
            setErrors((prev) => ({ ...prev, add: "Choose a category and enter an amount." }));
            return;
          }
          const day = from(adding.period);
          save.mutate({
            key: "add",
            lines: [
              {
                category: adding.category,
                period: adding.period,
                amount: adding.amount.trim(),
                remove: false,
                ...(day ? { effective_from: day } : {}),
              },
            ],
          });
        }}
      >
        <div className="w-full min-w-0 sm:w-64">
          <span className="mb-1 block text-xs font-medium text-muted-foreground">Add a category</span>
          <CategorySelect
            value={adding.category}
            currentAccountPath=""
            transfers={false}
            aria-label="Category to add"
            onChange={(category) => setAdding({ ...adding, category })}
          />
        </div>
        <select
          className={cn(selectClass, "h-8 text-xs")}
          aria-label="Period"
          value={adding.period}
          onChange={(e) => setAdding({ ...adding, period: e.target.value as Period })}
        >
          <option value="monthly">Monthly</option>
          <option value="yearly">Yearly</option>
        </select>
        <Input
          className="h-8 w-28 text-right"
          inputMode="decimal"
          aria-label="Amount"
          placeholder="Amount"
          value={adding.amount}
          onChange={(e) => setAdding({ ...adding, amount: e.target.value })}
        />
        <Button size="sm" type="submit" disabled={save.isPending}>
          Add line
        </Button>
        {adding.period === "yearly" && (
          <p className="w-full text-xs text-muted-foreground">
            A yearly line is one amount for the whole calendar year, for costs that come once or twice a year.
          </p>
        )}
        {errors.add && (
          <div className="w-full">
            <ErrorText>{errors.add}</ErrorText>
          </div>
        )}
      </form>
    </div>
  );
}

/** Twelve per-month amounts for a monthly line; a blank month uses the
 * line's monthly amount. */
export function SeasonalEditor({
  line,
  label,
  pending,
  error,
  onSave,
  onCancel,
}: {
  line: BudgetLine;
  label: string;
  pending: boolean;
  error?: string;
  onSave: (monthAmounts: (string | null)[] | null) => void;
  onCancel: () => void;
}) {
  const [values, setValues] = useState<string[]>(() =>
    MONTH_SHORT.map((_, i) => {
      const v = line.month_amounts?.[i];
      return v != null ? moneyEditText(v) : "";
    }),
  );
  const base = line.amount != null ? formatMoney(line.amount) : "—";
  const submit = () => {
    const amounts = values.map((v) => (v.trim() === "" ? null : v.trim()));
    onSave(amounts.every((v) => v === null) ? null : amounts);
  };
  return (
    <div role="group" aria-label={`Seasonal amounts for ${label}`} className="py-1">
      <p className="text-sm">
        Seasonal amounts for <span className="font-medium">{label}</span>
      </p>
      <p className="mt-0.5 text-xs text-muted-foreground">
        Set a different amount for the months that differ, such as heating in winter. A blank month uses {base}.
      </p>
      <div className="mt-2 grid grid-cols-3 gap-2 sm:grid-cols-6 lg:grid-cols-12">
        {MONTH_SHORT.map((month, i) => (
          <label key={month} className="text-xs text-muted-foreground">
            {month}
            <Input
              className="mt-0.5 h-8 px-2 text-right text-foreground"
              inputMode="decimal"
              value={values[i]}
              onChange={(e) => setValues(values.map((v, j) => (j === i ? e.target.value : v)))}
            />
          </label>
        ))}
      </div>
      <div className="mt-2 flex flex-wrap gap-2">
        <Button size="sm" disabled={pending} onClick={submit}>
          Save seasonal amounts
        </Button>
        {line.month_amounts && (
          <Button size="sm" variant="outline" disabled={pending} onClick={() => onSave(null)}>
            Use one amount every month
          </Button>
        )}
        <Button size="sm" variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
      </div>
      <ErrorText>{error}</ErrorText>
    </div>
  );
}
