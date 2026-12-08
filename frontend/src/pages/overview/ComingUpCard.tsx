import { useMemo } from "react";
import { Link } from "react-router-dom";
import { useQueries, useQuery } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { addDays, formatDate } from "../../lib/dates";
import { compareMoney, formatMoney, moneySign } from "../../lib/money";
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
type ForecastOut = components["schemas"]["ForecastOut"];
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

/** The lowest projected balance in a forecast (today's balance included)
 * and its day. */
export function forecastLow(forecast: ForecastOut): { balance: string; date: string | null } {
  let low: { balance: string; date: string | null } = { balance: forecast.start_balance, date: null };
  for (const day of forecast.days) {
    if (compareMoney(day.balance, low.balance) < 0) low = { balance: day.balance, date: day.date };
  }
  return low;
}

/** The "Coming up" card (#826): the next 30 days of expected transactions,
 * soonest first, each linking to its account, and how low each checking
 * account gets in that time. */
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
    queries: checking.map((a) => ({
      queryKey: ["forecast", a.id, COMING_UP_DAYS],
      queryFn: async () => {
        const { data, error } = await api.GET("/forecast", {
          params: { query: { account: a.id, days: COMING_UP_DAYS } },
        });
        if (error) throw new Error(errorDetail(error));
        return data!;
      },
    })),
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
            const isEstimate = !!t.schedule_id && estimated.has(t.schedule_id);
            return (
              <li key={t.id} className="flex items-center gap-3 border-t border-border py-2 text-sm">
                <span className="w-12 shrink-0 text-muted-foreground">{shortDay(t.date)}</span>
                <span className="min-w-0 flex-1 truncate">
                  {accountId ? (
                    <Link
                      // A hand entry dated today waits for the bank (Unmatched);
                      // every other expected row is a plan (Upcoming, #1186).
                      to={`/accounts/${accountId}?status=${expectedRowView(t, today ?? t.date)}&transaction=${t.id}`}
                      className="hover:underline"
                    >
                      {text}
                    </Link>
                  ) : (
                    text
                  )}
                  {t.account_path && (
                    <span className="ml-2 text-xs text-muted-foreground">{names(t.account_path)}</span>
                  )}
                </span>
                <span
                  className={cn(
                    "whitespace-nowrap font-semibold",
                    isEstimate ? "text-muted-foreground" : moneySign(amount) > 0 && "text-success",
                  )}
                >
                  {isEstimate ? (
                    <EstimatedAmount value={amount} />
                  ) : (
                    formatMoney(amount, { signDisplay: moneySign(amount) > 0 ? "always" : "auto" })
                  )}
                </span>
              </li>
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

function ForecastLine({
  account,
  query,
}: {
  account: AccountOut;
  query: { data?: ForecastOut; error: Error | null; isLoading: boolean };
}) {
  if (query.error)
    return <ErrorText>{`Could not load the ${account.name} forecast: ${query.error.message}`}</ErrorText>;
  if (!query.data) return null;
  const currency = account.currency;
  const low = forecastLow(query.data);
  const floor = query.data.min_balance;
  const belowZero = moneySign(low.balance) < 0;
  const belowFloor = floor != null && compareMoney(low.balance, floor) < 0;
  const when = low.date ? ` on ${formatDate(low.date)}` : "";
  // The line opens the account's forecast (#1144), whatever its type's default.
  const forecastLink = `/accounts/${account.id}?forecast=${COMING_UP_DAYS}`;
  if (belowZero || belowFloor) {
    return (
      <p className="font-medium text-warning">
        <Link to={forecastLink} className="hover:underline">
          {account.name} falls to {formatMoney(low.balance, { currency })}
          {when},{" "}
          {belowZero ? "below zero" : `below its minimum balance of ${formatMoney(floor, { currency })}`}.
        </Link>
      </p>
    );
  }
  return (
    <p className="text-muted-foreground">
      <Link to={forecastLink} className="hover:underline">
        {account.name} stays above {formatMoney(low.balance, { currency })} for the next {COMING_UP_DAYS} days.
      </Link>
    </p>
  );
}
