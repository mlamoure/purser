/** Bills & income page (#236, #535; #1144): the rules behind each account's
 * forecast, which the account's own page draws. Every scheduled transaction is
 * listed under its account (a transfer under both of its accounts), each
 * account linking to its forecast, with
 * pause / resume / end, "Detect now" into the suggestions inbox, a
 * per-schedule instance panel (skip / override / reset, a card payment's
 * statement balance) and the create/edit form (payee + memo, #534). A row is
 * named by its payee, else its category, else its account, and its name opens
 * the form; the memo is shown in the form only (#1186). The page dogfoods the
 * same REST surface agents use. */

import { useEffect, useState, type ReactNode } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, errorDetail } from "../lib/api";
import { overrideBody } from "../lib/utils";
import { formatMoney, negateMoney } from "../lib/money";
import { formatDate } from "../lib/dates";
import { ATTENTION_PAGE } from "../lib/attention";
import { amountBasisLabel } from "../lib/labels";
import { useCategoryNames, type PathName } from "../lib/names";
import type { components } from "../api/schema";
import { EstimatedAmount } from "../components/EstimatedAmount";
import { OccurrenceCertainty, OccurrenceEvidence } from "../components/OccurrenceCertainty";
import { Hint } from "../components/Tooltip";
import { Badge, Button, Card, ErrorText, Input, Table, Td, Th } from "../components/ui";
import { QueryState } from "../components/QueryState";
import { PageHeader } from "../components/PageHeader";
import { cadenceLabel, selectClass } from "./schedules/cadence";
import ScheduleForm from "./schedules/ScheduleForm";

export { cadenceLabel };

type ScheduleOut = components["schemas"]["ScheduleOut"];
type ScheduleDetail = components["schemas"]["ScheduleDetail"];
type AccountOut = components["schemas"]["AccountOut"];

/* --------------------------------------------------------------------------
 * Instances panel (skip / override / reset / statement)
 * ------------------------------------------------------------------------ */

type InstanceOut = ScheduleDetail["instances"][number];

/** Where an instance's amount comes from (decision 80), when it is worth a
 * badge: a recorded card statement, a user's override, or the card's current
 * balance a card payment estimates from. */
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
  if (instance.basis === "counterparty_balance") return <Badge>current balance</Badge>;
  // Statement cycle (#674): a closed statement is known, the rest projected.
  if (instance.basis === "statement_close") return <Badge variant="green">closed statement</Badge>;
  if (instance.basis === "cycle_projection") return <Badge>projected statement</Badge>;
  if (instance.basis === "statement_average" || instance.basis === "same_cycle_last_year")
    return <Badge>{amountBasisLabel(instance.basis)}</Badge>;
  return null;
}

export function InstancesPanel({
  scheduleId,
  cardPayment = false,
}: {
  scheduleId: string;
  /** a payment to a credit card: offers recording its statement balance */
  cardPayment?: boolean;
}) {
  const qc = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  const [draft, setDraft] = useState<{ amount: string; date: string }>({ amount: "", date: "" });
  // The card statement form (#351): the balance as printed and its closing date.
  const [stating, setStating] = useState<string | null>(null);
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
  };
  const skip = useMutation({
    mutationFn: async (txId: string) => {
      const { error: err } = await api.POST("/transactions/{tx_id}/void", { params: { path: { tx_id: txId } } });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: refresh,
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
        <thead>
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
            <tr key={i.transaction_id}>
              <Td className="whitespace-nowrap">{formatDate(i.date)}</Td>
              <Td className="whitespace-nowrap text-muted-foreground">{formatDate(i.occurrence_date)}</Td>
              <Td className="text-right">{formatMoney(i.amount, { currency })}</Td>
              <Td>
                <span className="flex gap-1">
                  {i.overdue && <Badge variant="red">overdue</Badge>}
                  <BasisBadge instance={i} currency={currency} />
                  <OccurrenceCertainty value={i.certainty} />
                </span>
              </Td>
              <Td>
                <OccurrenceEvidence transactionId={i.transaction_id} onSaved={refresh} />
                {stating === i.transaction_id ? (
                  <span className="flex flex-wrap items-center gap-1">
                    <Input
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
                      className="w-28"
                      value={draft.amount}
                      onChange={(e) => setDraft({ ...draft, amount: e.target.value })}
                      placeholder="amount"
                    />
                    <Input
                      className="w-36"
                      type="date"
                      value={draft.date}
                      onChange={(e) => setDraft({ ...draft, date: e.target.value })}
                    />
                    <Button size="sm" onClick={() => override.mutate(i)}>
                      Save
                    </Button>
                    <Button size="sm" variant="ghost" onClick={() => setEditing(null)}>
                      Cancel
                    </Button>
                  </span>
                ) : (
                  <span className="flex gap-1">
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={() => {
                        setDraft({ amount: i.amount ?? "", date: i.date });
                        setStating(null);
                        setEditing(i.transaction_id);
                      }}
                    >
                      Override
                    </Button>
                    {cardPayment && (
                      <Hint text="Record the card statement balance this payment pays">
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={() => {
                            setStatement({
                              balance: i.statement_balance ?? "",
                              closed: i.statement_date ?? "",
                              minimum: i.minimum_due ?? "",
                            });
                            setEditing(null);
                            setStating(i.transaction_id);
                          }}
                        >
                          Statement
                        </Button>
                      </Hint>
                    )}
                    {i.pinned && (
                      <Hint text="Undo your override — the rule's date, name and estimate come back">
                        <Button size="sm" variant="ghost" onClick={() => reset.mutate(i.transaction_id)}>
                          Reset
                        </Button>
                      </Hint>
                    )}
                    <Hint text="Skip this occurrence — it will not come back">
                      <Button size="sm" variant="ghost" onClick={() => skip.mutate(i.transaction_id)}>
                        Skip
                      </Button>
                    </Hint>
                  </span>
                )}
              </Td>
            </tr>
          ))}
        </tbody>
      </Table>
      {matched.length > 0 && <details className="mt-3">
        <summary>Recently matched occurrences ({matched.length}, up to 50)</summary>
        {matched.map(i => <div key={i.transaction_id} className="mt-2">
          <span>{formatDate(i.date)} · {formatMoney(i.amount, { currency })}</span>
          <OccurrenceCertainty value={i.certainty} />
        </div>)}
      </details>}
      {error && <ErrorText>{error}</ErrorText>}
    </div>
  );
}

/* --------------------------------------------------------------------------
 * Page: scheduled transactions grouped by account
 * ------------------------------------------------------------------------ */

/** A schedule as one account sees it: a transfer is listed under both of
 * its accounts (#535), the counterparty's copy marked `mirror`, with the
 * amount in that account's sign. */
type Row = { schedule: ScheduleOut; mirror: boolean; other?: AccountOut };

/** The other side's leg: flip the sign of a decimal string (no floats). */
export function negateAmount(value: string | null | undefined): string | null {
  return value == null ? null : negateMoney(value);
}

export function groupByAccount(
  schedules: ScheduleOut[],
  accounts: AccountOut[],
): { account: AccountOut; rows: Row[] }[] {
  const byId = new Map(accounts.map((a) => [a.id, a]));
  const groups = new Map<string, Row[]>();
  const push = (accountId: string, row: Row) => {
    const rows = groups.get(accountId) ?? [];
    rows.push(row);
    groups.set(accountId, rows);
  };
  for (const s of schedules) {
    const other = s.counterparty_account_id ? byId.get(s.counterparty_account_id) : undefined;
    push(s.account_id, { schedule: s, mirror: false, other });
    if (s.counterparty_account_id) {
      push(s.counterparty_account_id, { schedule: s, mirror: true, other: byId.get(s.account_id) });
    }
  }
  const due = (r: Row) => r.schedule.next_due ?? "9999-12-31";
  return [...groups.entries()]
    .filter(([id]) => byId.has(id))
    .map(([id, rows]) => ({
      account: byId.get(id)!,
      rows: rows.sort((a, b) => due(a).localeCompare(due(b)) || a.schedule.name.localeCompare(b.schedule.name)),
    }))
    .sort((a, b) => a.account.name.localeCompare(b.account.name));
}

export default function Schedules() {
  const qc = useQueryClient();
  // `?edit=<schedule id>` opens that schedule's form (a late bill's "Edit
  // schedule", #1188). A paused schedule can have a late bill too, so the
  // list is read with every status until the form has opened.
  const [params, setParams] = useSearchParams();
  const editParam = params.get("edit");
  const [statusFilter, setStatusFilter] = useState<"active" | "paused" | "ended" | "all">(
    editParam ? "all" : "active",
  );
  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState<ScheduleOut | null>(null);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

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
  const groups = groupByAccount(schedules.data ?? [], realAccounts);
  // A new scheduled transaction starts on the first open account listed.
  const defaultAccount =
    groups.find((g) => !g.account.closed_at)?.account.path || realAccounts.find((a) => !a.closed_at)?.path || "";

  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["schedules"] });
    qc.invalidateQueries({ queryKey: ["forecast"] });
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
        const next = rows.map((r) => r.schedule.next_due).filter(Boolean).sort()[0];
        return (
          <section key={account.id} aria-label={account.name}>
            <Card>
              <div className="mb-2 flex flex-wrap items-baseline gap-x-3 gap-y-1">
                <h2 className="text-lg font-semibold">{account.name}</h2>
                <span className="text-sm text-muted-foreground">
                  {rows.length} scheduled{next ? ` · next due ${formatDate(next)}` : ""}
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
                  const key = `${account.id}:${row.schedule.id}`;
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
                      expanded={expanded === key}
                      onToggle={() => setExpanded(expanded === key ? null : key)}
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
                <Table className="table-fixed">
                  <colgroup>
                    <col className="w-[20%]" />
                    <col className="w-[12%]" />
                    <col className="w-[13%]" />
                    <col className="w-[11%]" />
                    <col className="w-[12%]" />
                    <col className="w-[8%]" />
                    <col className="w-[24%]" />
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
                      const key = `${account.id}:${row.schedule.id}`;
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
                          expanded={expanded === key}
                          onToggle={() => setExpanded(expanded === key ? null : key)}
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

/** What a row is called (#1186): a transfer by its other account, anything
 * else by its payee; with no payee by its category, else by its account.
 * Never the memo, so never the server's `name`, which is the memo when the
 * schedule has one. */
function rowLabels({ schedule: s, mirror, other }: Row, accountName: string, categoryName: PathName) {
  const isTransfer = !!s.counterparty_account_id;
  const otherName = other?.name ?? "another account";
  const who = isTransfer
    ? mirror
      ? `Transfer from ${otherName}`
      : `Transfer to ${otherName}`
    : s.payee || (s.category_path ? categoryName(s.category_path) : accountName);
  const amount = mirror ? negateAmount(s.amount) : s.amount;
  const estimated = s.amount_type === "estimated";
  // An estimate reads "≈ −$95.00", heard as "estimated −$95.00" (#556).
  const amountText: ReactNode = estimated ? (
    s.estimate_basis === "counterparty_balance" ? (
      "pays balance"
    ) : amount != null ? (
      <EstimatedAmount value={amount} currency={s.currency} />
    ) : (
      "from history"
    )
  ) : (
    formatMoney(amount, { currency: s.currency })
  );
  // Muted, with where the estimate comes from as a Hint: table and phone list.
  const amountClass = `whitespace-nowrap${estimated ? " text-muted-foreground" : ""}`;
  const amountTitle = estimated
    ? s.estimate_basis
      ? `Estimated from the ${amountBasisLabel(s.estimate_basis)}`
      : "Estimated from history"
    : undefined;
  return { isTransfer, who, amountText, amountClass, amountTitle };
}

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
  return (
    <span className="flex flex-wrap gap-1">
      {/* The occurrences panel (skip, override, a card statement): the row's
          name opens the editor, so the panel has its own button (#1186). */}
      <Button size="sm" variant="outline" aria-expanded={expanded} onClick={onToggle}>
        Occurrences
      </Button>
      {s.status !== "ended" && (
        <Button size="sm" variant="outline" onClick={onEdit}>
          Edit
        </Button>
      )}
      {s.status === "active" && (
        <Button size="sm" variant="ghost" onClick={() => onAction("pause")}>
          Pause
        </Button>
      )}
      {s.status === "paused" && (
        <Button size="sm" variant="ghost" onClick={() => onAction("resume")}>
          Resume
        </Button>
      )}
      {s.status !== "ended" && (
        <Button
          size="sm"
          variant="ghost"
          onClick={() => {
            if (window.confirm(`End ${who}? This is permanent; history stays.`)) onAction("end");
          }}
        >
          End
        </Button>
      )}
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
  const { who, amountText, amountClass, amountTitle } = rowLabels(row, accountName, categoryName);
  return (
    <li className="py-3 text-sm">
      <div className="flex items-baseline justify-between gap-3">
        <RowName s={s} who={who} onEdit={onEdit} />
        <Hint focusable text={amountTitle}>
          <span className={amountClass}>{amountText}</span>
        </Hint>
      </div>
      <p className="mt-1 text-muted-foreground">
        {[cadenceLabel(s.rrule, s.dtstart), s.next_due ? `next ${formatDate(s.next_due)}` : null].filter(Boolean).join(" · ")}
      </p>
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <StatusBadge status={s.status} />
        <RowActions s={s} who={who} expanded={expanded} onToggle={onToggle} onEdit={onEdit} onAction={onAction} />
      </div>
      {expanded && (
        <div className="mt-2 overflow-x-auto">
          <InstancesPanel scheduleId={s.id} cardPayment={cardPayment} />
        </div>
      )}
    </li>
  );
}

function ScheduleRow({ row, accountName, categoryName, cardPayment, expanded, onToggle, onEdit, onAction }: RowProps) {
  const s = row.schedule;
  const { isTransfer, who, amountText, amountClass, amountTitle } = rowLabels(row, accountName, categoryName);
  return (
    <>
      <tr>
        <Td>
          <RowName s={s} who={who} onEdit={onEdit} />
        </Td>
        {/* Cut off when long: the Hint shows it whole; the cell's text is whole for a screen reader. */}
        <Hint announced text={isTransfer || !s.category_path ? null : categoryName(s.category_path)}>
          <Td className="truncate text-muted-foreground">{isTransfer ? "Transfer" : categoryName(s.category_path)}</Td>
        </Hint>
        <Td>{cadenceLabel(s.rrule, s.dtstart)}</Td>
        <Td className={`${amountClass} text-right`}>
          <Hint focusable text={amountTitle}>
            <span>{amountText}</span>
          </Hint>
        </Td>
        <Td className="whitespace-nowrap">{formatDate(s.next_due)}</Td>
        <Td>
          <StatusBadge status={s.status} />
        </Td>
        <Td>
          <RowActions s={s} who={who} expanded={expanded} onToggle={onToggle} onEdit={onEdit} onAction={onAction} />
        </Td>
      </tr>
      {expanded && (
        <tr>
          <Td colSpan={7}>
            <InstancesPanel scheduleId={s.id} cardPayment={cardPayment} />
          </Td>
        </tr>
      )}
    </>
  );
}
