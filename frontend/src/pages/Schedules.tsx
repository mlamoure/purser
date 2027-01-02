import { useAgentPageFilters } from "../agent-ui/AgentProvider";
import { usePickable } from "../agent-ui/Pickable";
import { AgentLiveTag, PreviousValue } from "../agent-ui/LiveRow";
import { useLiveHighlight } from "../agent-ui/useLiveHighlight";
/** Bills & income page (#236, #535; #1144): the rules behind each account's
 * forecast, which the account's own page draws. Every scheduled transaction is
 * listed once, under its own account (a transfer under the account the money
 * leaves, #1899), the accounts in the sidebar's order (#1897), each linking to
 * its forecast, with
 * pause / resume / end, "Detect now" into the suggestions inbox, a
 * per-schedule instance panel (skip / override / reset, a card payment's
 * statement balance) and the create/edit form (payee + memo, #534). A row is
 * named by its payee, else its category, else its account, and its name opens
 * the form; the memo is shown in the form only (#1186). The page dogfoods the
 * same REST surface agents use. */

import { Fragment, useEffect, useState, type ComponentProps, type ReactNode } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, errorDetail } from "../lib/api";
import { overrideBody } from "../lib/utils";
import { formatEstimate, formatMoney, moneySign, negateMoney } from "../lib/money";
import { formatDate, formatDueDate } from "../lib/dates";
import { ATTENTION_PAGE } from "../lib/attention";
import { useCategoryNames, type PathName } from "../lib/names";
import type { components } from "../api/schema";
import { groupAccounts } from "../components/AccountsTable";
import { EstimatedAmount, EstimatedDate } from "../components/EstimatedAmount";
import { EvidenceForm, OccurrenceCertainty } from "../components/OccurrenceCertainty";
import { RowMenu, focusSoon, useFocusOnClose, type RowAction } from "../components/RowMenu";
import { TagLabels } from "../components/TagLabels";
import { Hint } from "../components/Tooltip";
import { Badge, Button, Card, ErrorText, Input, Table, Td, Th } from "../components/ui";
import { QueryState } from "../components/QueryState";
import { PageHeader } from "../components/PageHeader";
import { cadenceLabel, selectClass } from "./schedules/cadence";
import { timingWindowText } from "./schedules/MatchCriteria";
import ScheduleForm from "./schedules/ScheduleForm";

export { cadenceLabel };

type ScheduleOut = components["schemas"]["ScheduleOut"];
type ScheduleDetail = components["schemas"]["ScheduleDetail"];
type AccountOut = components["schemas"]["AccountOut"];

/* --------------------------------------------------------------------------
 * Instances panel (skip / override / reset / statement)
 * ------------------------------------------------------------------------ */

type InstanceOut = ScheduleDetail["instances"][number];

/** A known amount's badge (decision 80): a recorded card statement, a closed
 * one, or an amount someone set. An estimate has none: the amount itself says
 * where it comes from (decision 508). */
function BasisBadge({ instance, currency }: { instance: InstanceOut; currency?: string | null }) {
  if (instance.basis === "statement") {
    return (
      <Hint focusable text={`Statement balance ${formatMoney(instance.statement_balance, { currency })}`}>
        <Badge variant="green">
          {instance.statement_date ? `statement · closed ${formatDate(instance.statement_date)}` : "statement"}
        </Badge>
      </Hint>
    );
  }
  if (instance.pinned) return <Badge variant="amber">pinned</Badge>;
  if (instance.basis === "statement_close") return <Badge variant="green">closed statement</Badge>;
  return null;
}

export function InstancesPanel({
  scheduleId,
  scheduleName,
  cardPayment = false,
}: {
  scheduleId: string;
  /** What the schedule's row is called (`rowLabels`), never the server's
   * `name`: that is the memo when the schedule has one. */
  scheduleName: string;
  /** a payment to a credit card: offers recording its statement balance */
  cardPayment?: boolean;
}) {
  const qc = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  const [draft, setDraft] = useState<{ amount: string; date: string }>({ amount: "", date: "" });
  // The card statement form (#351): the balance as printed and its closing date.
  const [stating, setStating] = useState<string | null>(null);
  // The occurrence whose evidence form is open under its row (#1498).
  const [evidencing, setEvidencing] = useState<string | null>(null);
  const [statement, setStatement] = useState<{ balance: string; closed: string; minimum: string }>({
    balance: "",
    closed: "",
    minimum: "",
  });
  const detail = useQuery({
    queryKey: ["schedule", scheduleId],
    queryFn: async () => {
      const { data, error: err } = await api.GET("/schedules/{schedule_id}", {
        params: { path: { schedule_id: scheduleId } },
      });
      if (err) throw new Error(errorDetail(err));
      return data as ScheduleDetail;
    },
  });
  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["schedule", scheduleId] });
    qc.invalidateQueries({ queryKey: ["schedules"] });
    qc.invalidateQueries({ queryKey: ["forecast"] });
    qc.invalidateQueries({ queryKey: ["balance-chart"] });
  };
  const skip = useMutation({
    mutationFn: async (txId: string) => {
      const { error: err } = await api.POST("/expected/{transaction_id}/skip", {
        params: { path: { transaction_id: txId } },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: refresh,
    onError: (e) => setError(e.message),
  });
  const enter = useMutation({
    mutationFn: async (transaction_id: string) => {
      const { data, error: err } = await api.POST("/expected/{transaction_id}/enter", {
        params: { path: { transaction_id } },
      });
      if (err) throw new Error(errorDetail(err));
      return data?.status;
    },
    onSuccess: () => qc.invalidateQueries(),
    onError: (e) => setError(e.message),
  });
  const reset = useMutation({
    mutationFn: async (txId: string) => {
      const { error: err } = await api.POST("/transactions/{tx_id}/reset-instance", {
        params: { path: { tx_id: txId } },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: refresh,
    onError: (e) => setError(e.message),
  });
  const override = useMutation({
    mutationFn: async (instance: InstanceOut) => {
      const body = overrideBody(instance, draft);
      if (Object.keys(body).length === 0) return; // nothing changed: no edit, no pin
      const { error: err } = await api.PATCH("/transactions/{tx_id}", {
        params: { path: { tx_id: instance.transaction_id } },
        body,
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setEditing(null);
      refresh();
    },
    onError: (e) => setError(e.message),
  });

  const record = useMutation({
    mutationFn: async (txId: string) => {
      const { error: err } = await api.POST("/schedules/statement-balance", {
        body: {
          transaction_id: txId,
          statement_balance: statement.balance.trim(),
          ...(statement.closed ? { statement_date: statement.closed } : {}),
          ...(statement.minimum.trim() ? { minimum_due: statement.minimum.trim() } : {}),
        },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setStating(null);
      refresh();
    },
    onError: (e) => setError(e.message),
  });

  if (detail.data === undefined) return <QueryState query={detail} what="instances" />;
  const currency = detail.data.currency;
  const instances = detail.data.instances ?? [];
  const matched = detail.data.matched_instances ?? [];
  if (instances.length === 0 && matched.length === 0) return <p className="text-sm text-muted-foreground">No live instances.</p>;
  return (
    <div className="mt-2">
      <Table>
        <thead className="hidden sm:table-header-group">
          <tr>
            <Th>Due</Th>
            <Th>Slot</Th>
            <Th className="text-right">Amount</Th>
            <Th></Th>
            <Th></Th>
          </tr>
        </thead>
        <tbody>
          {instances.map((i) => (
            <Fragment key={i.transaction_id}>
            <LiveScheduleOccurrenceRow
              instance={i}
              scheduleId={scheduleId}
              scheduleName={scheduleName}
              currency={currency}
              className="flex flex-wrap items-start border-b last:border-0 sm:table-row sm:border-0"
            >
            {(tag, previous) => <>
              <Td className="grow whitespace-nowrap">
                {occurrenceDate(i)}
                <PreviousValue previous={previous?.("date")} current={occurrenceDate(i)} />
                {tag && <div>{tag}</div>}
                {i.change_note && (
                  <p className="max-w-xs whitespace-pre-wrap break-words text-xs text-muted-foreground">
                    {i.change_note}
                  </p>
                )}
                {i.occurrence_date && i.occurrence_date !== i.date && (
                  <span className="block text-xs text-muted-foreground sm:hidden">Slot {formatDate(i.occurrence_date)}</span>
                )}
              </Td>
              <Td className="hidden whitespace-nowrap text-muted-foreground sm:table-cell">
                {formatDate(i.occurrence_date)}
                <PreviousValue previous={previous?.("slot")} current={formatDate(i.occurrence_date)} />
              </Td>
              <Td className="whitespace-nowrap text-right font-semibold tabular-nums">
                {i.certainty?.amount_estimated ? (
                  <EstimatedAmount value={i.amount} source={i.certainty.amount_source} currency={currency} />
                ) : (
                  formatMoney(i.amount, { currency })
                )}
                <PreviousValue previous={previous?.("amount")} current={occurrenceAmount(i, currency)} />
              </Td>
              <Td className="w-full sm:w-auto">
                <span className="flex gap-1">
                  {i.status === "pending" ? <Badge>Entered</Badge> : i.overdue && <Badge variant="red">overdue</Badge>}
                  <BasisBadge instance={i} currency={currency} />
                  <OccurrenceCertainty value={i.certainty} />
                </span>
                <TagLabels tags={i.tags ?? []} />
                <PreviousValue previous={previous?.("status")} current={occurrenceStatus(i)} />
              </Td>
              <Td className="w-full sm:w-auto">{i.status === "expected" && <>
                {enter.variables === i.transaction_id && enter.data === "expected" && (
                  <span role="status" className="block text-xs text-muted-foreground">
                    Waiting for review of the proposed match.
                  </span>
                )}
                <OccurrenceActions
                  name={`${scheduleName}, ${formatDate(i.date)}`}
                  open={stating === i.transaction_id || editing === i.transaction_id || evidencing === i.transaction_id}
                  actions={[
                    {
                      key: "enter",
                      label: "Enter",
                      disabled: enter.isPending,
                      onSelect: () => enter.mutate(i.transaction_id),
                    },
                    {
                      key: "override",
                      label: "Override…",
                      opensForm: true,
                      onSelect: () => {
                        setDraft({ amount: i.amount ?? "", date: i.date });
                        setStating(null);
                        setEvidencing(null);
                        setEditing(i.transaction_id);
                      },
                    },
                    ...(cardPayment
                      ? [
                          {
                            key: "statement",
                            label: "Statement…",
                            hint: "Record the card statement balance this payment pays",
                            opensForm: true,
                            onSelect: () => {
                              setStatement({
                                balance: i.statement_balance ?? "",
                                closed: i.statement_date ?? "",
                                minimum: i.minimum_due ?? "",
                              });
                              setEditing(null);
                              setEvidencing(null);
                              setStating(i.transaction_id);
                            },
                          },
                        ]
                      : []),
                    {
                      // An action with a form, under the row (#1498): the
                      // certainty itself stays on the row as information.
                      key: "evidence",
                      label: "Update evidence…",
                      opensForm: true,
                      onSelect: () => {
                        setEditing(null);
                        setStating(null);
                        setEvidencing(i.transaction_id);
                      },
                    },
                    ...(i.pinned
                      ? [
                          {
                            key: "reset",
                            label: "Reset",
                            hint: "Undo your override — the rule's date, name and estimate come back",
                            onSelect: () => reset.mutate(i.transaction_id),
                          },
                        ]
                      : []),
                    {
                      key: "skip",
                      label: "Skip",
                      hint: "Skip this occurrence — it will not come back",
                      destructive: true,
                      onSelect: () => skip.mutate(i.transaction_id),
                    },
                  ]}
                >
                  {stating === i.transaction_id ? (
                    <span className="flex flex-wrap items-center gap-1">
                      <Input
                        ref={focusSoon}
                        className="w-32"
                        value={statement.balance}
                        onChange={(e) => setStatement({ ...statement, balance: e.target.value })}
                        placeholder="statement balance"
                        aria-label="Statement balance (as printed)"
                      />
                      <Input
                        className="w-36"
                        type="date"
                        value={statement.closed}
                        onChange={(e) => setStatement({ ...statement, closed: e.target.value })}
                        aria-label="Statement closing date"
                      />
                      <Input
                        className="w-28"
                        value={statement.minimum}
                        onChange={(e) => setStatement({ ...statement, minimum: e.target.value })}
                        placeholder="minimum due"
                        aria-label="Minimum payment due (optional)"
                      />
                      <Button size="sm" onClick={() => record.mutate(i.transaction_id)}>
                        Save
                      </Button>
                      <Button size="sm" variant="ghost" onClick={() => setStating(null)}>
                        Cancel
                      </Button>
                    </span>
                  ) : editing === i.transaction_id ? (
                    <span className="flex flex-wrap items-center gap-1">
                      <Input
                        ref={focusSoon}
                        className="w-28"
                        value={draft.amount}
                        onChange={(e) => setDraft({ ...draft, amount: e.target.value })}
                        placeholder="amount"
                        aria-label="Amount"
                      />
                      <Input
                        className="w-36"
                        type="date"
                        value={draft.date}
                        onChange={(e) => setDraft({ ...draft, date: e.target.value })}
                        aria-label="Date"
                      />
                      <Button size="sm" onClick={() => override.mutate(i)}>
                        Save
                      </Button>
                      <Button size="sm" variant="ghost" onClick={() => setEditing(null)}>
                        Cancel
                      </Button>
                    </span>
                  ) : null}
                </OccurrenceActions>
              </>}</Td>
            </>}
            </LiveScheduleOccurrenceRow>
            {evidencing === i.transaction_id && (
              <tr>
                <Td colSpan={5}>
                  <EvidenceForm
                    transactionId={i.transaction_id}
                    firstRef={focusSoon}
                    onSaved={() => {
                      setEvidencing(null);
                      refresh();
                    }}
                    onCancel={() => setEvidencing(null)}
                  />
                </Td>
              </tr>
            )}
            </Fragment>
          ))}
        </tbody>
      </Table>
      {matched.length > 0 && <details className="mt-3">
        <summary>Recently matched occurrences ({matched.length}, up to 50)</summary>
        {matched.map(i => <div key={i.transaction_id} className="mt-2">
          <span>{formatDate(i.date)} · {formatMoney(i.amount, { currency })}</span>
          <OccurrenceCertainty value={i.certainty} />
          {i.change_note && <p className="whitespace-pre-wrap break-words text-xs text-muted-foreground">{i.change_note}</p>}
        </div>)}
      </details>}
      {error && <ErrorText>{error}</ErrorText>}
    </div>
  );
}

function LiveScheduleOccurrenceRow({ instance, scheduleId, scheduleName, currency, children, ...props }: Omit<ComponentProps<"tr">, "children"> & {
  instance: InstanceOut;
  scheduleId: string;
  scheduleName: string;
  currency?: string | null;
  children: (tag: ReactNode, previous?: (field: "date" | "amount" | "slot" | "status") => string | null | undefined) => ReactNode;
}) {
  const {
    transaction_id, date, occurrence_date,
  } = instance;
  const pickable = usePickable<HTMLTableRowElement>(
    { kind: "schedule_item", schedule_id: scheduleId, ...(occurrence_date ? { occurrence_date } : {}) },
    `Scheduled item · ${scheduleName} · ${formatDate(date)}`,
  );
  const highlight = useLiveHighlight(
    "transaction", transaction_id,
    {
      date: occurrenceDate(instance),
      amount: occurrenceAmount(instance, currency),
      slot: formatDate(occurrence_date),
      status: occurrenceStatus(instance),
    },
    pickable.element,
  );
  return <tr {...props} {...pickable.props} {...highlight?.props}>
    {children(highlight?.agent ? <AgentLiveTag /> : null, highlight?.previous)}
  </tr>;
}

const occurrenceDate = (i: InstanceOut) => formatDueDate(i.date, i.certainty?.date_estimated);

const occurrenceAmount = (i: InstanceOut, currency?: string | null) =>
  (i.certainty?.amount_estimated ? formatEstimate : formatMoney)(i.amount, { currency });

function occurrenceStatus(instance: InstanceOut) {
  return instance.status === "pending" ? "Entered" : instance.overdue ? "overdue" : null;
}

/* --------------------------------------------------------------------------
 * Page: scheduled transactions grouped by account
 * ------------------------------------------------------------------------ */

/** A schedule on the page, listed once (#1899): `account` is where it is
 * listed and `amount` is in that account's sign: the next payment's, or the
 * schedule's own when none is to come (paused or ended). A transfer is listed under
 * the account the money leaves, with `other` the account it pays: its own
 * account, or the other one when its amount is positive (money into its own
 * account), the amount then negated. */
type Row = { schedule: ScheduleOut; account?: AccountOut; other?: AccountOut; amount: string | null };

function rowOf(s: ScheduleOut, byId: Map<string, AccountOut>): Row {
  const own = byId.get(s.account_id);
  const counterparty = s.counterparty_account_id ? byId.get(s.counterparty_account_id) : undefined;
  const amount = (s.next_due ? s.next_amount : s.amount) ?? null;
  return counterparty && amount != null && moneySign(amount) > 0
    ? { schedule: s, account: counterparty, other: own, amount: negateMoney(amount) }
    : { schedule: s, account: own, other: counterparty, amount };
}

/** The page's sections: one per account with a scheduled transaction of its
 * own, in the order the sidebar lists accounts (by group, favorites first;
 * #1897), each section's rows by next due and then by name. */
export function groupByAccount(
  schedules: ScheduleOut[],
  accounts: AccountOut[],
): { account: AccountOut; rows: Row[] }[] {
  const byId = new Map(accounts.map((a) => [a.id, a]));
  const groups = new Map<string, Row[]>();
  for (const s of schedules) {
    const row = rowOf(s, byId);
    if (!row.account) continue;
    const rows = groups.get(row.account.id) ?? [];
    rows.push(row);
    groups.set(row.account.id, rows);
  }
  const due = (r: Row) => r.schedule.next_due ?? "9999-12-31";
  return groupAccounts(accounts)
    .flatMap((g) => g.rows)
    .flatMap((account) => {
      const rows = groups.get(account.id);
      if (!rows) return [];
      rows.sort((a, b) => due(a).localeCompare(due(b)) || a.schedule.name.localeCompare(b.schedule.name));
      return [{ account, rows }];
    });
}

export default function Schedules() {
  const qc = useQueryClient();
  // `?edit=<schedule id>` opens that schedule's form (a late bill's "Edit
  // schedule", #1188). A paused schedule can have a late bill too, so the
  // list is read with every status until the form has opened.
  const [params, setParams] = useSearchParams();
  const editParam = params.get("edit");
  const linkedSchedule = params.get("schedule");
  const [statusFilter, setStatusFilter] = useState<"active" | "paused" | "ended" | "all">(
    editParam || linkedSchedule ? "all" : "active",
  );
  useAgentPageFilters({ status: statusFilter });
  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState<ScheduleOut | null>(null);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  useEffect(() => {
    if (!linkedSchedule) return;
    setStatusFilter("all");
    setExpanded(linkedSchedule);
  }, [linkedSchedule]);

  const accounts = useQuery({
    queryKey: ["accounts", "schedules-page"],
    queryFn: async () => {
      const { data, error: err } = await api.GET("/accounts", {
        params: { query: { include_balances: false, include_hidden: true, include_closed: true } },
      });
      if (err) throw new Error(errorDetail(err));
      return data ?? [];
    },
  });
  const schedules = useQuery({
    queryKey: ["schedules", statusFilter],
    queryFn: async () => {
      const { data, error: err } = await api.GET("/schedules", {
        params: { query: statusFilter === "all" ? {} : { status: [statusFilter] } },
      });
      if (err) throw new Error(errorDetail(err));
      return data ?? [];
    },
  });
  // The open total, not the length of one capped inbox page (#386 review).
  const suggestionCounts = useQuery({
    queryKey: ["suggestions", "counts"],
    queryFn: async () => (await api.GET("/suggestions/counts")).data,
  });
  const suggestionsOpen = suggestionCounts.data?.total ?? 0;

  // Once, when the list answers: an ended schedule is not edited, and one
  // that is not listed opens nothing. The parameter goes either way, so a
  // reload does not reopen a form the person closed.
  useEffect(() => {
    if (!editParam || !schedules.data) return;
    const found = schedules.data.find((s) => s.id === editParam);
    if (found && found.status !== "ended") {
      setCreating(false);
      setEditing(found);
    }
    setParams(
      (p) => {
        p.delete("edit");
        return p;
      },
      { replace: true },
    );
  }, [editParam, schedules.data, setParams]);

  const categoryName = useCategoryNames();
  const allAccounts = accounts.data ?? [];
  const realAccounts = allAccounts.filter((a) => !a.is_virtual);
  const accountById = new Map(allAccounts.map((a) => [a.id, a]));
  const realById = new Map(realAccounts.map((a) => [a.id, a]));
  const groups = groupByAccount(schedules.data ?? [], realAccounts);
  // The form is named as the row it opened from, never by the memo (#1609).
  const editingName =
    editing &&
    rowLabels(
      rowOf(editing, realById),
      accountById.get(editing.account_id)?.name ?? "scheduled transaction",
      categoryName,
    ).who;
  // A new scheduled transaction starts on the first open account listed.
  const defaultAccount =
    groups.find((g) => !g.account.closed_at)?.account.path || realAccounts.find((a) => !a.closed_at)?.path || "";

  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["schedules"] });
    qc.invalidateQueries({ queryKey: ["forecast"] });
    qc.invalidateQueries({ queryKey: ["balance-chart"] });
    qc.invalidateQueries({ queryKey: ["suggestions"] });
  };
  const action = useMutation({
    mutationFn: async ({ id, verb }: { id: string; verb: "pause" | "resume" | "end" }) => {
      const params = { path: { schedule_id: id } };
      const { error: err } =
        verb === "pause"
          ? await api.POST("/schedules/{schedule_id}/pause", { params })
          : verb === "resume"
            ? await api.POST("/schedules/{schedule_id}/resume", { params })
            : await api.POST("/schedules/{schedule_id}/end", { params });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: refresh,
    onError: (e) => setError(e.message),
  });
  const detect = useMutation({
    mutationFn: async () => {
      const { data, error: err } = await api.POST("/schedules/detect");
      if (err) throw new Error(errorDetail(err));
      return data;
    },
    onSuccess: (data) => {
      refresh();
      setNotice(
        data
          ? `Detection found ${data.created} new suggestion${data.created === 1 ? "" : "s"} and refreshed ${data.refreshed}.`
          : "Detection ran.",
      );
    },
    onError: (e) => setError(e.message),
  });

  return (
    <div className="space-y-6">
      <PageHeader
        title="Bills & income"
        actions={
          <>
            <select
              className={selectClass}
              aria-label="Show status"
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value as typeof statusFilter)}
            >
              <option value="active">Active</option>
              <option value="paused">Paused</option>
              <option value="ended">Ended</option>
              <option value="all">All</option>
            </select>
            <Button variant="outline" disabled={detect.isPending} onClick={() => detect.mutate()}>
              Detect now
            </Button>
            <Button
              onClick={() => {
                setEditing(null);
                setCreating(true);
              }}
            >
              New scheduled transaction
            </Button>
          </>
        }
      />
      {suggestionsOpen > 0 && (
        <p className="text-sm text-muted-foreground">
          {suggestionsOpen} suggestion{suggestionsOpen === 1 ? " awaits" : "s await"} a decision on the{" "}
          <Link to={ATTENTION_PAGE} className="underline">
            Needs attention
          </Link>{" "}
          page.
        </p>
      )}
      {notice && <p className="text-sm text-muted-foreground">{notice}</p>}
      {error && <ErrorText>{error}</ErrorText>}

      {creating && accounts.data && (
        <ScheduleForm
          accounts={accounts.data}
          defaultAccount={defaultAccount}
          onDone={() => {
            setCreating(false);
            refresh();
          }}
          onCancel={() => setCreating(false)}
        />
      )}
      {editing && accounts.data && (
        <ScheduleForm
          key={editing.id}
          accounts={accounts.data}
          existing={editing}
          name={editingName}
          onDone={() => {
            setEditing(null);
            refresh();
          }}
          onCancel={() => setEditing(null)}
        />
      )}

      <QueryState
        query={schedules}
        what="scheduled transactions"
        empty={
          <Card>
            <p className="text-sm text-muted-foreground">
              No {statusFilter === "all" ? "" : statusFilter + " "}scheduled transactions yet — create one, or
              run detection and accept what Purser finds.
            </p>
          </Card>
        }
      />
      {groups.map(({ account, rows }) => {
        const next = rows
          .map((r) => r.schedule)
          .filter((s) => s.next_due)
          .sort((a, b) => a.next_due!.localeCompare(b.next_due!))[0];
        return (
          <section key={account.id} aria-label={account.name}>
            <Card>
              <div className="mb-2 flex flex-wrap items-baseline gap-x-3 gap-y-1">
                <h2 className="text-lg font-semibold">{account.name}</h2>
                <span className="text-sm text-muted-foreground">
                  {rows.length} scheduled{next ? ` · next due ${nextDue(next)}` : ""}
                </span>
                <span className="grow" />
                {/* The forecast lives on the account's page (#1144); the link
                    opens it at 30 days whatever the type's default. */}
                <Link
                  to={`/accounts/${account.id}?forecast=30`}
                  aria-label={`View forecast for ${account.name}`}
                  className="text-sm font-medium text-primary hover:underline"
                >
                  View forecast →
                </Link>
              </div>
              <ul className="divide-y divide-border lg:hidden">
                {rows.map((row) => {
                  const key = row.schedule.id;
                  const isExpanded = expanded === key;
                  return (
                    <ScheduleItem
                      categoryName={categoryName}
                      key={key}
                      row={row}
                      accountName={account.name}
                      cardPayment={
                        !!row.schedule.counterparty_account_id &&
                        accountById.get(row.schedule.counterparty_account_id)?.type === "credit_card"
                      }
                      expanded={isExpanded}
                      onToggle={() => setExpanded(isExpanded ? null : key)}
                      onEdit={() => {
                        setCreating(false);
                        setEditing(row.schedule);
                        window.scrollTo?.({ top: 0, behavior: "smooth" });
                      }}
                      onAction={(verb) => action.mutate({ id: row.schedule.id, verb })}
                    />
                  );
                })}
              </ul>
              <div className="hidden lg:block">
                {/* The last four columns do not wrap a plain value, so each has the width its
                    text needs. Tight cells fit them all beside the sidebar at
                    lg; with less room the table scrolls in its card, like the
                    register, instead of overlapping (#1558). */}
                <Table className="min-w-[38.75rem] table-fixed [&>*>tr>*]:px-2">
                  <colgroup>
                    <col />
                    <col className="w-[13.5%]" />
                    <col className="w-[14.5%]" />
                    <col className="w-29" />
                    <col className="w-27" />
                    <col className="w-19.5" />
                    <col className="w-12" />
                  </colgroup>
                  <thead>
                    <tr>
                      <Th>Payee or account</Th>
                      <Th>Category</Th>
                      <Th>Repeats</Th>
                      <Th className="text-right">Amount</Th>
                      <Th>Next due</Th>
                      <Th>Status</Th>
                      <Th>
                        <span className="sr-only">Actions</span>
                      </Th>
                    </tr>
                  </thead>
                  <tbody>
                    {rows.map((row) => {
                      const key = row.schedule.id;
                      const isExpanded = expanded === key;
                      return (
                        <ScheduleRow
                          categoryName={categoryName}
                          key={key}
                          row={row}
                          accountName={account.name}
                          cardPayment={
                            !!row.schedule.counterparty_account_id &&
                            accountById.get(row.schedule.counterparty_account_id)?.type === "credit_card"
                          }
                          expanded={isExpanded}
                          onToggle={() => setExpanded(isExpanded ? null : key)}
                          onEdit={() => {
                            setCreating(false);
                            setEditing(row.schedule);
                            window.scrollTo?.({ top: 0, behavior: "smooth" });
                          }}
                          onAction={(verb) => action.mutate({ id: row.schedule.id, verb })}
                        />
                      );
                    })}
                  </tbody>
                </Table>
              </div>
            </Card>
          </section>
        );
      })}
    </div>
  );
}

type RowProps = {
  row: Row;
  /** The account the row is listed under. */
  accountName: string;
  /** Category path -> name (#541): the table shows names, never paths. */
  categoryName: PathName;
  cardPayment: boolean;
  expanded: boolean;
  onToggle: () => void;
  onEdit: () => void;
  onAction: (verb: "pause" | "resume" | "end") => void;
};

const tagNames = (s: ScheduleOut) => (s.tags ?? []).map((tag) => tag.name).join(", ");

const nextDue = (s: ScheduleOut) => formatDueDate(s.next_due, s.next_due_estimated);

/** What a row is called (#1186): a transfer by the account it pays, anything
 * else by its payee; with no payee by its category, else by its account.
 * Never the memo, so never the server's `name`, which is the memo when the
 * schedule has one. */
function rowLabels({ schedule: s, other, amount }: Row, accountName: string, categoryName: PathName) {
  const isTransfer = !!s.counterparty_account_id;
  const who = isTransfer
    ? `Transfer to ${other?.name ?? "another account"}`
    : s.payee || (s.category_path ? categoryName(s.category_path) : accountName);
  const estimated = s.next_due ? s.next_amount_estimated : s.amount_type === "estimated";
  const options = { currency: s.currency };
  // An estimate reads "≈ −$95.00", heard as "estimated −$95.00" (#556), and
  // says where it comes from; with no amount to show, the "—" says why.
  const amountText = estimated ? (
    <EstimatedAmount value={amount} source={s.next_amount_source} {...options} />
  ) : (
    <Hint focusable clickToOpen text={amount == null ? s.next_amount_source : null}>
      <span>{formatMoney(amount, options)}</span>
    </Hint>
  );
  const amountLabel = (estimated ? formatEstimate : formatMoney)(amount, options);
  const amountClass = `whitespace-nowrap font-semibold tabular-nums${estimated ? " text-muted-foreground" : ""}`;
  return { isTransfer, who, amountText, amountLabel, amountClass };
}

/** A scheduled transaction's own actions in one ⋯ menu (#1498, decision
 * 418): its occurrences panel first (skip, override, a card statement; the
 * row's name opens the editor, #1186), then Edit, Pause or Resume, and End
 * (destructive, confirmed). */
function RowActions({
  s,
  who,
  expanded,
  onToggle,
  onEdit,
  onAction,
}: { s: ScheduleOut; /** The row's name, as shown. */ who: string } & Pick<
  RowProps,
  "expanded" | "onToggle" | "onEdit" | "onAction"
>) {
  const actions: RowAction[] = [
    { key: "occurrences", label: expanded ? "Hide occurrences" : "Show occurrences", onSelect: onToggle },
  ];
  if (s.status !== "ended") actions.push({ key: "edit", label: "Edit…", onSelect: onEdit });
  if (s.status === "active") actions.push({ key: "pause", label: "Pause", onSelect: () => onAction("pause") });
  if (s.status === "paused") actions.push({ key: "resume", label: "Resume", onSelect: () => onAction("resume") });
  if (s.status !== "ended")
    actions.push({
      key: "end",
      label: "End…",
      destructive: true,
      onSelect: () => {
        if (window.confirm(`End ${who}? This is permanent; history stays.`)) onAction("end");
      },
    });
  return <RowMenu name={who} actions={actions} />;
}

/** An expected occurrence's actions (#1498): its form while one is open
 * (Override, Statement), else its ⋯ menu, which takes focus back when the
 * form closes. */
function OccurrenceActions({
  name,
  open,
  actions,
  children,
}: {
  name: string;
  open: boolean;
  actions: RowAction[];
  children: ReactNode;
}) {
  const menu = useFocusOnClose(open);
  // A form in the cell replaces the menu; one under the row leaves it.
  return children ? <>{children}</> : (
    <span className="flex justify-end">
      <RowMenu ref={menu} name={name} actions={actions} />
    </span>
  );
}

function StatusBadge({ status }: { status: string }) {
  return (
    <Badge variant={status === "active" ? "green" : status === "paused" ? "amber" : "default"}>{status}</Badge>
  );
}

/** A row's name: it opens the editor, as the row's Edit button does. An
 * ended schedule is not edited, so its name is plain text. */
function RowName({ s, who, onEdit }: { s: ScheduleOut; who: string; onEdit: () => void }) {
  if (s.status === "ended") return <span className="font-medium">{who}</span>;
  return (
    <button type="button" className="text-left font-medium underline-offset-2 hover:underline" onClick={onEdit}>
      {who}
    </button>
  );
}

/** Phone layout: one stacked item per scheduled transaction. */
function ScheduleItem({ row, accountName, categoryName, cardPayment, expanded, onToggle, onEdit, onAction }: RowProps) {
  const s = row.schedule;
  const { who, amountText, amountLabel, amountClass } = rowLabels(row, accountName, categoryName);
  const pickable = usePickable<HTMLLIElement>({ kind: "schedule_item", schedule_id: s.id }, `Scheduled item · ${who}`);
  const tags = tagNames(s);
  const cadence = [cadenceLabel(s.rrule, s.dtstart), s.next_due ? `next ${nextDue(s)}` : null].filter(Boolean).join(" · ");
  const highlight = useLiveHighlight("schedule", s.id, { who, amountLabel, cadence, tags, status: s.status }, pickable.element);
  return (
    <li {...pickable.props} {...highlight?.props} className="py-3 text-sm">
      <div className="flex flex-wrap items-baseline justify-between gap-3">
        <div className="min-w-0 break-words">
          <RowName s={s} who={who} onEdit={onEdit} />
          <PreviousValue previous={highlight?.previous("who")} current={who} />
          {highlight?.agent && <div><AgentLiveTag /></div>}
        </div>
        <div className="text-right">
          <span className={amountClass}>{amountText}</span>
          <PreviousValue previous={highlight?.previous("amountLabel")} current={amountLabel} />
        </div>
      </div>
      <p className="mt-1 text-muted-foreground">
        {cadence}
        {s.timing_window && <span className="block tabular-nums">{timingWindowText(s.timing_window)}</span>}
        <PreviousValue previous={highlight?.previous("cadence")} current={cadence} />
      </p>
      <TagLabels tags={s.tags ?? []} className="mt-1" />
      <PreviousValue previous={highlight?.previous("tags")} current={tags} />
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <StatusBadge status={s.status} />
        <PreviousValue previous={highlight?.previous("status")} current={s.status} />
        <RowActions s={s} who={who} expanded={expanded} onToggle={onToggle} onEdit={onEdit} onAction={onAction} />
      </div>
      {expanded && (
        <div className="mt-2 overflow-x-auto">
          <InstancesPanel scheduleId={s.id} scheduleName={who} cardPayment={cardPayment} />
        </div>
      )}
    </li>
  );
}

function ScheduleRow({ row, accountName, categoryName, cardPayment, expanded, onToggle, onEdit, onAction }: RowProps) {
  const s = row.schedule;
  const { isTransfer, who, amountText, amountLabel, amountClass } = rowLabels(row, accountName, categoryName);
  const pickable = usePickable<HTMLTableRowElement>({ kind: "schedule_item", schedule_id: s.id }, `Scheduled item · ${who}`);
  const fields = {
    who,
    amountLabel,
    cadence: cadenceLabel(s.rrule, s.dtstart),
    due: nextDue(s),
    status: s.status,
    category: isTransfer ? "Transfer" : categoryName(s.category_path),
    tags: tagNames(s),
  };
  const highlight = useLiveHighlight("schedule", s.id, fields, pickable.element);
  return (
    <>
      <tr {...pickable.props} {...highlight?.props}>
        <Td className="break-words">
          <RowName s={s} who={who} onEdit={onEdit} />
          <PreviousValue previous={highlight?.previous("who")} current={who} />
          {highlight?.agent && <div><AgentLiveTag /></div>}
        </Td>
        <Td className="text-muted-foreground">
          {/* Cut off when long: the Hint shows it whole; its text is whole for a screen reader. */}
          <Hint announced text={isTransfer || !s.category_path ? null : categoryName(s.category_path)}>
            <div className="truncate">{fields.category}</div>
          </Hint>
          <PreviousValue previous={highlight?.previous("category")} current={fields.category} />
          <TagLabels tags={s.tags ?? []} className="mt-1" />
          <PreviousValue previous={highlight?.previous("tags")} current={fields.tags} />
        </Td>
        <Td>{fields.cadence}<PreviousValue previous={highlight?.previous("cadence")} current={fields.cadence} /></Td>
        <Td className={`${amountClass} text-right`}>
          {amountText}
          <PreviousValue previous={highlight?.previous("amountLabel")} current={amountLabel} />
        </Td>
        {/* A plain date fits the column; "around" and the window take lines of their own. */}
        <Td>
          {s.next_due_estimated
            ? <EstimatedDate text={formatDate(s.next_due)} />
            : <span className="whitespace-nowrap">{fields.due}</span>}
          <PreviousValue previous={highlight?.previous("due")} current={fields.due} />
          {s.timing_window && (
            <div className="text-xs text-muted-foreground tabular-nums">{timingWindowText(s.timing_window)}</div>
          )}
        </Td>
        <Td>
          <StatusBadge status={s.status} />
          <PreviousValue previous={highlight?.previous("status")} current={fields.status} />
        </Td>
        <Td className="text-right">
          <RowActions s={s} who={who} expanded={expanded} onToggle={onToggle} onEdit={onEdit} onAction={onAction} />
        </Td>
      </tr>
      {expanded && (
        <tr>
          <Td colSpan={7}>
            <InstancesPanel scheduleId={s.id} scheduleName={who} cardPayment={cardPayment} />
          </Td>
        </tr>
      )}
    </>
  );
}
