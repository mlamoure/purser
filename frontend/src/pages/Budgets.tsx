import { useAgentPageFilters } from "../agent-ui/AgentProvider";
import { Pickable } from "../agent-ui/Pickable";
/** Budgets page (#706, DESIGN §3.8): set up and edit a tracking budget
 * without an agent, and see it against actual in one chart. Deeper reporting
 * belongs to the agent, so the page stays at setup, editing and that chart:
 * a budget picker and period control, the header actions, a summary strip
 * of StatTiles (#829),
 * the chart and the lines table. Every figure comes from the server; the
 * page only formats. It uses the same REST surface agents use. */

import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { useLocation, useSearchParams } from "react-router-dom";
import { api, errorDetail } from "../lib/api";
import { useLedgerToday } from "../lib/clock";
import { formatMoney, moneySign, absMoney } from "../lib/money";
import { useCategoryNames } from "../lib/names";
import { cn } from "../lib/utils";
import { PageHeader } from "../components/PageHeader";
import { Segmented } from "../components/Segmented";
import { StatTile } from "../components/StatTile";
import { Badge, Button, Card, CardTitle, ErrorText, Input } from "../components/ui";
import { QueryState } from "../components/QueryState";
import { selectClass } from "./schedules/cadence";
import { BudgetChart } from "./budgets/BudgetChart";
import { LinesTable } from "./budgets/LinesTable";
import { NewBudgetPanel, type StartingPoint } from "./budgets/NewBudgetPanel";
import {
  addMonths,
  applyLabel,
  isCurrentPeriod,
  monthLabel,
  periodLabel,
  periodParam,
  type ApplyFrom,
  type BudgetDetail,
  type BudgetOut,
  type BudgetChartOut,
  type BudgetStatus,
  type ViewMode,
} from "./budgets/model";

const VIEW_OPTIONS: { value: ViewMode; label: string }[] = [
  { value: "month", label: "Month" },
  { value: "year", label: "Year" },
];

function useBudgets(includeArchived: boolean) {
  return useQuery({
    queryKey: ["budgets", "list", includeArchived],
    queryFn: async () => {
      const { data, error } = await api.GET("/budgets", {
        params: { query: { include_archived: includeArchived } },
      });
      if (error) throw new Error(errorDetail(error));
      return (data ?? []) as BudgetOut[];
    },
    // Toggling archived budgets keeps the page while the other list loads.
    placeholderData: (previous) => previous,
  });
}

function EmptyState({ onNew, onShowArchived }: { onNew: () => void; onShowArchived?: () => void }) {
  return (
    <Card>
      <CardTitle>No budgets yet</CardTitle>
      <p className="max-w-prose text-sm">
        A budget sets a monthly or yearly target for the categories you choose, and shows how your actual spending
        and income compare. It only tracks: it never moves money.
      </p>
      <p className="mt-2 max-w-prose text-sm text-muted-foreground">
        Your agent can also build one with you from your spending history: ask it to propose a budget.
      </p>
      <div className="mt-4 flex flex-wrap items-center gap-3">
        <Button onClick={onNew}>New budget</Button>
        {onShowArchived && (
          <Button variant="ghost" onClick={onShowArchived}>
            Show archived budgets
          </Button>
        )}
      </div>
    </Card>
  );
}

function SummaryStrip({ status, mode }: { status: BudgetStatus; mode: ViewMode }) {
  const { income, expense } = status.totals;
  const hasIncome = status.lines.some((l) => l.kind === "income");
  const left = expense.left;
  const tile = "rounded-lg bg-muted/50 px-3 py-2";
  return (
    <section
      aria-label="Summary"
      className={cn("grid grid-cols-2 gap-3", hasIncome && status.paced ? "lg:grid-cols-4" : "lg:grid-cols-3")}
    >
      <StatTile
        className={tile}
        label="Spent"
        value={formatMoney(expense.actual)}
        hint={`of ${formatMoney(expense.budget)} budgeted`}
      />
      {hasIncome && (
        <StatTile
          className={tile}
          label="Income"
          value={formatMoney(income.actual)}
          hint={`of ${formatMoney(income.budget)} planned`}
        />
      )}
      {status.paced && (
        <StatTile
          className={tile}
          label="Scheduled bills to come"
          value={formatMoney(expense.scheduled_remaining)}
          hint={`from scheduled transactions, this ${mode === "year" ? "year" : "month"}`}
        />
      )}
      <StatTile
        className={tile}
        label={moneySign(left) < 0 ? "Over budget" : "Left to spend"}
        value={formatMoney(absMoney(left))}
        tone={moneySign(left) < 0 ? "negative" : "default"}
        hint={
          expense.per_day != null && expense.days_remaining != null
            ? `${formatMoney(expense.per_day)} a day for ${expense.days_remaining} day${expense.days_remaining === 1 ? "" : "s"}`
            : status.paced
              ? "budget less spent and bills to come"
              : "budget less spent"
        }
      />
    </section>
  );
}

function PeriodControl({
  mode,
  month,
  ledgerMonth,
  onMode,
  onMonth,
}: {
  mode: ViewMode;
  month: string;
  ledgerMonth: string;
  onMode: (mode: ViewMode) => void;
  onMonth: (month: string) => void;
}) {
  const step = mode === "year" ? 12 : 1;
  const unit = mode === "year" ? "year" : "month";
  const isCurrent = mode === "year" ? month.slice(0, 4) === ledgerMonth.slice(0, 4) : month === ledgerMonth;
  return (
    <div className="flex flex-wrap items-center gap-3">
      <Segmented label="View" options={VIEW_OPTIONS} value={mode} onChange={onMode} />
      <div className="flex items-center gap-1">
        <Button size="sm" variant="ghost" className="px-2" aria-label={`Previous ${unit}`} onClick={() => onMonth(addMonths(month, -step))}>
          <ChevronLeft aria-hidden="true" className="h-4 w-4" />
        </Button>
        <h2 className="min-w-36 text-center text-lg font-semibold" aria-live="polite">
          {periodLabel(mode, month)}
        </h2>
        <Button size="sm" variant="ghost" className="px-2" aria-label={`Next ${unit}`} onClick={() => onMonth(addMonths(month, step))}>
          <ChevronRight aria-hidden="true" className="h-4 w-4" />
        </Button>
      </div>
      {!isCurrent && (
        <Button size="sm" variant="outline" onClick={() => onMonth(ledgerMonth)}>
          This {unit}
        </Button>
      )}
    </div>
  );
}

export default function Budgets() {
  const qc = useQueryClient();
  const [params] = useSearchParams();
  const { key } = useLocation();
  const linkedBudget = params.get("budget_id");
  const linkedPeriod = params.get("period");
  const ledgerToday = useLedgerToday();
  const ledgerMonth = ledgerToday.slice(0, 7);
  const name = useCategoryNames();
  const [showArchived, setShowArchived] = useState(false);
  const [chosenId, setChosenId] = useState<string | null>(null);
  const [mode, setMode] = useState<ViewMode>("month");
  const [viewMonth, setViewMonth] = useState<string | null>(null);
  const [applyFrom, setApplyFrom] = useState<ApplyFrom>("current");
  const [creating, setCreating] = useState<{ start: StartingPoint; copyFrom?: string } | null>(null);
  const [renaming, setRenaming] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [renameError, setRenameError] = useState<string | null>(null);
  // A restore refused because another budget took this one's name while it
  // was archived (409): the rename form opens and saving it restores too.
  const [restoreOnRename, setRestoreOnRename] = useState(false);
  const month = viewMonth ?? ledgerMonth;

  const budgets = useBudgets(showArchived);
  useEffect(() => {
    if (linkedBudget) setChosenId(linkedBudget);
    if (linkedPeriod && /^[1-9]\d{3}(?:-(?:0[1-9]|1[0-2]))?$/.test(linkedPeriod)) {
      setMode(linkedPeriod.length === 4 ? "year" : "month");
      setViewMonth(linkedPeriod.length === 4 ? linkedPeriod + "-01" : linkedPeriod);
    }
  }, [key, linkedBudget, linkedPeriod]);
  useEffect(() => {
    if (linkedBudget && budgets.data && !budgets.data.some((budget) => budget.id === linkedBudget)) setShowArchived(true);
  }, [budgets.data, linkedBudget]);
  const list = budgets.data ?? [];
  const selected =
    list.find((b) => b.id === chosenId) ?? list.find((b) => b.is_active) ?? list.find((b) => !b.archived_at) ?? list[0];
  const id = selected?.id;

  useAgentPageFilters({ period: periodParam(mode, month), ...(id ? { budget_id: id } : {}), ...(showArchived ? { show_archived: true } : {}) });
  const detail = useQuery({
    queryKey: ["budgets", "detail", id],
    enabled: id != null,
    queryFn: async () => {
      const { data, error: err } = await api.GET("/budgets/{budget_id}", {
        params: { path: { budget_id: id! }, query: { history: true } },
      });
      if (err) throw new Error(errorDetail(err));
      return data as BudgetDetail;
    },
  });
  const status = useQuery({
    queryKey: ["budgets", "status", id, mode, month],
    enabled: id != null,
    queryFn: async () => {
      const { data, error: err } = await api.GET("/budgets/{budget_id}/status", {
        params: { path: { budget_id: id! }, query: { period: periodParam(mode, month) } },
      });
      if (err) throw new Error(errorDetail(err));
      return data as BudgetStatus;
    },
    placeholderData: (previous) => (previous?.budget.id === id ? previous : undefined),
  });

  // The chart's own read (#1333): its bars, counts and legend facts.
  const chart = useQuery({
    queryKey: ["budgets", "chart", id, mode, month],
    enabled: id != null,
    queryFn: async () => {
      const { data, error: err } = await api.GET("/budgets/{budget_id}/charts/actual", {
        params: { path: { budget_id: id! }, query: { period: periodParam(mode, month) } },
      });
      if (err) throw new Error(errorDetail(err));
      return data as BudgetChartOut;
    },
    placeholderData: (previous) => (previous?.budget_id === id ? previous : undefined),
  });
  const chartData = chart.data;

  const refresh = () => qc.invalidateQueries({ queryKey: ["budgets"] });

  const patch = useMutation({
    mutationFn: async (body: { name?: string; active?: boolean; archived?: boolean }) => {
      const { error: err, response } = await api.PATCH("/budgets/{budget_id}", {
        params: { path: { budget_id: id! } },
        body,
      });
      if (err) throw Object.assign(new Error(errorDetail(err)), { status: response.status });
    },
    onSuccess: (_d, body) => {
      setError(null);
      if (body.name !== undefined) {
        setRenaming(null);
        setRestoreOnRename(false);
      }
      refresh();
    },
    onError: (e: Error & { status?: number }, body) => {
      if (body.name !== undefined) return setRenameError(e.message);
      if (body.archived === false && e.status === 409 && selected) {
        setRestoreOnRename(true);
        setRenameError(`Another budget is called ${selected.name}. Give this one a new name to restore it.`);
        return setRenaming(selected.name);
      }
      setError(e.message);
    },
  });
  const remove = useMutation({
    mutationFn: async () => {
      const { error: err } = await api.DELETE("/budgets/{budget_id}", { params: { path: { budget_id: id! } } });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setChosenId(null);
      setError(null);
      refresh();
    },
    onError: (e) => setError(e.message),
  });

  const newPanel = creating && (
    <NewBudgetPanel
      key={`${creating.start}:${creating.copyFrom ?? ""}`}
      budgets={list}
      ledgerToday={ledgerToday}
      initialStart={creating.start}
      initialCopyFrom={creating.copyFrom}
      name={name}
      onCancel={() => setCreating(null)}
      onCreated={(created) => {
        setCreating(null);
        setChosenId(created.id);
        refresh();
      }}
    />
  );

  const header = (
    <PageHeader
      title="Budgets"
      subtitle="Targets for your categories, measured against what you actually spend and receive."
    />
  );

  if (budgets.data === undefined || (list.length === 0 && !showArchived)) {
    return (
      <div className="space-y-6">
        {header}
        <QueryState query={budgets} what="budgets" />
        {newPanel}
        {budgets.data !== undefined && !creating && (
          <EmptyState onNew={() => setCreating({ start: "history" })} onShowArchived={() => setShowArchived(true)} />
        )}
      </div>
    );
  }

  const archived = selected?.archived_at != null;
  const statusData = status.data;
  const shownMode = statusData?.view === "year" ? "year" : "month";
  const shownMonth = statusData?.start.slice(0, 7) ?? month;
  const shownPeriod = statusData?.period ?? periodParam(shownMode, shownMonth);
  const beforeStart = selected != null && mode === "month" && month < selected.starts_on.slice(0, 7);

  return (
    <div className="space-y-6">
      {header}

      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        {renaming !== null && selected ? (
          <form
            className="flex flex-wrap items-center gap-2"
            onSubmit={(e) => {
              e.preventDefault();
              if (renaming.trim()) patch.mutate({ name: renaming.trim(), ...(restoreOnRename ? { archived: false } : {}) });
            }}
          >
            <Input
              autoFocus
              className="w-56"
              aria-label="Budget name"
              value={renaming}
              maxLength={200}
              onChange={(e) => setRenaming(e.target.value)}
              onKeyDown={(e) => {
                if (e.key !== "Escape") return;
                setRenaming(null);
                setRestoreOnRename(false);
              }}
            />
            <Button size="sm" type="submit" disabled={patch.isPending}>
              {restoreOnRename ? "Rename and restore" : "Save"}
            </Button>
            <Button
              size="sm"
              variant="ghost"
              type="button"
              onClick={() => {
                setRenaming(null);
                setRestoreOnRename(false);
              }}
            >
              Cancel
            </Button>
            {renameError && (
              <div className="w-full">
                <ErrorText>{renameError}</ErrorText>
              </div>
            )}
          </form>
        ) : (
          <>
            <select
              className={cn(selectClass, "max-w-full font-medium")}
              aria-label="Budget"
              value={id ?? ""}
              onChange={(e) => {
                setChosenId(e.target.value);
                setError(null);
              }}
            >
              {list.map((b) => (
                <option key={b.id} value={b.id}>
                  {b.name}
                  {b.is_active ? " (active)" : b.archived_at ? " (archived)" : ""}
                </option>
              ))}
            </select>
            {selected?.is_active && <Badge variant="green">Active</Badge>}
            {archived && <Badge>Archived</Badge>}
          </>
        )}
        <label className="inline-flex items-center gap-2 text-sm text-muted-foreground">
          <input type="checkbox" checked={showArchived} onChange={(e) => setShowArchived(e.target.checked)} />
          Show archived
        </label>
        <span className="grow" />
        <div className="flex flex-wrap gap-1.5">
          <Button size="sm" onClick={() => setCreating({ start: "history" })}>
            New
          </Button>
          {selected && (
            <>
              <Button size="sm" variant="outline" onClick={() => setCreating({ start: "copy", copyFrom: selected.id })} disabled={archived}>
                Copy
              </Button>
              {!selected.is_active && !archived && (
                <Button size="sm" variant="outline" disabled={patch.isPending} onClick={() => patch.mutate({ active: true })}>
                  Make active
                </Button>
              )}
              <Button
                size="sm"
                variant="outline"
                onClick={() => {
                  setRenameError(null);
                  setRenaming(selected.name);
                }}
              >
                Rename
              </Button>
              {archived ? (
                <Button size="sm" variant="outline" disabled={patch.isPending} onClick={() => patch.mutate({ archived: false })}>
                  Restore
                </Button>
              ) : (
                <Button
                  size="sm"
                  variant="outline"
                  disabled={patch.isPending}
                  onClick={() => {
                    const note = selected.is_active ? " No budget will be active until you make another one active." : "";
                    if (window.confirm(`Archive ${selected.name}? It leaves the list; you can restore it later.${note}`))
                      patch.mutate({ archived: true });
                  }}
                >
                  Archive
                </Button>
              )}
              <Button
                size="sm"
                variant="ghost"
                className="text-destructive"
                disabled={selected.is_active || remove.isPending}
                disabledReason={
                  selected.is_active
                    ? "The active budget cannot be deleted. Archive it or make another budget active first."
                    : null
                }
                onClick={() => {
                  if (window.confirm(`Delete ${selected.name} and all its lines? This cannot be undone.`)) remove.mutate();
                }}
              >
                Delete
              </Button>
            </>
          )}
        </div>
      </div>
      {error && <ErrorText>{error}</ErrorText>}
      {newPanel}

      {list.length === 0 ? (
        <EmptyState onNew={() => setCreating({ start: "history" })} />
      ) : (
        selected && (
          <>
            <div className="flex flex-wrap items-center justify-between gap-3">
              <PeriodControl
                mode={mode}
                month={month}
                ledgerMonth={ledgerMonth}
                onMode={setMode}
                onMonth={setViewMonth}
              />
              <p className="text-xs text-muted-foreground">
                Started {monthLabel(selected.starts_on)}
                {selected.notes ? ` · ${selected.notes}` : ""}
              </p>
            </div>

            <QueryState query={status} what="the budget" />
            {beforeStart && (
              <p className="text-sm text-muted-foreground">This budget starts in {monthLabel(selected.starts_on)}.</p>
            )}
            {statusData && statusData.budget.id === id && (
              <>
                <SummaryStrip status={statusData} mode={mode} />
                {statusData.warnings.length > 0 && (
                  <ul className="space-y-1 text-sm text-warning" role="note">
                    {statusData.warnings.map((w) => (
                      <li key={w.category}>
                        The lines under {name(w.category)} add up to {formatMoney(w.allocated)}, more than its{" "}
                        {formatMoney(w.budget)}.
                      </li>
                    ))}
                  </ul>
                )}
                {chart.error && (
                  <Card role="region" aria-label="Budget against actual">
                    <CardTitle className="mb-3 text-base">Budget against actual</CardTitle>
                    <ErrorText>{`Could not load the chart: ${chart.error.message}`}</ErrorText>
                  </Card>
                )}
                {/* The chart and the table say the same period: a chart read
                    for another budget or period (still a placeholder) waits. */}
                {chartData &&
                  !chart.error &&
                  chartData.budget_id === statusData.budget.id &&
                  chartData.start === statusData.start &&
                  chartData.end === statusData.end &&
                  chartData.counts.bars > 0 && (
                  <Pickable
                    anchor={{
                      kind: "chart",
                      chart: "budget",
                      budget_id: statusData.budget.id,
                      range: shownPeriod,
                      series: [
                        "budget",
                        "actual",
                        ...(chartData.legend.scheduled ? ["scheduled remaining"] : []),
                        ...(chartData.legend.paced ? ["expected to date"] : []),
                      ],
                    }}
                    label={`Chart · Budget against actual · ${statusData.budget.name} · ${shownPeriod}`}
                  >
                  <Card role="region" aria-label="Budget against actual">
                    <CardTitle className="mb-3 text-base">Budget against actual</CardTitle>
                    <BudgetChart
                      chart={chartData}
                      period={periodLabel(shownMode, shownMonth)}
                      anchorContext={{ budgetId: statusData.budget.id, period: shownPeriod }}
                    />
                  </Card>
                  </Pickable>
                  )}
                <Card role="region" aria-label="Budget lines">
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <CardTitle className="mb-0 text-base">Lines</CardTitle>
                    <fieldset className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm" disabled={archived}>
                      <legend className="sr-only">Apply changes from</legend>
                      <span className="text-muted-foreground">Changes apply from</span>
                      <label className="inline-flex items-center gap-1.5">
                        <input
                          type="radio"
                          name="apply-from"
                          checked={applyFrom === "current"}
                          onChange={() => setApplyFrom("current")}
                        />
                        {applyLabel(mode, month, ledgerMonth, selected.starts_on)}
                      </label>
                      <label className="inline-flex items-center gap-1.5">
                        <input
                          type="radio"
                          name="apply-from"
                          checked={applyFrom === "start"}
                          onChange={() => setApplyFrom("start")}
                        />
                        the budget&apos;s start ({monthLabel(selected.starts_on)})
                      </label>
                    </fieldset>
                  </div>
                  <p className="mt-1 text-xs text-muted-foreground">
                    {applyFrom === "start"
                      ? "Edits rewrite the budget for every month since it started."
                      : isCurrentPeriod(mode, month, ledgerMonth)
                        ? `Edits count from ${monthLabel(ledgerMonth)} (a yearly line from ${ledgerMonth.slice(0, 4)}); earlier months keep their budget.`
                        : `Edits count from ${applyLabel(mode, month, ledgerMonth, selected.starts_on)} (a yearly line from ${
                            month.slice(0, 4) < selected.starts_on.slice(0, 4) ? selected.starts_on.slice(0, 4) : month.slice(0, 4)
                          }), and amounts show what was in effect then; earlier months keep their budget.`}{" "}
                    Select an amount to change it.
                  </p>
                  <div className="mt-3">
                    <QueryState query={detail} what="the budget's lines" />
                    {detail.data && detail.data.id === id && (
                      <LinesTable
                        key={id}
                        budgetId={id}
                        status={statusData}
                        detail={detail.data}
                        mode={mode}
                        month={month}
                        applyFrom={applyFrom}
                        ledgerToday={ledgerToday}
                        name={name}
                        onSaved={refresh}
                      />
                    )}
                  </div>
                </Card>
              </>
            )}
          </>
        )
      )}
    </div>
  );
}
