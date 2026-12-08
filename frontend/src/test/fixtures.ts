/* Typed builders for API payloads the component tests mock. Synthetic data
 * only; money stays in decimal strings, as the API sends it. */

import type { components } from "../api/schema";

type Schemas = components["schemas"];

export const accountOut = (over: Partial<Schemas["AccountOut"]> = {}): Schemas["AccountOut"] => ({
  id: "a-1",
  name: "Checking",
  path: "assets.checking",
  type: "checking",
  currency: "USD",
  description: null,
  external_id: null,
  connection_id: null,
  parent_id: null,
  is_virtual: false,
  feed_invert: false,
  holdings_source: "feed",
  feed_balance_is_cash: false,
  balance_true_up: false,
  min_balance: null,
  closed_at: null,
  hidden_at: null,
  created_at: "2026-01-05T12:00:00Z",
  secured_loan_ids: [],
  ...over,
});

export const counts = (over: Partial<Schemas["ImportCounts"]> = {}): Schemas["ImportCounts"] => ({
  in_file: 0,
  would_import: 0,
  transfers: 0,
  one_leg_transfers: 0,
  opening_balances: 0,
  promoted: 0,
  uncleared: 0,
  skipped_dedup: 0,
  skipped_cutoff: 0,
  skipped_unmapped: 0,
  skipped_zero_amount: 0,
  skipped_scheduled: 0,
  skipped_investment: 0,
  split_transfers: 0,
  split_remainders: 0,
  skipped_old_uncleared: 0,
  old_uncleared_posted: 0,
  completed_transfers: 0,
  transfers_left_one_leg: 0,
  ...over,
});

/** One file account in a preview; unmapped, three rows, signs unremarkable. */
export const previewAccount = (
  over: Partial<Schemas["ImportPreviewAccount"]> = {},
): Schemas["ImportPreviewAccount"] => ({
  name: "Everyday Checking",
  type: "checking",
  transactions: 3,
  default_cutoff: null,
  mapped: null,
  sign: { positive: "0.00", negative: "-37.02", net: "-37.02", suspect: false },
  counts: counts({ in_file: 3, skipped_unmapped: 3 }),
  transfers_only: false,
  ...over,
});

export const previewResponse = (
  accounts: Schemas["ImportPreviewAccount"][],
): Schemas["ImportPreviewResponse"] => ({
  accounts,
  categories: [],
  date_range: { start: "2026-01-02", end: "2026-02-27" },
  total_transactions: accounts.reduce((n, a) => n + a.transactions, 0),
  category_summary: [],
  category_overrides: [],
  category_overrides_unmatched: [],
  category_overrides_unmatched_detail: [],
  balance_only: [],
  balance_only_largest: [],
  balance_only_pairs: [],
  balance_only_unused: [],
  category_paths: {},
  categories_created: [],
  categories_unresolved: [],
  category_details: [],
  suggested_request: null,
  new_transactions: 0,
});

export const importResult = (over: Partial<Schemas["ImportResult"]> = {}): Schemas["ImportResult"] => ({
  imported: 0,
  new_transactions: 0,
  accounts_created: [],
  transfers_created: 0,
  transfers_absorbed: 0,
  transfers_auto_linked: 0,
  one_leg_transfers: 0,
  opening_balances: 0,
  promoted: 0,
  uncleared: 0,
  skipped: 0,
  skipped_cutoff: 0,
  skipped_unmapped: 0,
  skipped_zero_amount: 0,
  skipped_scheduled: 0,
  skipped_investment: 0,
  split_transfers: 0,
  split_remainders: 0,
  skipped_old_uncleared: 0,
  old_uncleared_posted: 0,
  completed_transfers: 0,
  transfers_left_one_leg: 0,
  uncategorized: 0,
  categories_created: [],
  per_account: {},
  category_overrides: [],
  category_overrides_unmatched: [],
  category_overrides_unmatched_detail: [],
  transfers_unpaired: { count: 0, rows: [], candidates_withheld: false },
  transfers_paired: { count: 0, rows: [], rows_withheld: false },
  balance_only: [],
  balance_only_largest: [],
  balance_only_pairs: [],
  balance_only_unused: [],
  ...over,
});

/** A transfer_link suggestion a manual confirm proposed (#271): the pair,
 * the payee scope, nothing narrowed yet, one confirmed pair as evidence and
 * what the rule would link now (decision 234). */
export const transferLinkSuggestion = (
  over: Partial<Schemas["SuggestionOut"]> = {},
): Schemas["SuggestionOut"] => ({
  id: "s-1",
  kind: "transfer_link",
  status: "open",
  source: "confirm",
  confidence: null,
  headline:
    "Link transfers between Checking and Rainy Day Savings when the payee is " +
    "ZEPHYR BKG SVC SENT (or an alias)",
  draft: {
    version: 1,
    from_account: "assets.checking",
    to_account: "assets.savings",
    payee: "ZEPHYR BKG SVC SENT",
    payee_id: "p-1",
    amount_exact: null,
    window_days: null,
    effective_from: null,
  },
  evidence_summary: {
    count: 1,
    first: "2026-05-04",
    last: "2026-05-04",
    amount_range: { low: "250.00", high: "250.00" },
    cadence: null,
    projected_links: 4,
  },
  snooze_until: null,
  seen_count: 1,
  created_at: "2026-05-06T12:00:00Z",
  decided_at: null,
  reject_scope: null,
  result_entity_type: null,
  result_entity_id: null,
  ...over,
});

/** A match suggestion (#246, decision 86): an open proposal pairing a bill
 * with a bank row that paid less than expected. */
export const matchSuggestion = (
  over: Partial<Schemas["SuggestionOut"]> = {},
): Schemas["SuggestionOut"] => ({
  id: "s-3",
  kind: "match",
  status: "open",
  source: "detected",
  confidence: "0.612",
  headline:
    "City Utilities: -95.00 on 2026-07-18 against \u2248 \u2212180.00 scheduled 2026-07-15 " +
    "on Checking — 85.00 less than scheduled",
  draft: {
    version: 1,
    expected_id: "e-1",
    posted_id: "t-1",
    account: "assets.checking",
    label: "City Utilities",
    expected_date: "2026-07-15",
    expected_amount: "-180.00",
    posted_date: "2026-07-18",
    posted_amount: "-95.00",
    variance: "85.00",
    schedule_id: "sch-1",
    posted_description: "CITY UTIL AUTOPAY",
    note: null,
    amount_estimated: true,
    reason: "estimate",
  },
  evidence_summary: {
    count: 1,
    first: "2026-07-18",
    last: "2026-07-18",
    amount_range: { low: "-95.00", high: "-95.00" },
    cadence: null,
  },
  snooze_until: null,
  seen_count: 1,
  created_at: "2026-07-18T07:00:00Z",
  decided_at: null,
  reject_scope: null,
  result_entity_type: null,
  result_entity_id: null,
  ...over,
});

export const ruleOut = (over: Partial<Schemas["RuleOut"]> = {}): Schemas["RuleOut"] => ({
  id: "r-1",
  type: "transfer_link",
  state: "draft",
  priority: 100,
  predicate: 'a leg\'s payee is "ZEPHYR BKG SVC SENT" or an alias AND legs <= 3 days apart',
  action: "link assets.checking <-> assets.savings",
  applied_count: 0,
  note: null,
  window_days: 3,
  payee_scope: "ZEPHYR BKG SVC SENT",
  securities_trade: false,
  target_closed: false,
  ...over,
});

/** What POST /matching/link-preview answers (decision 241): a drafted rule
 * for Checking <-> the card scoped to a payee, not repeating by default. */
export const linkPreview = (
  over: Partial<Schemas["LinkPreviewOut"]> = {},
): Schemas["LinkPreviewOut"] => ({
  rule: {
    sentence:
      'Link transfers between Checking and Example Card when a side\'s payee is "EXAMPLE GYM" or an alias, of any amount, up to 5 days apart, from 2026-10-14',
    fields: {
      pair_account_a: "a-1",
      pair_account_b: "a-3",
      payee_scope_id: "p-1",
      match_field: null,
      match_mode: null,
      match_text: null,
      amount_exact: null,
      window_days: null,
      effective_from: "2026-10-14",
    },
  },
  covered_by: null,
  repeats: false,
  reason: { linked_before: 0, would_link: 0 },
  start: "2026-10-14",
  earlier: 0,
  later: 0,
  automatic: true,
  ...over,
});

/** A transfer_pair suggestion (#386, decision 102): 250.00 leaves checking and
 * arrives on the card a day later, with nothing in the bank text to link it. */
export const transferPairSuggestion = (
  over: Partial<Schemas["SuggestionOut"]> = {},
): Schemas["SuggestionOut"] => ({
  id: "s-4",
  kind: "transfer_pair",
  status: "open",
  source: "detected",
  confidence: null,
  headline:
    "Link 250.00 from Checking (2026-10-14) to Example Card (2026-10-15) as one " +
    "transfer",
  draft: {
    version: 1,
    outgoing_id: "t-out",
    incoming_id: "t-in",
    from_account: "assets.checking",
    to_account: "liabilities.card",
    amount: "250.00",
    outgoing_date: "2026-10-14",
    incoming_date: "2026-10-15",
    date_gap_days: 1,
    outgoing_description: "EXAMPLE BANK WEB DEBIT",
    incoming_description: "THANK YOU FOR YOUR REMITTANCE",
  },
  evidence_summary: {
    count: 1,
    first: "2026-10-14",
    last: "2026-10-14",
    amount_range: { low: "250.00", high: "250.00" },
    cadence: null,
  },
  snooze_until: null,
  seen_count: 1,
  created_at: "2026-10-15T07:00:00Z",
  decided_at: null,
  reject_scope: null,
  result_entity_type: null,
  result_entity_id: null,
  ...over,
});

/** A transfer candidate as the register lists it; `suggestion_id` names its
 * inbox card when it has one. */
export const transferCandidate = (
  over: Partial<Schemas["TransferCandidateOut"]> = {},
): Schemas["TransferCandidateOut"] => ({
  outgoing_id: "t-out",
  incoming_id: "t-in",
  amount: "250.0000",
  date_gap_days: 1,
  outgoing_description: "EXAMPLE BANK WEB DEBIT",
  incoming_description: "THANK YOU FOR YOUR REMITTANCE",
  suggestion_id: null,
  ...over,
});

/** GET /config/network (#632, #771) for a Compose install at its defaults:
 * this machine only, opened directly. RFC 5737 addresses in overrides. */
export const networkOut = (over: Partial<Schemas["NetworkOut"]> = {}): Schemas["NetworkOut"] => ({
  reach: "this_machine",
  public_url: "http://localhost:8000",
  mcp_url: "http://localhost:8000/mcp",
  allowed_hosts: [],
  bind_address: "127.0.0.1",
  public_url_is_local: true,
  request_host: "localhost:8000",
  request_host_accepted: true,
  guide_url: "https://docs.example.com/how-to/docker-compose/#reach-purser-from-other-machines",
  port_reach: "this_machine",
  via_proxy: false,
  forwarded_trusted: null,
  forwarded_allow_ips: null,
  forwarded_trusts_everyone: false,
  proxy_address: null,
  proxy_guide_url: "https://docs.example.com/how-to/reverse-proxy/",
  ...over,
});

/** GET /categorize/status (#776): AI categorization off and nothing asked,
 * unless a test says otherwise. */
export const categorizeStatus = (
  over: Partial<Schemas["CategorizeStatus"]> = {},
): Schemas["CategorizeStatus"] => ({
  provider: "none",
  model: "",
  configured: false,
  daily_limit: 200,
  asked_today: 0,
  remaining_today: 200,
  waiting: 0,
  unplaced: 0,
  ...over,
});

/** GET /config as the server answers it: every value at its default, key and
 * secrets unset, encryption on with the key not yet recorded. */
export const configOut = (
  values: Partial<Schemas["ConfigOut"]["values"]> = {},
  over: Partial<Omit<Schemas["ConfigOut"], "values">> = {},
): Schemas["ConfigOut"] => ({
  values: {
    sync_schedule: { preset: "daily", hour: 6, minute: 30 },
    auto_match: "when_certain",
    transfer_window_days: 5,
    entry_match_days: 5,
    ai_provider: "none",
    ai_model: null,
    ai_base_url: "https://api.example.com/v1",
    ai_timeout_seconds: 30,
    ai_min_confidence: 0.7,
    ai_daily_limit: 200,
    review_uncategorized: true,
    attention_uncategorized_days: 90,
    grafana_url: null,
    session_ttl_days: 7,
    session_idle_hours: 8,
    audit_retention_days: 90,
    event_callback_origins: [],
    oidc_issuer: null,
    oidc_client_id: null,
    oidc_enabled: false,
    oidc_auto_provision: false,
    price_provider: "none",
    price_fallback_provider: "none",
    price_crypto_provider: "none",
    price_stale_days: 7,
    feed_stale_days: 4,
    timezone: "UTC",
    ask_before: "never",
    ...values,
  },
  overridden: [],
  ai_api_key_set: false,
  ai_disclosure: [
    {
      capability: "categorize",
      when: "To categorize a transaction that no rule or earlier choice covers, and when you ask it to re-categorize transactions you choose",
      sends: ["its payee, description and amount", "your categories and their descriptions"],
    },
  ],
  oidc_client_secret_set: false,
  price_api_key_set: false,
  price_fallback_api_key_set: false,
  sync_reschedule_live: true,
  plaid_enabled: false,
  encryption: {
    field_encryption_active: true,
    canary_ok: true,
    key_fingerprint: "abcd1234",
    key_acknowledged_at: null,
    encrypted_scopes: [],
  },
  ...over,
});

/** A split suggestion (#590, decision 118): a new 2550.00 paycheck offered
 * the payee's last split, the 50.00 difference on the salary line and the
 * 401(k) line backed by the one exact bank row. */
export const splitSuggestion = (
  over: Partial<Schemas["SuggestionOut"]> = {},
): Schemas["SuggestionOut"] => ({
  id: "s-5",
  kind: "split",
  status: "open",
  source: "detected",
  confidence: null,
  headline: "Split the 2550.00 row of 2026-11-14 on Checking like last time (3 lines)",
  draft: {
    version: 1,
    transaction_id: "t-pay",
    template_id: "t-last",
    account: "assets.checking",
    date: "2026-11-14",
    amount: "2550.00",
    template_amount: "2500.00",
    payee: "EXAMPLE PAYROLL",
    lines: [
      { target: "income.salary", amount: "4050.00", memo: null, backing_ids: [] },
      { target: "expenses.taxes", amount: "-900.00", memo: "withholding", backing_ids: [] },
      { target: "[assets.retirement]", amount: "-600.00", memo: null, backing_ids: ["t-401k"] },
    ],
  },
  evidence_summary: {
    count: 1,
    first: "2026-10-31",
    last: "2026-10-31",
    amount_range: { low: "2500.00", high: "2500.00" },
    cadence: null,
  },
  snooze_until: null,
  seen_count: 1,
  created_at: "2026-11-14T07:00:00Z",
  decided_at: null,
  reject_scope: null,
  result_entity_type: null,
  result_entity_id: null,
  ...over,
});

/** A balance-history window (#594): three days, up then down. */
export const balanceHistoryOut = (
  over: Partial<Schemas["BalanceHistoryOut"]> = {},
): Schemas["BalanceHistoryOut"] => ({
  account_id: "a-1",
  path: "assets.checking",
  currency: "USD",
  range: "1y",
  // A long history: every window is offered (#1208).
  ranges: ["1m", "3m", "6m", "ytd", "1y", "5y", "10y", "all"],
  start: "2026-11-01",
  end: "2026-11-03",
  method: "postings",
  interval_days: 1,
  points: [
    { date: "2026-11-01", balance: "100.0000" },
    { date: "2026-11-02", balance: "250.0000" },
    { date: "2026-11-03", balance: "200.0000" },
  ],
  current: "200.0000",
  change: "100.0000",
  change_pct: "100.00",
  low: { date: "2026-11-01", balance: "100.0000" },
  high: { date: "2026-11-02", balance: "250.0000" },
  first_activity: "2026-11-01",
  ...over,
});

/** A brokerage account's holdings table (#595): two lines and some cash. */
export const holdingsSummaryOut = (
  over: Partial<Schemas["HoldingsSummaryOut"]> = {},
): Schemas["HoldingsSummaryOut"] => ({
  account_id: "a-1",
  as_of: "2026-11-20",
  source: "feed",
  closed: false,
  cash: "500.0000",
  cash_weight_pct: "20.83",
  market_value: "1900.0000",
  cost_basis: "1500.0000",
  unrealized_gain: "400.0000",
  gain_pct: "26.67",
  total: "2400.0000",
  lines: [
    holdingLine({ symbol: "AAAA", name: "Example Growth Fund", quantity: "10.000000", price: "150.000000", market_value: "1500.0000", cost_basis: "1000.0000", unrealized_gain: "500.0000", gain_pct: "50.00", weight_pct: "62.50" }),
    holdingLine({ symbol: "BBBB", quantity: "4.000000", price: "100.000000", market_value: "400.0000", cost_basis: "500.0000", unrealized_gain: "-100.0000", gain_pct: "-20.00", weight_pct: "16.67" }),
  ],
  ...over,
});

export const holdingLine = (
  over: Partial<Schemas["HoldingsSummaryLineOut"]> = {},
): Schemas["HoldingsSummaryLineOut"] => ({
  symbol: "AAAA",
  name: null,
  source: "feed",
  position_id: null,
  quantity: "1.000000",
  price: "1.000000",
  price_as_of: "2026-11-20",
  price_source: null,
  market_value: "1.0000",
  cost_basis: null,
  unrealized_gain: null,
  gain_pct: null,
  weight_pct: null,
  in_transit: null,
  stale_price: false,
  no_price: false,
  unpriceable: false,
  value_out_of_range: false,
  kind: "security",
  ...over,
});

/* Budgets (#706). Money in decimal strings, as the API sends it. */

export const budgetOut = (over: Partial<Schemas["BudgetOut"]> = {}): Schemas["BudgetOut"] => ({
  id: "b-1",
  name: "Household",
  notes: null,
  starts_on: "2026-01-01",
  is_active: true,
  archived_at: null,
  copied_from_id: null,
  line_count: 0,
  monthly_equivalent: { income: "0.00", expense: "0.00", net: "0.00" },
  created_at: "2026-01-02T12:00:00Z",
  updated_at: "2026-01-02T12:00:00Z",
  ...over,
});

export const budgetLineOut = (over: Partial<Schemas["BudgetLineOut"]> = {}): Schemas["BudgetLineOut"] => {
  const base: Schemas["BudgetLineOut"] = {
    category: "expenses.food.groceries",
    category_id: "c-groceries",
    kind: "expense",
    effective_from: "2026-01-01",
    period: "monthly",
    amount: "600.0000",
    month_amounts: null,
    ended: false,
    next_change: null,
    versions: null,
    ...over,
  };
  return {
    ...base,
    versions: over.versions ?? [
      { effective_from: base.effective_from, period: base.period, amount: base.amount, month_amounts: base.month_amounts },
    ],
  };
};

export const budgetDetail = (
  over: Partial<Schemas["BudgetDetailOut"]> = {},
): Schemas["BudgetDetailOut"] => ({
  ...budgetOut(),
  lines: [],
  upcoming_lines: [],
  warnings: [],
  ...over,
});

export const statusLine = (
  over: Partial<Schemas["BudgetStatusLineOut"]> = {},
): Schemas["BudgetStatusLineOut"] => ({
  category: "expenses.food.groceries",
  category_id: "c-groceries",
  kind: "expense",
  period: "monthly",
  parent: null,
  top_most: true,
  budget: "600.00",
  actual: "250.00",
  variance: "350.00",
  expected_to_date: "320.00",
  vs_expected: "-70.00",
  scheduled_remaining: "0.00",
  left: "350.00",
  days_remaining: 14,
  per_day: "25.00",
  state: "on_track",
  ytd: { budget: "6600.00", actual: "6100.00", variance: "500.00" },
  everything_else: null,
  ...over,
});

const totalsSide = (over: Partial<Schemas["BudgetExpenseTotalsOut"]> = {}): Schemas["BudgetExpenseTotalsOut"] => ({
  budget: "0.00",
  actual: "0.00",
  variance: "0.00",
  scheduled_remaining: "0.00",
  left: "0.00",
  days_remaining: 14,
  per_day: null,
  actual_with_unbudgeted: null,
  ...over,
});

export const budgetStatus = (
  over: Partial<Schemas["BudgetStatusOut"]> & {
    expense?: Partial<Schemas["BudgetExpenseTotalsOut"]>;
    income?: Partial<Schemas["BudgetTotalsSideOut"]>;
  } = {},
): Schemas["BudgetStatusOut"] => {
  const { expense, income, ...rest } = over;
  return {
    budget: { id: "b-1", name: "Household", is_active: true, starts_on: "2026-01-01" },
    view: "month",
    period: "2026-11",
    start: "2026-11-01",
    end: "2026-11-30",
    ledger_day: "2026-11-17",
    paced: true,
    prorated: false,
    category: null,
    headline: "",
    lines: [],
    yearly_lines: [],
    totals: {
      income: totalsSide(income),
      expense: totalsSide(expense),
      net: { budget: "0.00", actual: "0.00" },
    },
    yearly_totals: null,
    unbudgeted: { total: "0.00", categories: [], category_count: 0, truncated: false },
    warnings: [],
    counts: { lines: 0, over: 0, projected_over: 0, above_plan: 0 },
    ...rest,
  };
};

/* GET /attention/summary (#750) as the server answers it: every type in its
 * order, with its words, level, suggestion kinds and old link keys (copied
 * from the server's table for the tests, never read by the app). */
const ATTENTION_TYPES: [string, string, Schemas["AttentionTypeOut"]["level"], string, string[], string[]][] = [
  ["late_bills", "Late bills", "problem", "Planned payments, deposits and transfers past their date with nothing recorded for them yet. Find the payment or say what happened.", [], ["late_bills"]],
  ["unmatched_entries", "Unmatched entries", "problem", "Entries you recorded that no bank transaction has matched, 2 days past the entry match window. Find the transaction or correct the entry.", [], []],
  ["reconciliation_adjustments", "Reconciliation adjustments", "problem", "A reconcile posted a difference nobody has explained or accepted.", [], []],
  ["bank_connections", "Bank connections", "problem", "A bank login needs you: sign in again at SimpleFIN Bridge.", [], []],
  ["rules_to_closed_accounts", "Rules to closed accounts", "problem", "An active rule sends rows to an account that is closed, so it files nothing. Reopen the account or change the rule.", [], []],
  ["payment_variations", "Payment variations", "decide", "A scheduled payment came in different from the plan.", ["match"], ["match"]],
  ["possible_transfers", "Possible transfers", "decide", "Bank transactions that may be one movement between your accounts, or the other side of a split's account line.", ["transfer_pair", "split_backing"], ["transfer_pair", "split_backing"]],
  ["split_entries", "Split entries to merge", "decide", "A bank row that equals several split lines counted before it came. Review them and merge the row with the lines it covers.", [], []],
  ["uncategorized", "Uncategorized transactions", "decide", "Bank transactions with no category. Only recent ones count toward the total; every one stays listed.", [], []],
  ["recommended_schedules", "Recommended scheduled transactions", "recommended", "Repeating payments Purser found, to add to your forecast.", ["schedule"], ["schedule"]],
  ["category_rules", "Category rules", "recommended", "Ways to file incoming transactions like ones you filed before. A new rule stays a draft until you activate it.", ["split", "transfer_link", "trade_rule"], ["split", "transfer_link", "trade_rule"]],
  ["uncategorized_other", "Other uncategorized transactions", "recommended", "Transactions with no category that need no review, such as imported history. Categorize them for complete reports.", [], []],
  ["confirmed_automatically", "Confirmed automatically", "done", "Settled by a schedule's rule, or attached to its split line, in the last 7 days. Nothing to decide.", [], ["auto_confirmed"]],
];
const ATTENTION_LEVELS: [Schemas["AttentionLevelOut"]["key"], string, string][] = [
  ["problem", "Problems", "Something may be wrong. Check these first."],
  ["decide", "To decide", "Waiting for your decision. These count toward the total."],
  ["recommended", "Recommendations", "Optional. Things Purser could do for you from now on."],
  ["done", "Done for you", "Settled for you. Nothing to decide; send one to review if it looks wrong."],
];

/** The summary with these counts: `counts` for the types that hold no
 * suggestions, `kinds` per suggestion kind (a suggestion type's count is the
 * sum of its kinds), `recent` the uncategorized rows inside the window
 * (default: all of them), `extra` types a newer server adds. */
export function attentionSummaryOut({
  counts = {},
  kinds = {},
  recent,
  days = 90,
  extra = [],
}: {
  counts?: Record<string, number>;
  kinds?: Record<string, number>;
  recent?: number;
  days?: number;
  extra?: Schemas["AttentionTypeOut"][];
} = {}): Schemas["AttentionSummaryOut"] {
  const types: Schemas["AttentionTypeOut"][] = ATTENTION_TYPES.map(([key, title, level, help, held, legacy]) => {
    const typeKinds = held.map((kind) => ({ kind, count: kinds[kind] ?? 0 }));
    const count = held.length ? typeKinds.reduce((n, k) => n + k.count, 0) : (counts[key] ?? 0);
    const counted =
      level === "recommended" || level === "done" ? 0 : key === "uncategorized" ? (recent ?? count) : count;
    return { key, title, help, level, count, counted, kinds: typeKinds, legacy_keys: legacy };
  });
  // A newer server's own type comes after the named decide types.
  const at = types.findIndex((t) => t.level === "recommended");
  types.splice(at, 0, ...extra);
  const levels = ATTENTION_LEVELS.map(([key, title, help]) => {
    const of = types.filter((t) => t.level === key);
    return {
      key,
      title,
      help,
      count: of.reduce((n, t) => n + t.count, 0),
      counted: of.reduce((n, t) => n + t.counted, 0),
    };
  });
  return {
    counted: levels.reduce((n, l) => n + l.counted, 0),
    uncategorized_days: days,
    levels,
    types,
  };
}

/** GET /plaid (#688): no keys saved and nothing linked unless `over` says
 * otherwise. Synthetic institutions only. */
export function plaidStatusOut(over: Partial<Schemas["PlaidStatusOut"]> = {}): Schemas["PlaidStatusOut"] {
  return {
    configured: false,
    client_id_set: false,
    secret_set: false,
    environment: null,
    counts: { linked: 0, active: 0, unexchanged: 0 },
    items: [],
    sessions: [],
    ...over,
  };
}

/** A split_backing suggestion (#627, decision 180): a 600.00 contribution on
 * the 401(k) that may be the other side of the paycheck split's line. */
export const splitBackingSuggestion = (
  over: Partial<Schemas["SuggestionOut"]> = {},
): Schemas["SuggestionOut"] => ({
  id: "s-sb",
  kind: "split_backing",
  status: "open",
  source: "detected",
  confidence: null,
  headline:
    "Attach the 600.00 row of 2026-11-26 on Example 401(k) to the split of 2026-11-24 on " +
    "Checking (its line to Example 401(k))",
  draft: {
    version: 1,
    split_transaction_id: "tx-split",
    split_account: "assets.checking",
    split_date: "2026-11-24",
    payee: "EXAMPLE PAYROLL",
    line_target: "[assets.retirement]",
    line_amount: "-600.0000",
    account: "assets.retirement",
    rows: [{ id: "row-1", date: "2026-11-26", amount: "600.0000", status: "posted" }],
    automatic: false,
  },
  evidence_summary: {
    count: 1,
    first: "2026-11-26",
    last: "2026-11-26",
    amount_range: { low: "600.00", high: "600.00" },
    cadence: null,
  },
  snooze_until: null,
  seen_count: 1,
  created_at: "2026-11-27T08:00:00Z",
  decided_at: null,
  reject_scope: null,
  result_entity_type: null,
  result_entity_id: null,
  ...over,
});

/** GET /merges for one destination account (#1042): two split entries from
 * paychecks waiting on a synthetic 401(k), and one bank row that settles
 * both together. No supported combination unless a test passes one
 * (`combinationOut`). */
export const splitEntriesOut = (over: Partial<Schemas["SplitEntriesOut"]> = {}): Schemas["SplitEntriesOut"] => ({
  account_id: "acct-401k",
  account: "assets.retirement",
  account_name: "Example 401(k)",
  entries: [
    {
      transaction_id: "tx-pay-1",
      line: 1,
      date: "2026-11-14",
      payee: "EXAMPLE PAYROLL",
      amount: "400.0000",
      memo: null,
      waiting_days: 3,
      no_counterpart: false,
    },
    {
      transaction_id: "tx-bonus-1",
      line: 2,
      date: "2026-11-14",
      payee: "EXAMPLE BONUS",
      amount: "200.0000",
      memo: null,
      waiting_days: 3,
      no_counterpart: false,
    },
  ],
  rows: [
    {
      transaction_id: "row-401k-1",
      date: "2026-11-16",
      amount: "600.0000",
      status: "posted",
      description: "EXAMPLE PLAN CONTRIBUTION",
    },
  ],
  combinations: [],
  undone: [],
  reconcile_count: 0,
  oldest: "2026-11-14",
  ...over,
});

/** A supported combination (#1186, decision 227): the bank row above and
 * the two entries that sum exactly to it, one dated two days before the row
 * and one the day after. */
export const combinationOut = (over: Partial<Schemas["CombinationOut"]> = {}): Schemas["CombinationOut"] => ({
  row: splitEntriesOut().rows[0],
  entries: [
    { transaction_id: "tx-pay-1", line: 1, date: "2026-11-14", payee: "EXAMPLE PAYROLL", memo: null, amount: "400.0000", days_from_row: -2 },
    { transaction_id: "tx-bonus-1", line: 2, date: "2026-11-17", payee: null, memo: "Bonus", amount: "200.0000", days_from_row: 1 },
  ],
  total: "600.0000",
  difference: "0.0000",
  same_payee: true,
  ...over,
});

/** POST /merges's answer (#1042): the row above as the record of both
 * entries. */
export const mergeOut = (over: Partial<Schemas["MergeOut"]> = {}): Schemas["MergeOut"] => ({
  merge_id: "m-1",
  dry_run: true,
  kind: "feed_rows",
  account: "assets.retirement",
  account_id: "acct-401k",
  automatic: false,
  converted: false,
  unmerged: false,
  date: "2026-11-16",
  amount: "600.0000",
  entries: [
    { transaction_id: "tx-pay-1", line: 1, date: "2026-11-14", payee: "EXAMPLE PAYROLL", amount: "400.0000" },
    { transaction_id: "tx-bonus-1", line: 2, date: "2026-11-14", payee: "EXAMPLE BONUS", amount: "200.0000" },
  ],
  rows: [
    {
      transaction_id: "row-401k-1",
      date: "2026-11-16",
      amount: "600.0000",
      status: "posted",
      description: "EXAMPLE PLAN CONTRIBUTION",
    },
  ],
  ...over,
});

/** The Overview's net worth history (#1208): a year of history, every
 * window up to 1Y offered, opened at 1Y. */
export const netWorthHistoryOut = (
  over: Partial<Schemas["NetWorthHistoryOut"]> = {},
): Schemas["NetWorthHistoryOut"] => ({
  range: "1y",
  start: "2025-11-17",
  end: "2026-11-17",
  interval_days: 1,
  history_start: "2024-06-09",
  ranges: ["1m", "3m", "6m", "ytd", "1y", "all"],
  points: [
    { date: "2025-11-17", net_worth: "1000.1000" },
    { date: "2026-05-17", net_worth: "900.0000" },
    { date: "2026-11-17", net_worth: "1120.3000" },
  ],
  current: "1120.3000",
  change: "120.2000",
  change_pct: "12.02",
  ...over,
});
