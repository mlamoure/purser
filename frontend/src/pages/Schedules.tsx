/** Bills & forecast page (#236, #535; the shared pieces #829): the rules behind the forecast.
 * The account forecast comes first; below it every scheduled transaction is
 * listed under its account (a transfer under both of its accounts), with
 * pause / resume / end, "Detect now" into the suggestions inbox, a
 * per-schedule instance panel (skip / override / reset, a card payment's
 * statement balance) and the create/edit form (payee + memo, #534). The page
 * dogfoods the same REST surface agents use. */

import { useMemo, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, errorDetail } from "../lib/api";
import { overrideBody } from "../lib/utils";
import { compareMoney, formatEstimate, formatMoney, negateMoney } from "../lib/money";
import { formatDate } from "../lib/dates";
import { ATTENTION_PAGE } from "../lib/attention";
import { amountBasisLabel } from "../lib/labels";
import { useCategoryNames, type PathName } from "../lib/names";
import type { ChartPoint } from "../lib/balanceChart";
import type { components } from "../api/schema";
import { EstimatedAmount } from "../components/EstimatedAmount";
import { OccurrenceCertainty, OccurrenceEvidence } from "../components/OccurrenceCertainty";
import { Badge, Button, Card, CardTitle, ErrorText, Input, Table, Td, Th } from "../components/ui";
import { QueryState } from "../components/QueryState";
import { PageHeader } from "../components/PageHeader";
import { TrendChart, type TrendBand, type TrendDot, type TrendMark, type TrendReference } from "../components/TrendChart";
import { cadenceLabel, selectClass } from "./schedules/cadence";
import ScheduleForm from "./schedules/ScheduleForm";

export { cadenceLabel };

type ScheduleOut = components["schemas"]["ScheduleOut"];
type ScheduleDetail = components["schemas"]["ScheduleDetail"];
type AccountOut = components["schemas"]["AccountOut"];
type ForecastOut = components["schemas"]["ForecastOut"];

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
      <Badge
        variant="green"
        title={`statement balance ${formatMoney(instance.statement_balance, { currency })}`}
      >
        {instance.statement_date ? `statement · closed ${formatDate(instance.statement_date)}` : "statement"}
      </Badge>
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
                      <Button
                        size="sm"
                        variant="outline"
                        title="Record the card statement balance this payment pays"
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
                    )}
                    {i.pinned && (
                      <Button
                        size="sm"
                        variant="ghost"
                        title="Undo your override — the rule's date, name and estimate come back"
                        onClick={() => reset.mutate(i.transaction_id)}
                      >
                        Reset
                      </Button>
                    )}
                    <Button
                      size="sm"
                      variant="ghost"
                      title="Skip this occurrence — it will not come back"
                      onClick={() => skip.mutate(i.transaction_id)}
                    >
                      Skip
                    </Button>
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
 * Forecast chart
 * ------------------------------------------------------------------------ */

type ForecastDays = 30 | 90 | 365;
const FORECAST_RANGES: { value: `${ForecastDays}`; label: string }[] = [
  { value: "30", label: "30d" },
  { value: "90", label: "90d" },
  { value: "365", label: "365d" },
];

/** The account forecast (#236, #829): the balance day by day, drawn by the
 * shared TrendChart in the balance chart's line style. Today is the first
 * point; the line turns dashed where it rests on projected occurrences (not
 * yet materialized), the low day is marked, each event is a dot (hollow when
 * projected) with its amount in the tooltip, and the estimate range is
 * shaded. The scale follows the balances (and a floor, when the account has
 * one), not zero. Hovering a day lists its events above the chart. */
export function ForecastChart({
  accountPath,
  currency,
}: {
  accountPath: string;
  /** The account's currency (USD when unknown). */
  currency?: string | null;
}) {
  const money = (value: string | null | undefined) => formatMoney(value, { currency });
  // An estimated event's amount reads "≈ −$95.00" (#556).
  const eventAmount = (e: { amount: string; certainty?: { amount_estimated: boolean } | null }) =>
    e.certainty?.amount_estimated ? formatEstimate(e.amount, { currency }) : money(e.amount);
  const [days, setDays] = useState<ForecastDays>(30);
  const forecast = useQuery({
    queryKey: ["forecast", accountPath, days],
    enabled: accountPath !== "",
    queryFn: async () => {
      const { data, error } = await api.GET("/forecast", {
        params: { query: { account: accountPath, days } },
      });
      if (error) throw new Error(errorDetail(error));
      return data as ForecastOut;
    },
  });
  const data = forecast.data;
  const view = useMemo(() => {
    if (!data || data.days.length === 0) return null;
    // Money stays decimal strings: the low day is picked by exact string
    // comparison; only TrendChart's pixel positions become numbers.
    const points: ChartPoint[] = data.days.map((d) => ({ date: d.date, balance: d.balance }));
    // The first day at the lowest balance.
    const lowIndex = points.reduce(
      (best, p, i) => (compareMoney(p.balance, points[best].balance) < 0 ? i : best),
      0,
    );
    // The estimate range band (#247), when every day carries one.
    const band: TrendBand[] | null = data.days.every((d) => d.low != null && d.high != null)
      ? data.days.map((d) => ({ low: d.low!, high: d.high! }))
      : null;
    const dots: TrendDot[] = data.days.flatMap((d, index) =>
      d.events.map((e) => ({
        index,
        hollow: e.projected,
        title:
          `${e.label} ${eventAmount(e)} · ${formatDate(d.date)}${e.projected ? " · projected" : ""}${e.overdue ? " · overdue" : ""}` +
          (e.basis ? ` · ${amountBasisLabel(e.basis)}` : "") +
          (e.range ? ` · ${money(e.range.low)} to ${money(e.range.high)}` : ""),
      })),
    );
    // Dashed from the step into the first projected occurrence.
    const firstProjected = data.days.findIndex((d) => d.events.some((e) => e.projected));
    const dashFrom = firstProjected < 0 ? undefined : Math.max(0, firstProjected - 1);
    const references: TrendReference[] = data.min_balance
      ? [{ id: "floor", value: data.min_balance, label: "Floor" }]
      : [];
    const marks: TrendMark[] = [{ index: lowIndex, label: "Low" }];
    return { points, lowIndex, band, dots, dashFrom, references, marks };
    // money and eventAmount change only with currency.
  }, [data, currency]);

  const label =
    view && data
      ? `Forecast for ${accountPath}: ${money(view.points[0].balance)} on ${formatDate(view.points[0].date)} to ` +
        `${money(view.points[view.points.length - 1].balance)} on ${formatDate(view.points[view.points.length - 1].date)}, ` +
        `low ${money(view.points[view.lowIndex].balance)} on ${formatDate(view.points[view.lowIndex].date)}. Use the arrow keys to read each day.`
      : `Forecast for ${accountPath}`;
  const dayOf = (date: string) => data?.days.find((d) => d.date === date);

  return (
    <div>
      <TrendChart
        points={view && view.points.length > 1 ? view.points : null}
        currency={currency ?? "USD"}
        label={label}
        drawKey={`${accountPath}:${days}`}
        loading={forecast.isLoading}
        error={forecast.error ? `Could not load the forecast: ${forecast.error.message}` : null}
        empty={data ? "Nothing to forecast yet." : null}
        nowIndex={0}
        marks={view?.marks}
        references={view?.references}
        dots={view?.dots}
        band={view?.band}
        dashFrom={view?.dashFrom}
        range={{
          value: `${days}` as `${ForecastDays}`,
          options: FORECAST_RANGES,
          onChange: (value) => setDays(Number(value) as ForecastDays),
        }}
        header={(hovered) => {
          const day = hovered ? dayOf(hovered.date) : undefined;
          return (
            <div className="flex min-h-7 flex-wrap items-baseline gap-x-2" aria-live="polite">
              {hovered ? (
                <>
                  <span className="text-lg font-semibold">{money(hovered.balance)}</span>
                  <span className="text-sm text-muted-foreground">
                    {formatDate(hovered.date)}
                    {day?.events.map((e) => ` · ${e.label} ${eventAmount(e)}`).join("")}
                  </span>
                </>
              ) : view ? (
                <>
                  <span className="text-sm text-muted-foreground">Low</span>
                  <span className="text-lg font-semibold">{money(view.points[view.lowIndex].balance)}</span>
                  <span className="text-sm text-muted-foreground">
                    on {formatDate(view.points[view.lowIndex].date)}
                  </span>
                </>
              ) : null}
            </div>
          );
        }}
      />
      {data && view && (
        <>
          <details className="mt-2 text-sm">
            <summary>Upcoming occurrences and estimate details</summary>
            <div className="max-h-80 space-y-2 overflow-auto">
              {data.days.flatMap(day => day.events.map((event, index) => <div key={`${day.date}-${index}`}>
                <span>
                  {formatDate(day.date)} · {event.label} ·{" "}
                  {event.certainty?.amount_estimated ? (
                    <EstimatedAmount value={event.amount} currency={currency} />
                  ) : (
                    money(event.amount)
                  )}
                </span>
                <span className="text-xs text-muted-foreground"> · Amount calculation: {event.basis ? amountBasisLabel(event.basis) : "not recorded"}</span>
                <OccurrenceCertainty value={event.certainty} />
                {event.certainty?.slot && <OccurrenceEvidence slot={event.certainty.slot} onSaved={() => { void forecast.refetch(); }} />}
              </div>))}
            </div>
          </details>
          <p className="mt-1 text-xs text-muted-foreground">
            {data.coverage.schedules_active === 0
              ? "No scheduled transactions are modeled on this account — the line is flat by construction."
              : `Modeled from ${data.coverage.schedules_active} scheduled transaction${data.coverage.schedules_active === 1 ? "" : "s"}: ${data.coverage.instances} instance${data.coverage.instances === 1 ? "" : "s"}, ${data.coverage.projected} projected (dashed, hollow dots).`}
            {data.coverage.suggestions_open > 0 && (
              <>
                {" "}
                <Link to="/" className="underline">
                  {data.coverage.suggestions_open} suggestion{data.coverage.suggestions_open === 1 ? "" : "s"} open
                </Link>
                .
              </>
            )}
            {(data.coverage.matches_pending ?? 0) > 0 &&
              ` ${data.coverage.matches_pending} awaiting match confirmation (left out as paid).`}
            {data.first_shortfall && ` Projected below the floor on ${formatDate(data.first_shortfall)}.`}
            {` Low ${money(view.points[view.lowIndex].balance)} on ${formatDate(view.points[view.lowIndex].date)}.`}
            {data.pessimistic_low &&
              compareMoney(data.pessimistic_low.balance, data.min_balance ?? "0") < 0 &&
              !data.first_shortfall &&
              ` Could dip to ${money(data.pessimistic_low.balance)} on ${formatDate(data.pessimistic_low.date)} if estimates come in at the edge of their range (shaded).`}
          </p>
        </>
      )}
    </div>
  );
}

/* --------------------------------------------------------------------------
 * Page: forecast first, then scheduled transactions grouped by account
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
  const [statusFilter, setStatusFilter] = useState<"active" | "paused" | "ended" | "all">("active");
  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState<ScheduleOut | null>(null);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [forecastAccount, setForecastAccount] = useState<string>("");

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

  const categoryName = useCategoryNames();
  const allAccounts = accounts.data ?? [];
  const realAccounts = allAccounts.filter((a) => !a.is_virtual);
  const accountById = new Map(allAccounts.map((a) => [a.id, a]));
  const groups = groupByAccount(schedules.data ?? [], realAccounts);
  const chartAccount =
    forecastAccount ||
    groups.find((g) => !g.account.closed_at)?.account.path ||
    realAccounts.find((a) => !a.closed_at)?.path ||
    "";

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
        title="Bills & forecast"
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
          defaultAccount={chartAccount}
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

      <Card role="region" aria-label="Account forecast">
        <div className="mb-2 flex flex-wrap items-center justify-between gap-3">
          <CardTitle className="mb-0">Account forecast</CardTitle>
          <select
            className={selectClass}
            aria-label="Forecast account"
            value={chartAccount}
            onChange={(e) => setForecastAccount(e.target.value)}
          >
            {realAccounts
              .filter((a) => !a.closed_at || a.path === chartAccount)
              .map((a) => (
                <option key={a.id} value={a.path}>
                  {a.name}
                </option>
              ))}
          </select>
        </div>
        <QueryState query={accounts} what="accounts" />
        {chartAccount && (
          <ForecastChart
            accountPath={chartAccount}
            currency={realAccounts.find((a) => a.path === chartAccount)?.currency}
          />
        )}
      </Card>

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
        const shown = account.path === chartAccount;
        const next = rows.map((r) => r.schedule.next_due).filter(Boolean).sort()[0];
        return (
          <section
            key={account.id}
            aria-label={account.name}
            className={shown ? "rounded-lg ring-2 ring-primary" : undefined}
          >
            <Card>
              <div className="mb-2 flex flex-wrap items-baseline gap-x-3 gap-y-1">
                <h2 className="text-lg font-semibold">{account.name}</h2>
                <span className="text-sm text-muted-foreground">
                  {rows.length} scheduled{next ? ` · next due ${formatDate(next)}` : ""}
                </span>
                <span className="grow" />
                {shown ? (
                  <span className="text-xs text-muted-foreground">Shown in the forecast</span>
                ) : (
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => {
                      setForecastAccount(account.path);
                      window.scrollTo?.({ top: 0, behavior: "smooth" });
                    }}
                  >
                    Show forecast
                  </Button>
                )}
              </div>
              <ul className="divide-y divide-border lg:hidden">
                {rows.map((row) => {
                  const key = `${account.id}:${row.schedule.id}`;
                  return (
                    <ScheduleItem
                      categoryName={categoryName}
                      key={key}
                      row={row}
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
                    <col className="w-[16%]" />
                    <col className="w-[11%]" />
                    <col className="w-[13%]" />
                    <col className="w-[13%]" />
                    <col className="w-[11%]" />
                    <col className="w-[10%]" />
                    <col className="w-[7%]" />
                    <col className="w-[19%]" />
                  </colgroup>
                  <thead>
                    <tr>
                      <Th>Payee</Th>
                      <Th>Memo</Th>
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
  /** Category path -> name (#541): the table shows names, never paths. */
  categoryName: PathName;
  cardPayment: boolean;
  expanded: boolean;
  onToggle: () => void;
  onEdit: () => void;
  onAction: (verb: "pause" | "resume" | "end") => void;
};

function rowLabels({ schedule: s, mirror, other }: Row) {
  const isTransfer = !!s.counterparty_account_id;
  const otherName = other?.name ?? "another account";
  const who = isTransfer
    ? mirror
      ? `Transfer from ${otherName}`
      : `Transfer to ${otherName}`
    : (s.payee ?? s.name);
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
  // Muted, with where the estimate comes from on hover: table and phone list.
  const amountClass = `whitespace-nowrap${estimated ? " text-muted-foreground" : ""}`;
  const amountTitle = estimated
    ? s.estimate_basis
      ? `Estimated from the ${amountBasisLabel(s.estimate_basis)}`
      : "Estimated from history"
    : undefined;
  return { isTransfer, who, amountText, amountClass, amountTitle };
}

function RowActions({ s, onEdit, onAction }: { s: ScheduleOut } & Pick<RowProps, "onEdit" | "onAction">) {
  return (
    <span className="flex flex-wrap gap-1">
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
            if (window.confirm(`End ${s.name}? This is permanent; history stays.`)) onAction("end");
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

/** Phone layout: one stacked item per scheduled transaction. */
function ScheduleItem({ row, cardPayment, expanded, onToggle, onEdit, onAction }: RowProps) {
  const s = row.schedule;
  const { who, amountText, amountClass, amountTitle } = rowLabels(row);
  return (
    <li className="py-3 text-sm">
      <div className="flex items-baseline justify-between gap-3">
        <button
          className="text-left font-medium underline-offset-2 hover:underline"
          aria-expanded={expanded}
          onClick={onToggle}
        >
          {who}
        </button>
        <span className={amountClass} title={amountTitle}>
          {amountText}
        </span>
      </div>
      <p className="mt-1 text-muted-foreground">
        {[s.memo, cadenceLabel(s.rrule), s.next_due ? `next ${formatDate(s.next_due)}` : null].filter(Boolean).join(" · ")}
      </p>
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <StatusBadge status={s.status} />
        <RowActions s={s} onEdit={onEdit} onAction={onAction} />
      </div>
      {expanded && (
        <div className="mt-2 overflow-x-auto">
          <InstancesPanel scheduleId={s.id} cardPayment={cardPayment} />
        </div>
      )}
    </li>
  );
}

function ScheduleRow({ row, categoryName, cardPayment, expanded, onToggle, onEdit, onAction }: RowProps) {
  const s = row.schedule;
  const { isTransfer, who, amountText, amountClass, amountTitle } = rowLabels(row);
  return (
    <>
      <tr>
        <Td>
          <button
            className="text-left font-medium underline-offset-2 hover:underline"
            aria-expanded={expanded}
            onClick={onToggle}
          >
            {who}
          </button>
        </Td>
        <Td className="text-muted-foreground">{s.memo ?? ""}</Td>
        <Td
          className="truncate text-muted-foreground"
          title={isTransfer || !s.category_path ? undefined : categoryName(s.category_path)}
        >
          {isTransfer ? "Transfer" : categoryName(s.category_path)}
        </Td>
        <Td>{cadenceLabel(s.rrule)}</Td>
        <Td className={`${amountClass} text-right`} title={amountTitle}>
          {amountText}
        </Td>
        <Td className="whitespace-nowrap">{formatDate(s.next_due)}</Td>
        <Td>
          <StatusBadge status={s.status} />
        </Td>
        <Td>
          <RowActions s={s} onEdit={onEdit} onAction={onAction} />
        </Td>
      </tr>
      {expanded && (
        <tr>
          <Td colSpan={8}>
            <InstancesPanel scheduleId={s.id} cardPayment={cardPayment} />
          </Td>
        </tr>
      )}
    </>
  );
}
