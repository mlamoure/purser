import { usePickable } from "../../agent-ui/Pickable";
import { AgentLiveTag, PreviousValue } from "../../agent-ui/LiveRow";
import { transactionLabel } from "../../agent-ui/labels";
import type { Anchor, PickedItem } from "../../agent-ui/types";
import { useLiveHighlight } from "../../agent-ui/useLiveHighlight";
import { useMemo, type ComponentProps, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { useQueries, useQuery } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { balanceChartQuery, type BalanceChartOut } from "../../lib/accountChart";
import { addDays, formatDate } from "../../lib/dates";
import { formatEstimate, formatMoney, moneySign } from "../../lib/money";
import { accountNamesQuery, useAccountNames } from "../../lib/names";
import { expectedRowView } from "../../lib/registerViews";
import { acrossAccountsRow } from "../../lib/transfers";
import { cn } from "../../lib/utils";
import { Card, ErrorText } from "../../components/ui";
import { EstimatedAmount } from "../../components/EstimatedAmount";
import { useAccounts } from "../../components/AccountsTable";
import { shortDay } from "./format";
import { useSettledToday } from "../../lib/clock";

type TransactionOut = components["schemas"]["TransactionOut"];
type AccountOut = components["schemas"]["AccountOut"];

/** Days ahead the card looks. */
export const COMING_UP_DAYS = 30;
/** Rows the card lists at most. */
const SHOWN = 8;
/** Checking accounts whose forecast low the footer names at most. */
const CHECKING_SHOWN = 2;

/** The soonest `SHOWN` expected transactions in [start, end] across every
 * account. The list is newest first, so the soonest are its last rows: one
 * read when they all fit, else a second read at the end of the list. */
async function soonestExpected(start: string, end: string): Promise<TransactionOut[]> {
  const query = { status: ["expected"], start, end, limit: SHOWN };
  const first = await api.GET("/transactions", { params: { query } });
  if (first.error) throw new Error(errorDetail(first.error));
  const total = first.data?.total ?? 0;
  let rows = first.data?.items ?? [];
  if (total > SHOWN) {
    const tail = await api.GET("/transactions", {
      params: { query: { ...query, offset: total - SHOWN } },
    });
    if (tail.error) throw new Error(errorDetail(tail.error));
    rows = tail.data?.items ?? [];
  }
  return [...rows].reverse();
}

/** The "Coming up" card (#826): the next 30 days of expected transactions,
 * soonest first, each linking to its account, and how low each checking
 * account gets in that time: the account's balance chart read with the
 * forecast alone (#1333), so its lowest point and the day it first goes
 * under zero or the minimum are the Balance card's figures. */
async function scheduleOccurrence(scheduleId: string, transactionId: string): Promise<Anchor> {
  // An overridden due date can move an occurrence away from its rule's slot.
  const { data, error } = await api.GET("/schedules/{schedule_id}", {
    params: { path: { schedule_id: scheduleId } },
  });
  if (error) throw new Error(errorDetail(error));
  const instance = data?.instances.find((item) => item.transaction_id === transactionId);
  if (!instance) throw new Error("Could not find that scheduled occurrence.");
  return {
    kind: "schedule_item",
    schedule_id: scheduleId,
    ...(instance.occurrence_date ? { occurrence_date: instance.occurrence_date } : {}),
  };
}

export function ComingUpCard() {
  const today = useSettledToday();
  const end = today ? addDays(today, COMING_UP_DAYS) : null;
  const names = useAccountNames();
  const allAccounts = useQuery(accountNamesQuery);
  const accountIds = useMemo(
    () => new Map((allAccounts.data ?? []).map((a) => [a.path, a.id])),
    [allAccounts.data],
  );

  const expected = useQuery({
    queryKey: ["transactions", "expected", "overview", today, end],
    queryFn: () => soonestExpected(today!, end!),
    enabled: today != null,
  });
  const rows = expected.data ?? [];

  // An estimate is marked as the schedule pages mark it: by its schedule's
  // amount type. Read only when a row comes from a schedule.
  const needSchedules = rows.some((t) => t.schedule_id);
  const schedules = useQuery({
    queryKey: ["schedules", "overview"],
    queryFn: async () => {
      const { data, error } = await api.GET("/schedules", { params: { query: {} } });
      if (error) throw new Error(errorDetail(error));
      return data ?? [];
    },
    enabled: needSchedules,
  });
  const estimated = useMemo(
    () => new Set((schedules.data ?? []).filter((s) => s.amount_type === "estimated").map((s) => s.id)),
    [schedules.data],
  );

  const accounts = useAccounts();
  const checking = (accounts.data ?? []).filter((a) => a.type === "checking").slice(0, CHECKING_SHOWN);
  const forecasts = useQueries({
    queries: checking.map((a) => balanceChartQuery(a.id, "off", COMING_UP_DAYS)),
  });

  return (
    <Card role="region" aria-label="Coming up" className="flex flex-col gap-3">
      <div className="flex items-baseline justify-between gap-2">
        <h2 className="text-base font-semibold">Coming up</h2>
        <Link to="/schedules" className="text-sm font-medium text-primary hover:underline">
          Bills &amp; income
        </Link>
      </div>

      {expected.error && (
        <ErrorText>{`Could not load expected transactions: ${expected.error.message}`}</ErrorText>
      )}
      {expected.isLoading && (
        <p role="status" className="text-sm text-muted-foreground">
          Loading expected transactions…
        </p>
      )}
      {expected.isSuccess && rows.length === 0 && (
        <p className="text-sm text-muted-foreground">
          Nothing expected in the next {COMING_UP_DAYS} days. Scheduled bills and paychecks show here.
        </p>
      )}
      {rows.length > 0 && (
        <ul aria-label="Expected transactions">
          {rows.map((t) => {
            const accountId = t.account_path ? accountIds.get(t.account_path) : undefined;
            // Read without an account: a transfer shows from its outgoing side.
            const view = acrossAccountsRow(t, names);
            const amount = view.amount;
            const text = view.transfer ?? (t.payee || t.description || "—");
            const scheduleId = t.schedule_id;
            const isEstimate = !!scheduleId && estimated.has(scheduleId);
            const fields = {
              date: shortDay(t.date),
              text,
              amount: isEstimate ? formatEstimate(amount) : formatMoney(amount, { signDisplay: moneySign(amount) > 0 ? "always" : "auto" }),
              account: t.account_path ? names(t.account_path) : null,
            };
            return (
              <LiveUpcomingRow
                key={t.id}
                transactionId={t.id}
                item={{
                  identity: scheduleId ? `occurrence:${t.id}` : undefined,
                  resolve: scheduleId ? () => scheduleOccurrence(scheduleId, t.id) : undefined,
                  anchor: scheduleId
                    ? { kind: "schedule_item", schedule_id: scheduleId }
                    : { kind: "transaction", transaction_id: t.id },
                  label: scheduleId
                    ? `Scheduled item · ${text} · ${formatDate(t.date)}`
                    : transactionLabel(text, amount, t.date),
                }}
                fields={fields}
                className="flex items-start gap-3 border-t border-border py-2 text-sm"
              >
              {(tag, previous) => <>
                <span className="w-12 shrink-0 text-muted-foreground">
                  {fields.date}
                  <PreviousValue previous={previous?.("date")} current={fields.date} />
                </span>
                <span className="min-w-0 flex-1 break-words">
                  {accountId ? (
                    <Link
                      // A hand entry dated today waits for the bank (Unmatched);
                      // every other expected row is a plan (Upcoming, #1186).
                      to={`/accounts/${accountId}?status=${expectedRowView(t, today ?? t.date)}&transaction=${t.id}`}
                      className="font-medium hover:underline"
                    >
                      {text}
                    </Link>
                  ) : (
                    text
                  )}
                  {t.account_path && (
                    <span className="block text-xs text-muted-foreground">{fields.account}</span>
                  )}
                  <PreviousValue previous={previous?.("text")} current={fields.text} />
                  <PreviousValue previous={previous?.("account")} current={fields.account} />
                </span>
                <span
                  className={cn(
                    "whitespace-nowrap font-semibold tabular-nums",
                    isEstimate ? "text-muted-foreground" : moneySign(amount) > 0 && "text-success",
                  )}
                >
                  {isEstimate ? (
                    <EstimatedAmount value={amount} />
                  ) : (
                    fields.amount
                  )}
                  <PreviousValue previous={previous?.("amount")} current={fields.amount} />
                </span>
                {tag}
              </>}
              </LiveUpcomingRow>
            );
          })}
        </ul>
      )}
      {schedules.error && <ErrorText>{`Could not load schedules: ${schedules.error.message}`}</ErrorText>}

      {checking.length > 0 && (
        <div className="mt-auto space-y-1 border-t border-border pt-3 text-sm">
          {checking.map((account, i) => (
            <ForecastLine key={account.id} account={account} query={forecasts[i]} />
          ))}
        </div>
      )}
    </Card>
  );
}

type UpcomingFields = { date: string; text: string; amount: string; account: string | null };

function LiveUpcomingRow({ transactionId, item, fields, children, ...props }: Omit<ComponentProps<"li">, "children"> & {
  transactionId: string;
  item: PickedItem;
  fields: UpcomingFields;
  children: (tag: ReactNode, previous?: (field: keyof UpcomingFields) => string | null | undefined) => ReactNode;
}) {
  const pickable = usePickable<HTMLLIElement>(item.anchor, item.label, { identity: item.identity, resolve: item.resolve });
  const highlight = useLiveHighlight("transaction", transactionId, fields, pickable.element);
  return <li {...props} {...pickable.props} {...highlight?.props}>
    {children(highlight?.agent ? <AgentLiveTag /> : null, highlight?.previous)}
  </li>;
}

function ForecastLine({
  account,
  query,
}: {
  account: AccountOut;
  query: { data?: BalanceChartOut; error: Error | null; isLoading: boolean };
}) {
  if (query.error)
    return <ErrorText>{`Could not load the ${account.name} forecast: ${query.error.message}`}</ErrorText>;
  const low = query.data?.tiles.lowest;
  if (!query.data || !low) return null;
  const currency = account.currency;
  // Each line the forecast crosses, with its first day, in the order the
  // days come: "below its minimum balance of $250.00 on Nov 22, 2026 and
  // below zero on Nov 25, 2026".
  const crossings = query.data.alerts
    .filter((a) => a.kind === "below_minimum" || a.kind === "below_zero")
    .sort((a, b) => a.date.localeCompare(b.date) || (a.kind === "below_minimum" ? -1 : 1));
  const line = (a: (typeof crossings)[number]) =>
    `below ${a.kind === "below_zero" ? "zero" : `its minimum balance of ${formatMoney(a.threshold, { currency })}`}`;
  // What the opening balance already is ("is below zero now"), then the
  // lines the forecast crosses ("falls below zero on Nov 25, 2026").
  const now = crossings.filter((a) => a.opening).map(line);
  const ahead = crossings.filter((a) => !a.opening).map((a) => `${line(a)} on ${formatDate(a.date)}`);
  const words = [
    ...(now.length ? [`is ${now.join(" and ")} now`] : []),
    ...(ahead.length ? [`falls ${ahead.join(" and ")}`] : []),
  ];
  // The line opens the account's forecast (#1144), whatever its type's default.
  const forecastLink = `/accounts/${account.id}?forecast=${COMING_UP_DAYS}`;
  if (words.length > 0) {
    return (
      <p className="font-medium text-warning" data-testid="coming-up-alert">
        <Link to={forecastLink} className="hover:underline">
          <span className="font-semibold">{account.name}</span> {words.join(" and ")}, lowest{" "}
          <span className="whitespace-nowrap font-semibold tabular-nums">{formatMoney(low.value, { currency })}</span> on{" "}
          {formatDate(low.date)}.
        </Link>
      </p>
    );
  }
  return (
    <p className="text-muted-foreground">
      <Link to={forecastLink} className="hover:underline">
        <span className="font-semibold text-foreground">{account.name}</span> stays above{" "}
        <span className="whitespace-nowrap font-semibold tabular-nums">{formatMoney(low.value, { currency })}</span>{" "}
        for the next {COMING_UP_DAYS} days.
      </Link>
    </p>
  );
}
