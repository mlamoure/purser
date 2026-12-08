/* Routes for everything the Overview reads (#826), quiet by default: no
 * accounts, no connection, no history, no spending, no budget, nothing
 * expected. A test passes what its card needs. Synthetic data only. */

import type { components } from "../api/schema";
import { mockApi, ok, type CallInit, type Route } from "./api";
import { routeAttention } from "./attention";

type Schemas = components["schemas"];
type TransactionOut = Schemas["TransactionOut"];

/** A transaction row as GET /transactions lists it. */
export const txRow = (over: Partial<TransactionOut> = {}): TransactionOut => ({
  id: "tx-1",
  date: "2026-11-16",
  payee: "Corner Grocer",
  description: "POS CORNER GROCER",
  status: "posted",
  origin: "import",
  amount: "-62.1800",
  account_path: "assets.checking",
  category_path: "expenses.groceries",
  transfer_account_path: null,
  is_transfer: false,
  has_linked_originals: false,
  transfer_editable: false,
  needs_review: false,
  schedule_id: null,
  schedule_pinned: false,
  split_lines: 0,
  split_unbacked: false,
  securities_trade: false,
  securities_trade_locked: false,
  balance_adjustment: false,
  value_change: false,
  money_put_in: false,
  starting_balance: false,
  opening_balance: false,
  created_at: "2026-11-16T12:00:00Z",
  ...over,
});

/** A bank connection as GET /connections lists it. */
export const connectionOut = (over: Partial<Schemas["HealthOut"]> = {}): Schemas["HealthOut"] => ({
  id: "c-1",
  provider: "simplefin",
  status: "ok",
  created_at: "2026-10-01T12:00:00Z",
  last_fetch_at: "2026-11-17T10:00:00Z",
  last_errors: [],
  last_issues: [],
  fetches_today: 1,
  backfill_complete: true,
  backfill_cursor: null,
  protocol_version: 2,
  supports_refetch: true,
  one_login: false,
  ...over,
});

/** One connection's sync as POST /connections/sync answers it (#1203); a
 * single connection's POST /connections/{id}/sync answer is the same less
 * `connection_id`, `provider`, `ok` and `error`. Nothing new by default. */
export const syncEntry = (over: Partial<Schemas["ConnectionSyncOut"]> = {}): Schemas["ConnectionSyncOut"] =>
  ({
    connection_id: "c-1",
    provider: "simplefin",
    ok: true,
    error: null,
    raw_fetch_id: "rf-1",
    imported: 0,
    skipped: 0,
    unmapped_accounts: 0,
    voided_pendings: 0,
    errors: [],
    issues: [],
    accounts: [],
    ...over,
  }) as Schemas["ConnectionSyncOut"];

/** A connection that failed in POST /connections/sync: its counts are null. */
export const syncFailure = (connection_id: string, provider: string, error: string) =>
  syncEntry({
    connection_id,
    provider,
    ok: false,
    error,
    raw_fetch_id: null,
    imported: null,
    skipped: null,
    unmapped_accounts: null,
    voided_pendings: null,
  });

/** A spending summary; `groups` are [name, total] pairs, largest first. */
export const spendingSummary = (
  groups: [string, string][] = [],
  over: Partial<Schemas["SpendingSummaryOut"]> = {},
): Schemas["SpendingSummaryOut"] => ({
  group_by: "category",
  category: null,
  rollup: true,
  start: "2026-11-01",
  end: "2026-11-17",
  grand_total: "0.00",
  group_count: groups.length,
  truncated: false,
  groups: groups.map(([name, total]) => ({
    key: `expenses.${name.toLowerCase()}`,
    name,
    path: `expenses.${name.toLowerCase()}`,
    total,
    transaction_count: 1,
    has_children: false,
  })),
  ...over,
});

/** A forecast for one account with these [date, balance] days. */
export const forecastOut = (
  account: string,
  start: string,
  days: [string, string][],
  over: Partial<Schemas["ForecastOut"]> = {},
): Schemas["ForecastOut"] => ({
  account_id: account,
  account_path: "assets.checking",
  start_balance: start,
  min_balance: null,
  first_shortfall: null,
  coverage: { instances: 0, matches_pending: 0, matches_pending_net: null, projected: 0, schedules_active: 0, suggestions_open: 0 },
  days: days.map(([date, balance]) => ({ date, balance, events: [], high: null, low: null })),
  pessimistic_low: null,
  optimistic_low: null,
  ...over,
});

const query = (init: CallInit) => (init.params?.query ?? {}) as Record<string, unknown>;

/** A page of `rows` (newest first) as the server pages it. */
function paged(rows: TransactionOut[], init: CallInit) {
  const q = query(init);
  const offset = Number(q.offset ?? 0);
  const limit = Number(q.limit ?? 50);
  return ok({ items: rows.slice(offset, offset + limit), total: rows.length, limit, offset, did_you_mean: null });
}

export type OverviewData = {
  accounts?: Schemas["AccountOut"][];
  categories?: Schemas["AccountOut"][];
  networth?: Schemas["NetWorthOut"];
  /** The net worth history's answer; by default an empty ledger's. */
  history?: Schemas["NetWorthHistoryOut"];
  connections?: Schemas["HealthOut"][];
  spending?: Schemas["SpendingSummaryOut"];
  income?: Schemas["SpendingSummaryOut"];
  budgets?: Schemas["BudgetOut"][];
  /** Pending and posted rows, newest first. */
  recent?: TransactionOut[];
  /** Expected rows in the window, newest first (as the server orders them). */
  expected?: TransactionOut[];
  schedules?: Schemas["ScheduleOut"][];
  forecasts?: Record<string, Schemas["ForecastOut"]>;
  over?: Record<string, Route>;
};

/** Route every read of the Overview. */
export function routeOverview(data: OverviewData = {}) {
  routeAttention();
  const {
    accounts = [],
    categories = [],
    networth = { as_of: "2026-11-17", breakdown: [], net_worth: "0.00", assets: "0.00", liabilities: "0.00" },
    history = {
      range: "all", start: "2026-11-17", end: "2026-11-17", interval_days: 0, history_start: null,
      ranges: [], points: [{ date: "2026-11-17", net_worth: "0" }], current: "0", change: "0", change_pct: null,
    },
    connections = [],
    spending = spendingSummary(),
    income = spendingSummary([], { category: "income", rollup: false }),
    budgets = [],
    recent = [],
    expected = [],
    schedules = [],
    forecasts = {},
    over = {},
  } = data;
  mockApi({
    "GET /accounts": ok(accounts),
    "GET /categories": ok(categories),
    "GET /networth": ok(networth),
    "GET /networth/potential": ok({
      as_of: "2026-11-17", owned_assets: "0", liabilities: "0", owned_net_worth: "0",
      unvested_value: "0", known_unvested_value: "0", potential_assets: "0",
      potential_net_worth: "0", complete: true, unvested_awards: 0,
      unknown_quantity_awards: 0, unsupported_currency_awards: 0, unpriced_symbols: [],
      stale_price_symbols: [], oldest_price_as_of: null, next_vest_date: null,
    }),
    "GET /networth/history": ok(history),
    "GET /connections": ok(connections),
    "GET /spending/summary": (init) => ok(query(init).category === "income" ? income : spending),
    "GET /budgets": ok(budgets),
    "GET /transactions": (init) => {
      const status = query(init).status as string[] | undefined;
      return paged(status?.includes("expected") ? expected : recent, init);
    },
    "GET /schedules": ok(schedules),
    "GET /forecast": (init) => {
      const id = String(query(init).account);
      const found = forecasts[id];
      return found ? ok(found) : { error: { detail: "no forecast" }, status: 404 };
    },
    ...over,
  });
}
