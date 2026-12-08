/* Widget-side mirrors of the structuredContent contracts declared in
 * purser/mcp/toolschemas.py (the server side validates every response
 * against those TypedDicts, so these stay honest by construction).
 * Amounts are decimal strings end-to-end. */

/** An estimated amount's band (#247): low/high in the account's sign. */
export interface ForecastRange {
  low: string;
  high: string;
}

export interface ForecastLow {
  date: string;
  balance: string;
  /** Present when an estimated event has a band (decision 85): the
   * pessimistic low (on low_date) and the optimistic low. */
  range?: ForecastRange & { low_date: string };
}

/** A schedule event's certainty (#512): flags present only when true. */
export interface ForecastCertainty {
  status: string;
  amount_estimated?: boolean;
  date_estimated?: boolean;
}

export interface ForecastEvent {
  date: string;
  name: string;
  amount: string;
  balance_after: string;
  transaction_id: string | null;
  /** On a schedule's event; amount_estimated marks it "≈ −$95" (#556). */
  certainty?: ForecastCertainty;
  /** Expanded from the rule past the materialized horizon (#235). */
  projected?: boolean;
  /** Dated before today and still due — lands on day 0. */
  overdue?: boolean;
  /** Only for an amount someone supplied (decision 80). */
  basis?: "statement" | "override";
  /** An estimated amount's band (decision 85). */
  range?: ForecastRange;
}

/** What the line is made of (#235): zero active schedules = flat by construction. */
export interface ForecastCoverage {
  schedules_active: number;
  instances: number;
  projected: number;
  suggestions_open: number;
  /** Instances left out as paid: an open match proposal names a bank row
   * already in the balance (decision 76). */
  matches_pending: number;
  /** Their net — present only when nonzero. */
  matches_pending_net?: string;
}

/** Every movement `events` does not list (#354): start_balance + the listed
 * amounts + net = end_balance. */
export interface ForecastOmitted {
  count: number;
  net: string;
}

export interface ForecastResult {
  account: string;
  as_of: string;
  horizon_days: number;
  start_balance: string;
  end_balance: string;
  min_balance: string | null;
  low: ForecastLow;
  coverage?: ForecastCoverage;
  /** Fitted to the response budget; the low's event is always listed. */
  events: ForecastEvent[];
  /** The budget (not materiality) left a movement out. */
  truncated: boolean;
  omitted?: ForecastOmitted;
  daily_uri: string;
  links?: Record<string, string>;
}

export interface ForecastDailyDay {
  date: string;
  balance: string;
  /** The pessimistic / optimistic balances — present only when the forecast
   * has a band (decision 85). */
  low?: string;
  high?: string;
  events: {
    name: string;
    amount: string;
    transaction_id: string | null;
    projected?: boolean;
    overdue?: boolean;
    basis?: string | null;
    range?: ForecastRange | null;
  }[];
}

export interface ForecastDailySeries {
  account: string;
  horizon_days: number;
  start_balance: string;
  end_balance: string;
  low: ForecastLow;
  min_balance: string | null;
  first_shortfall: string | null;
  coverage?: ForecastCoverage;
  days: ForecastDailyDay[];
}

export interface RecurringChange {
  date: string;
  delta: string;
}

export interface RecurringItem {
  schedule_id: string;
  payee: string;
  cadence: string;
  amount: string;
  monthly_equiv: string;
  next_due: string | null;
  source: string;
  last_change: RecurringChange | null;
}

export interface RecurringResult {
  monthly_total: string;
  annualized_total: string;
  count: number;
  changes_12mo: { count: number; delta: string };
  items: RecurringItem[];
  truncated: boolean;
  /** Schedule suggestions awaiting a decision (#233) — never rows here. */
  suggestions_open: number;
}

export interface NetWorthPoint {
  date: string;
  assets: string;
  liabilities: string;
  net: string;
}

export interface NetWorthSeriesResult {
  current: string;
  change: { period: string; delta: string; pct: string | null };
  series: NetWorthPoint[];
  attribution: { bucket: string; delta: string }[];
  series_uri: string;
  links?: Record<string, string>;
}

export interface NetWorthPointResult {
  as_of: string;
  net_worth: string;
  assets: string;
  liabilities: string;
  breakdown: { path: string; value: string | null; method: string }[];
}

export type NetWorthResult = NetWorthSeriesResult | NetWorthPointResult;

export interface SpendingMover {
  payee: string;
  delta: string;
  count: number;
  baseline_count: number;
}

export interface SpendingBaselineRow {
  key: string;
  amount: string;
  baseline: string;
  delta: string;
  top_payee_mover?: SpendingMover | null;
}

export interface SpendingBaselineResult {
  group_by: string;
  period: string;
  baseline: string;
  grand_total: string;
  baseline_total: string;
  rows: SpendingBaselineRow[];
  truncated: boolean;
  links?: Record<string, string>;
  filter?: SpendingAccountFilters & { category: string | null };
}

interface SpendingAccountFilters {
  include_accounts?: string[];
  exclude_accounts?: string[];
  include_account_types?: string[];
  exclude_account_types?: string[];
}

export interface SpendingClassicResult {
  group_by: string;
  filter: SpendingAccountFilters & { start: string | null; end: string | null; category: string | null };
  grand_total: string | null;
  truncated: boolean;
  rows: { key: string; total: string | null; transactions: number }[];
}

export type SpendingResult = SpendingBaselineResult | SpendingClassicResult;

export interface SearchResult {
  total: number;
  returned: number;
  items: { id: string; date: string; amount: string | null; payee: string | null }[];
}

export interface TransactionDetail {
  id: string;
  date: string;
  status: string;
  payee: string | null;
  description: string | null;
  postings: { account: string; amount: string | null; currency: string }[];
}

/* balance_history (#199) — parallel arrays, not point objects: at 31 points
 * the repeated keys would push structuredContent past the token budget. */
export interface BalanceHistorySeries {
  dates: string[];
  balances: string[];
}

export interface BalanceHistoryExtreme {
  date: string;
  balance: string;
}

export interface BalanceHistoryMover {
  date: string;
  payee: string | null;
  amount: string;
  transaction_id: string;
}

export interface BalanceHistoryResult {
  account: string;
  start: string;
  end: string;
  currency: string;
  method: string;
  current: string;
  change: { period: string; delta: string; pct: string | null };
  low: BalanceHistoryExtreme | null;
  high: BalanceHistoryExtreme | null;
  density: { interval_days: number; points: number };
  transactions: number;
  series: BalanceHistorySeries;
  movers: BalanceHistoryMover[];
  series_uri: string;
}

export interface BalanceHistoryFullSeries {
  account: string;
  start: string;
  end: string;
  currency: string;
  method: string;
  opening: string;
  points: { date: string; balance: string; delta: string; transaction_id: string }[];
  truncated: boolean;
}

/* Budgets (#706): budget_status's structuredContent. Inline rows are
 * compact (#706 polish round): category, budget, actual, left, state, the
 * markers that apply (kind, period, parent, carved_from, covered_from/to)
 * and scheduled_remaining when something is still expected; over and
 * projected-over rows add the pace and year-to-date keys while the response
 * budget allows. The complete table behind status_uri carries every key on
 * every row (kind/period too). A row's own figures are absent when the call
 * withheld amounts. */

/** Expense lines: on_track, over, projected_over. Income lines: on_track or
 * above_plan (more received than planned: never an overage). */
export type BudgetState = "on_track" | "over" | "projected_over" | "above_plan";

export interface BudgetStatusLine {
  category: string;
  /** "income" for an income line; absent (or "expense") otherwise. */
  kind?: string;
  /** Present outside the month view (and always in the full table). */
  period?: string;
  /** A sub-allocation's nearest budgeted ancestor. */
  parent?: string | null;
  /** The ancestor a line of another period is carved out of. */
  carved_from?: string | null;
  /** On that ancestor: the lines carved out of it. */
  carved_out?: string[];
  /** When the line has a target on only part of the period. */
  covered_from?: string | null;
  covered_to?: string | null;
  budget?: string;
  actual: string;
  scheduled_remaining?: string | null;
  left?: string;
  state: BudgetState;
  vs_expected?: string | null;
  per_day?: string | null;
  ytd_variance?: string;
  ytd_covered_from?: string;
  everything_else?: { budget?: string; actual: string } | null;
}

export interface BudgetStatusTotals {
  income: { budget: string; actual: string };
  expense: {
    budget: string;
    actual: string;
    scheduled_remaining?: string | null;
    left: string;
    days_remaining?: number | null;
    per_day?: string | null;
    actual_with_unbudgeted?: string;
  };
  net: { budget: string; actual: string };
}

export interface BudgetStatusResult {
  /** starts_on: when the budget starts inside the view (its lines' own
   * covered_from is then left out when it is the same day). */
  budget: { id: string; name?: string; is_active: boolean; starts_on?: string };
  view: "month" | "year" | "range";
  period: string | null;
  start: string;
  end: string;
  ledger_day: string;
  paced: boolean;
  prorated?: boolean;
  category?: string | null;
  totals: BudgetStatusTotals;
  /** Inline: income and net only when a yearly income line exists. */
  yearly_totals?: (Omit<BudgetStatusTotals, "income" | "net"> & Partial<Pick<BudgetStatusTotals, "income" | "net">>) | null;
  lines: BudgetStatusLine[];
  yearly_lines: BudgetStatusLine[];
  unbudgeted: { total: string; categories: { category: string; actual: string }[]; category_count: number };
  covering_line?: {
    category: string;
    kind?: string;
    period: string;
    budget?: string;
    actual: string;
    line_actual: string;
    left?: string;
    state: BudgetState;
  } | null;
  /** Inline only when there are any (the full table always has the list). */
  warnings?: { code: string; category: string; budget?: string; allocated?: string }[];
  warning_count?: number;
  counts: { lines: number; over: number; projected_over: number; above_plan?: number };
  truncated: boolean;
  status_uri: string;
  history_uri: string;
  withheld?: string[];
}

/* needs_attention (#719, #750; decisions 148 and 154; purser/mcp/tools_attention.py). */

/** One decision an item accepts: a complete call of an existing tool, with
 * `needs` naming arguments the person still supplies. */
export interface AttentionAction {
  label: string;
  tool: string;
  arguments: Record<string, unknown>;
  needs?: string[];
}

/** A supported combination (#1186, decision 227): one unconfirmed bank row
 * and the waiting split entries of its account that sum exactly to it. An
 * amount, a payee, a memo or a description the call withheld is absent. */
export interface AttentionCombination {
  row: { transaction_id: string; date: string; amount?: string | null; status: string; description?: string };
  entries: {
    transaction_id: string;
    line: number;
    date: string;
    payee?: string;
    memo?: string;
    amount?: string | null;
    /** The entry's date less the row's, in days (negative: before it). */
    days_from_row: number;
  }[];
  /** The entries' sum. */
  total?: string | null;
  /** The row's amount less the total: 0 for a listed combination. */
  difference?: string | null;
  same_payee: boolean;
}

export interface AttentionItem {
  id: string;
  url: string;
  actions: AttentionAction[];
  /** Suggestion items: the kind, within the type. */
  kind?: string;
  headline?: string;
  payee?: string;
  description?: string;
  account?: string | null;
  amount?: string | null;
  date?: string;
  aging_days?: number;
  estimated?: boolean;
  paused?: boolean;
  reason?: string;
  category?: string | null;
  label?: string;
  posted_date?: string;
  posted_amount?: string | null;
  variance?: string | null;
  /** Split entries to merge: the account's supported combinations (the
   * first three; `combination_count` when there are more) and how many
   * merges the bank's change of a pending row took back this week. */
  combinations?: AttentionCombination[];
  combination_count?: number;
  undone?: number;
}

export type AttentionLevelKey = "problem" | "decide" | "recommended" | "done";

/** A level (#750, decision 154): order, colour and whether its types count. */
export interface AttentionLevel {
  key: AttentionLevelKey;
  title: string;
  /** One short line: what the level means for the person (#770). */
  help: string;
  count: number;
  counted: number;
}

/** A type (#750): the heading a person reads, with its level. */
export interface AttentionGroup {
  key: string;
  title: string;
  help: string;
  level: AttentionLevelKey;
  /** Every item of the type. */
  count: number;
  /** What it adds to `total`: 0 for recommended and done; for
   * uncategorized, its rows inside the window. */
  counted: number;
  url: string;
  items: AttentionItem[];
  more?: { tool: string; arguments: Record<string, unknown> };
  /** A suggestion type's kinds and their counts, in the type's order. */
  kinds?: Record<string, number>;
  /** Uncategorized only: the window, in days. */
  days?: number;
  /** The review types: accounts with rows, each linked. */
  accounts?: { id: string; name: string; count: number; url: string }[];
  account_count?: number;
}

export interface NeedsAttentionResult {
  /** Counted: problems and decisions, uncategorized inside its window. */
  total: number;
  /** Only levels with something in them, in order. */
  levels: AttentionLevel[];
  /** Only types with something in them, in order. */
  groups: AttentionGroup[];
  truncated: boolean;
  withheld?: string[];
}

/** attention_details (#720): an item's withholdable fields, app-only. */
export type AttentionDetail = Pick<
  AttentionItem,
  "id" | "headline" | "payee" | "description" | "amount" | "label" | "posted_amount" | "variance" | "combinations"
>;
