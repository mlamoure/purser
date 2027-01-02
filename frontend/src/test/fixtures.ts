/* Typed builders for API payloads the component tests mock. Synthetic data
 * only; money stays in decimal strings, as the API sends it. */

import type { components } from "../api/schema";
import type { CallInit } from "./api";

type Schemas = components["schemas"];

type TestAccount = Schemas["AccountOut"] & Pick<Schemas["AccountDetailOut"], "default_forecast_days">;

export const accountOut = (over: Partial<TestAccount> = {}): TestAccount => ({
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
  feed_cost_basis: "total",
  lot_method: "fifo",
  min_balance: null,
  credit_limit: null,
  closed_at: null,
  default_forecast_days: 30,
  hidden_at: null,
  favorite_at: null,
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
  tags: [],
  warnings: [],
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
  tags: [],
  warnings: [],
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

/** GET /connect (#1332) for an install on the home network: Purser's own
 * certificate authority, pinned by its fingerprint. RFC 1918 address. */
export const CONNECT_FINGERPRINT = `sha256:${"ab12".repeat(16)}`;
export const connectLinkOut = (
  over: Partial<Schemas["ConnectLinkOut"]> = {},
): Schemas["ConnectLinkOut"] => ({
  link: `purser://connect?url=https://192.168.1.20:8443&fp=${CONNECT_FINGERPRINT}`,
  url: "https://192.168.1.20:8443",
  trust: "purser_ca",
  fingerprint: CONNECT_FINGERPRINT,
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
    update_checks_enabled: true,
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
    schedule_materialize_days: 60,
    grafana_url: null,
    session_ttl_days: 7,
    session_idle_hours: 8,
    grant_ttl_days: 90,
    audit_retention_days: 90,
    agent_ui_enabled: true,
    agent_ui_expire_days: 7,
    agent_ui_icon: null,
    agent_ui_name: "",
    event_callback_origins: [],
    oidc_issuer: null,
    oidc_client_id: null,
    oidc_enabled: false,
    oidc_auto_provision: false,
    price_provider: "none",
    price_fallback_provider: "none",
    price_crypto_provider: "none",
    price_stale_days: 7,
    price_benchmarks: ["SPY"],
    price_class_benchmarks: {
      us_stocks: "VTI",
      international_stocks: "VXUS",
      bonds: "BND",
      cash: "BIL",
      real_estate: "VNQ",
    },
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
  headline: "Split the 2550.00 transaction of 2026-11-14 on Checking like last time (3 lines)",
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

type ChartEvent = NonNullable<Schemas["BalanceChartPointOut"]["events"]>[number];

/** A forecast event as the balance chart read sends it. */
export const chartEvent = (label: string, amount: string, over: Partial<ChartEvent> = {}): ChartEvent => ({
  label,
  amount,
  overdue: false,
  projected: false,
  basis: null,
  certainty: null,
  range: null,
  transaction_id: null,
  payee: null,
  schedule_id: null,
  occurrence_date: null,
  ...over,
});

export type ChartDay = { date: string; value: string; events?: ChartEvent[]; low?: string; high?: string };

/** A balance chart read (#1333). The fixture states every figure the
 * server would send (nothing is worked out here): by default history Nov 1
 * to Nov 3 (today), then a forecast from Nov 3: a dip on Nov 4 (Rent and
 * Phone) and payday on Nov 5. `lowest` is the index of the marked point;
 * `forecast: null` leaves the forecast out. */
export function balanceChartOut({
  history = [
    ["2026-11-01", "100.0000"],
    ["2026-11-02", "250.0000"],
    ["2026-11-03", "200.0000"],
  ],
  forecast = [
    { date: "2026-11-03", value: "200.0000" },
    { date: "2026-11-04", value: "80.0000", events: [chartEvent("Rent", "-100.0000"), chartEvent("Phone", "-20.0000")] },
    { date: "2026-11-05", value: "480.0000", events: [chartEvent("Payroll", "400.0000")] },
  ],
  lowest,
  over = {},
}: {
  history?: [string, string][];
  forecast?: ChartDay[] | null;
  lowest?: number;
  over?: Partial<Schemas["BalanceChartOut"]>;
} = {}): Schemas["BalanceChartOut"] {
  const owed = over.owed ?? false;
  const points: Schemas["BalanceChartPointOut"][] = [
    ...history.map(([date, value]) => ({ date, value, forecast: false })),
    ...(forecast ?? []).map((d) => ({
      date: d.date,
      value: d.value,
      forecast: true,
      low: d.low ?? null,
      high: d.high ?? null,
      scheduled: d.events?.length ?? 0,
      events: d.events ?? [],
    })),
  ];
  const lowIndex = lowest ?? (forecast ? history.length + 1 : 0);
  const low = points[lowIndex];
  const markers: Schemas["BalanceChartMarkerOut"][] = [
    { kind: owed ? "most_owed" : "lowest", date: low.date, value: low.value, index: lowIndex, forecast: low.forecast },
  ];
  if (forecast) markers.push({ kind: "today", date: history[history.length - 1][0], index: history.length - 1 });
  points.forEach((p, index) => {
    if (p.scheduled) markers.push({ kind: "scheduled", date: p.date, index, count: p.scheduled });
  });
  const last = forecast?.[forecast.length - 1];
  return {
    account_id: "a-1",
    currency: "USD",
    owed,
    today: forecast ? forecast[0].date : history[history.length - 1][0],
    history: "3m",
    forecast: forecast ? 30 : null,
    method: "postings",
    first_activity: history[0][0],
    // A long history: every window is offered (#1208).
    ranges: ["1m", "3m", "6m", "ytd", "1y", "5y", "10y", "all"],
    points,
    markers,
    alerts: [],
    tiles: {
      change: "100.0000",
      change_pct: "100.00",
      opening: { date: history[0][0], value: history[0][1] },
      current: history[history.length - 1][1],
      lowest: { date: low.date, value: low.value, forecast: low.forecast, below_minimum: null, over_limit: null },
      at_end: last ? { date: last.date, value: last.value } : null,
    },
    footnote: forecast
      ? { scheduled_count: 2, flat: false, banded: false, suggestions_open: 0, matches_pending: 0, could_dip: null }
      : null,
    schedules_ending: [],
    ...over,
  };
}

/** A route for the balance chart read answering what each call asks for:
 * its history window, and a flat forecast when it asks for one. */
export const balanceChartRoute = (init: CallInit) => {
  const query = (init.params?.query ?? {}) as { history?: string; forecast?: number };
  const days = query.forecast ?? null;
  const chart = balanceChartOut({
    forecast: days == null ? null : [{ date: "2026-11-03", value: "200.0000" }, { date: "2026-11-04", value: "200.0000" }],
    lowest: 0,
    over: { history: (query.history ?? "1y") as Schemas["BalanceChartOut"]["history"], forecast: days },
  });
  if (chart.footnote) chart.footnote = { ...chart.footnote, scheduled_count: 0, flat: true };
  if (days != null) chart.tiles = { ...chart.tiles, at_end: null };
  return { data: chart, status: 200 };
};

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

/** One account in GET /holdings/portfolio (#1343). */
export const portfolioAccountOut = (
  over: Partial<Schemas["PortfolioAccountOut"]> = {},
): Schemas["PortfolioAccountOut"] => {
  const { lines, ...summary } = holdingsSummaryOut();
  return {
    ...summary,
    name: "Example Brokerage",
    path: "assets.example_brokerage",
    currency: "USD",
    investment_kind: "brokerage",
    investment_group: "brokerage",
    tax_treatment: "taxable",
    feed_provider: "simplefin",
    lines: lines.map((line) => ({ ...line, manual_price: false, short_term_gain: null, long_term_gain: null })),
    unvested: [],
    ...over,
  };
};

/** GET /holdings/portfolio (#684, #1343): the accounts given, one section
 * per account group, totals per currency. */
export const portfolioOut = (
  accounts: Schemas["PortfolioAccountOut"][] = [portfolioAccountOut()],
  over: Partial<Schemas["PortfolioOut"]> = {},
): Schemas["PortfolioOut"] => {
  const groups = (["brokerage", "retirement", "other"] as const).filter((g) =>
    accounts.some((a) => a.investment_group === g),
  );
  return {
    as_of: "2026-11-20",
    totals: [{ currency: "USD", market_value: "1900.0000", cash: "500.0000", total: "2400.0000" }],
    accounts,
    lines: accounts.reduce((n, a) => n + a.lines.length, 0),
    stale_price: 0,
    no_price: 0,
    unpriceable: 0,
    groups: [...groups],
    group_by: "account",
    sections: groups.map((key) => ({
      key,
      account_ids: accounts.filter((a) => a.investment_group === key).map((a) => a.account_id),
      currency: "USD",
      total: "2400.0000",
      unrealized_gain: "400.0000",
      holdings: [],
    })),
    ...over,
  };
};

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
  ["payment_variations", "Confirm matches", "decide", "Compare bank transactions with their planned payments before confirming.", ["match"], ["match"]],
  ["possible_transfers", "Possible transfers", "decide", "Bank transactions that may be one movement between your accounts, or the other side of a split's account line.", ["transfer_pair", "split_backing"], ["transfer_pair", "split_backing"]],
  ["split_entries", "Split entries to match", "decide", "A bank transaction that equals several split lines counted before it came. Review and match it with the lines it covers.", [], []],
  ["uncategorized", "Uncategorized transactions", "decide", "Bank transactions with no category. Find older ones in Transactions.", [], []],
  ["recommended_schedules", "Recommended scheduled transactions", "recommended", "Repeating payments Purser found, to add to your forecast.", ["schedule"], ["schedule"]],
  ["schedule_changes", "Proposed schedule changes", "recommended", "Changes your agent suggests for existing scheduled transactions.", ["schedule_update"], ["schedule_update"]],
  ["category_rules", "Category rules", "recommended", "Ways to file incoming transactions like ones you filed before. A new rule stays a draft until you activate it.", ["split", "trade_rule"], ["split", "transfer_link", "trade_rule"]],
  ["uncategorized_other", "Other uncategorized transactions", "recommended", "Transactions with no category that need no review, such as imported history. Categorize them for complete reports.", [], []],
  ["stale_prices", "Stale prices", "recommended", "Holdings still valued at an old price, so the account's value and net worth may be off. Record a newer price.", [], []],
  ["confirmed_automatically", "Confirmed automatically", "done", "Matched by a schedule's rule, or to a split entry, in the last 7 days. Nothing to decide.", [], ["auto_confirmed"]],
];
const ATTENTION_LEVELS: [Schemas["AttentionLevelOut"]["key"], string, string][] = [
  ["problem", "Problems", "Something may be wrong. Check these first."],
  ["decide", "To decide", "Waiting for your decision. These count toward the total."],
  ["recommended", "Recommendations", "Optional. Things Purser could do for you from now on."],
  ["done", "Done for you", "Matched for you. Nothing to decide; send one to review if it looks wrong."],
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
    "Match the 600.00 transaction of 2026-11-26 on Example 401(k) to the split entry of 2026-11-24 from " +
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

/** The net worth chart read (#1333): the history above with today's
 * figures; the tile values may be given at the top level. */
export const netWorthChartOut = ({
  change = "120.2000",
  change_pct = "12.02",
  net_worth = "1120.3000",
  assets = "1500.0000",
  liabilities = "-380.0000",
  ...over
}: Partial<Schemas["NetWorthChartOut"]> & Partial<Schemas["NetWorthChartOut"]["tiles"]> = {}): Schemas["NetWorthChartOut"] => ({
  today: "2026-11-17",
  range: "1y",
  start: "2025-11-17",
  end: "2026-11-17",
  history_start: "2024-06-09",
  ranges: ["1m", "3m", "6m", "ytd", "1y", "all"],
  points: [
    { date: "2025-11-17", value: "1000.1000" },
    { date: "2026-05-17", value: "900.0000" },
    { date: "2026-11-17", value: "1120.3000" },
  ],
  tiles: { net_worth, assets, liabilities, change, change_pct },
  ...over,
});

/** The budget chart read (#1333) a server would send for `status`: a bar
 * per top-most line, grouped as spending, income and yearly lines, named by
 * `name`. A stand-in for the server in page tests. */
export function budgetChartOut(
  status: Schemas["BudgetStatusOut"],
  name: (path: string) => string = (path) => path,
): Schemas["BudgetChartOut"] {
  const bar = (l: Schemas["BudgetStatusLineOut"]): Schemas["BudgetChartBarOut"] => ({
    category: l.category,
    name: name(l.category),
    kind: l.kind,
    period: l.period,
    budget: l.budget,
    actual: l.actual,
    variance: l.variance,
    scheduled_remaining: l.scheduled_remaining ?? null,
    expected_to_date: l.expected_to_date ?? null,
    state: l.state,
  });
  const monthly = status.lines.filter((l) => l.top_most);
  const groups: Schemas["BudgetChartGroupOut"][] = [
    { kind: "expense" as const, label: "Spending", bars: monthly.filter((l) => l.kind === "expense").map(bar) },
    { kind: "income" as const, label: "Income", bars: monthly.filter((l) => l.kind === "income").map(bar) },
    { kind: "yearly" as const, label: "Yearly lines, year to date", bars: status.yearly_lines.filter((l) => l.top_most).map(bar) },
  ].filter((g) => g.bars.length > 0);
  const bars = groups.flatMap((g) => g.bars);
  return {
    budget_id: status.budget.id,
    view: status.view,
    period: status.period,
    start: status.start,
    end: status.end,
    paced: status.paced,
    groups,
    counts: {
      bars: bars.length,
      over: bars.filter((b) => b.kind === "expense" && b.state === "over").length,
      projected_over: bars.filter((b) => b.kind === "expense" && b.state === "projected_over").length,
    },
    legend: {
      scheduled: bars.some((b) => b.scheduled_remaining != null && !/^-|^0(\.0*)?$/.test(b.scheduled_remaining)),
      paced: bars.some((b) => b.expected_to_date != null),
    },
  };
}

/** GET /investments/performance for a synthetic portfolio (#1344): $10,000
 * at the start, $6,000 added, a gain of $1,234.56, against SPY. Every figure
 * is the server's, already consistent. */
export const performanceOut = (
  over: Partial<Schemas["InvestmentPerformanceOut"]> = {},
): Schemas["InvestmentPerformanceOut"] => ({
  scope: { kind: "all", account_ids: ["a-1", "a-2"] },
  period: { start: "2025-11-21", end: "2026-11-20", opening_date: "2025-11-20", yearly: false },
  figures: {
    start_value: "10000.0000",
    end_value: "17234.5600",
    joined: "0.0000",
    money_added: "6000.0000",
    gain: "1234.5600",
    income: "210.0000",
    fees: "-12.0000",
    market_gain: "1036.5600",
    your_return: { value: "8.12", basis: "whole_period" },
    investment_return: { value: "7.50" },
    uncategorized: { rows: 0, money_in: "0.0000", money_out: "0.0000" },
  },
  steps: [
    { kind: "start", amount: "10000.00" },
    { kind: "added", amount: "6000.00" },
    { kind: "market", amount: "1036.56" },
    { kind: "income", amount: "210.00" },
    { kind: "fees", amount: "-12.00" },
    { kind: "end", amount: "17234.56" },
  ],
  benchmarks: [
    {
      symbol: "SPY", price_only: false, as_of: "2026-11-20", end_value: "17400.0000", gain: "1400.0000",
      return: { value: "9.40", basis: "whole_period" }, difference_points: "-1.28", difference_value: "-165.4400",
    },
  ],
  rows: [],
  series: [
    { date: "2025-11-20", value: "10000.0000", put_in: "10000.0000", gain: "0.0000", growth: "0", benchmarks: [["10000.0000", "0"]] },
    { date: "2026-05-20", value: "13500.0000", put_in: "13000.0000", gain: "500.0000", growth: "0.031", benchmarks: [["13600.0000", "0.04"]] },
    { date: "2026-11-20", value: "17234.5600", put_in: "16000.0000", gain: "1234.5600", growth: "0.075", benchmarks: [["17400.0000", "0.094"]] },
  ],
  ...over,
});

/** GET /prices/status with a provider and two benchmarks (#1344). */
export const priceStatusOut = (over: Partial<Schemas["PriceStatusOut"]> = {}): Schemas["PriceStatusOut"] => ({
  provider: "tiingo",
  fallback_provider: "none",
  crypto_provider: "none",
  stale_days: 7,
  last_fetched_at: null,
  last_failure: null,
  symbols: [],
  benchmarks: [
    { symbol: "SPY", price_only: false, price_as_of: "2026-11-20" },
    { symbol: "VTI", price_only: false, price_as_of: "2026-11-20" },
  ],
  class_benchmarks: [],
  ...over,
});

/** GET /investments/performance for one holding (#1344 D2): XLOT over a
 * year, its own total return 12.5%, a $300.00 purchase on Jun 2, the
 * dividends it paid, and SPY beside it. Every figure is the server's. */
export const holdingPerformanceOut = (
  over: Partial<Schemas["InvestmentPerformanceOut"]> = {},
): Schemas["InvestmentPerformanceOut"] => performanceOut({
  scope: { kind: "holding", account_id: "broker", symbol: "XLOT", account_ids: ["broker"] },
  period: { start: "2024-02-29", end: "2025-02-28", opening_date: "2024-02-28", yearly: false },
  holding: {
    gain_on_it: "48.0000",
    money_added: "300.0000",
    paid_out: "6.0000",
    security_return: { value: "12.50", basis: "whole_period" },
    return: { value: "11.80", basis: "whole_period" },
    price_only: false,
    changes: [{ date: "2024-06-02", amount: "300.0000" }],
    benchmark_return: { value: "10.10", basis: "whole_period" },
    security_vs_benchmark_points: "2.40",
  },
  benchmarks: [
    {
      symbol: "SPY", price_only: false, as_of: "2025-02-28", end_value: "470.0000", gain: "40.0000",
      return: { value: "9.40", basis: "whole_period" }, difference_points: "2.40", difference_value: "8.0000",
    },
  ],
  series: [
    { date: "2024-02-28", value: "112.0000", put_in: "112.0000", gain: "0.0000", growth: "0", benchmarks: [["112.0000", "0"]], price: "14.0000", security_growth: "0" },
    { date: "2024-06-02", value: "420.0000", put_in: "412.0000", gain: "8.0000", growth: "0.02", benchmarks: [["415.0000", "0.03"]], price: "15.0000", security_growth: "0.071" },
    { date: "2025-02-28", value: "160.0000", put_in: "112.0000", gain: "48.0000", growth: "0.11", benchmarks: [["470.0000", "0.094"]], price: "20.0000", security_growth: "0.125" },
  ],
  ...over,
});

/** A synthetic scope: a 54/46 blend held in one account, a fund an agent
 * classified held in two, a crypto symbol, eight unclassified funds and
 * negative account cash (margin). */
const mixPart = (over: Partial<components["schemas"]["MixPartOut"]>) => ({
  symbol: "SYNTD", name: null, value: "0.0000", share: "0.0", weight: "100.0000", source: null,
  origin: null, account_id: null, ...over,
});

const UNCLASSIFIED_FUNDS = Array.from({ length: 8 }, (_, i) => ({
  symbol: `SYNU${i + 1}`, name: i === 0 ? "Example Target Retirement 2050 Trust" : null, value: "100.0000",
}));

export function allocationOut(over: Partial<components["schemas"]["AllocationOut"]> = {}): components["schemas"]["AllocationOut"] {
  const cells = (values: [string, string, string], keys: string[], shares: [string, string, string]) =>
    keys.map((key, i) => ({ key, value: values[i], share_of_class: values[i] === "0.0000" ? null : shares[i] }));
  const TAX = ["taxable", "tax_deferred", "tax_free"];
  const GROUP = ["brokerage", "retirement", "other"];
  return {
    as_of: "2026-11-17",
    total: "11500.0000",
    classes: [
      { class: "us_stocks", value: "6000.0000", share: "52.2", bar_share: "50.8", holdings: 2, parts: [
        mixPart({ symbol: "SYNTD", name: "Example Target Fund", value: "5400.0000", share: "47.0", weight: "54.0000",
          source: "set", origin: "manual", account_id: "a-1" }),
        mixPart({ symbol: "SYNTX", name: "Example Total Market", value: "600.0000", share: "5.2", source: "set", origin: "agent" }),
      ] },
      { class: "bonds", value: "4600.0000", share: "40.0", bar_share: "39.0", holdings: 1, parts: [
        mixPart({ symbol: "SYNTD", name: "Example Target Fund", value: "4600.0000", share: "40.0", weight: "46.0000",
          source: "set", origin: "manual", account_id: "a-1" }),
      ] },
      { class: "cash", value: "-300.0000", share: "-2.6", bar_share: null, holdings: 1, parts: [
        mixPart({ symbol: null, value: "-300.0000", share: "-2.6", source: "cash" }),
      ] },
      { class: "crypto", value: "400.0000", share: "3.5", bar_share: "3.4", holdings: 1, parts: [
        mixPart({ symbol: "COIN-USD", value: "400.0000", share: "3.5", source: "crypto", account_id: "a-2" }),
      ] },
      { class: "unclassified", value: "800.0000", share: "7.0", bar_share: "6.8", holdings: 8,
        parts: UNCLASSIFIED_FUNDS.map((s) => mixPart({ ...s, share: "0.9" })) },
    ],
    unclassified: { value: "800.0000", share: "7.0", symbols: UNCLASSIFIED_FUNDS },
    location: {
      tax_treatment: [
        { class: "us_stocks", cells: cells(["600.0000", "5400.0000", "0.0000"], TAX, ["10.0", "90.0", "0"]) },
        { class: "bonds", cells: cells(["0.0000", "4600.0000", "0.0000"], TAX, ["0", "100.0", "0"]) },
      ],
      group: [
        { class: "us_stocks", cells: cells(["600.0000", "5400.0000", "0.0000"], GROUP, ["10.0", "90.0", "0"]) },
        { class: "bonds", cells: cells(["0.0000", "4600.0000", "0.0000"], GROUP, ["0", "100.0", "0"]) },
      ],
      totals: {
        tax_treatment: TAX.map((key, i) => ({ key, value: ["1000.0000", "10500.0000", "0.0000"][i] })),
        group: GROUP.map((key, i) => ({ key, value: ["1000.0000", "10500.0000", "0.0000"][i] })),
      },
    },
    ...over,
  } as components["schemas"]["AllocationOut"];
}

/** allocationOut with a target for the scope (#1347, decision 373): 60% US
 * stocks, 30% bonds, 10% real estate. Real estate holds nothing, so it is a
 * zero-value row; Unclassified has no target. The drifts in dollars and the
 * unclassified value add up to 0, as the server's do. */
export function allocationTargetOut(over: Partial<components["schemas"]["AllocationOut"]> = {}): components["schemas"]["AllocationOut"] {
  const base = allocationOut();
  const drift: Record<string, [string, string, string]> = {
    us_stocks: ["60.0", "-7.8", "-900.0000"],
    bonds: ["30.0", "10.0", "1150.0000"],
    cash: ["0.0", "-2.6", "-300.0000"],
    crypto: ["0.0", "3.5", "400.0000"],
  };
  const classes = base.classes.flatMap((c) => {
    const [target_share, drift_points, drift_value] = drift[c.class] ?? [null, null, null];
    const row = { ...c, target_share, drift_points, drift_value };
    return c.class !== "cash" ? [row] : [row, {
      class: "real_estate" as const, value: "0.0000", share: "0.0", bar_share: null, holdings: 0, parts: [],
      target_share: "10.0", drift_points: "-10.0", drift_value: "-1150.0000",
    }];
  });
  return {
    ...base,
    classes,
    target: {
      account_id: null, group: null, origin: "manual", updated_at: "2026-11-17T12:00:00Z",
      mix: { us_stocks: "60.0000", bonds: "30.0000", real_estate: "10.0000" },
    },
    ...over,
  } as components["schemas"]["AllocationOut"];
}

/** A synthetic mix over a year (#1345): three chart days, account cash
 * negative (margin) on the last, so it has no `bar_share` there. */
export function allocationHistoryOut(over: Partial<components["schemas"]["AllocationHistoryOut"]> = {}): components["schemas"]["AllocationHistoryOut"] {
  const day = (date: string, total: string, classes: Record<string, [string, string | null, string | null]>) => ({
    date, total,
    classes: Object.fromEntries(Object.entries(classes).map(([c, [value, share, bar_share]]) => [c, { value, share, bar_share }])),
  });
  return {
    period: { start: "2025-11-17", end: "2026-11-17", opening_date: "2025-11-16" },
    clamped_from: null,
    mixes: "today's mixes applied to past holdings",
    points: [
      day("2025-11-17", "10000.0000", { us_stocks: ["6000.0000", "60.0", "60.0"], bonds: ["3000.0000", "30.0", "30.0"], cash: ["1000.0000", "10.0", "10.0"] }),
      day("2026-05-17", "10500.0000", { us_stocks: ["6300.0000", "60.0", "60.0"], bonds: ["3150.0000", "30.0", "30.0"], cash: ["1050.0000", "10.0", "10.0"] }),
      day("2026-11-17", "11500.0000", {
        us_stocks: ["6000.0000", "52.2", "50.8"], bonds: ["4600.0000", "40.0", "39.0"], cash: ["-300.0000", "-2.6", null],
        crypto: ["400.0000", "3.5", "3.4"], unclassified: ["800.0000", "7.0", "6.8"],
      }),
    ],
    end_shares: { us_stocks: "52.2", bonds: "40.0", cash: "-2.6", crypto: "3.5", unclassified: "7.0" },
    ...over,
  } as components["schemas"]["AllocationHistoryOut"];
}

/** GET /investments/tax (#1346): a taxable account with a sale, its lots,
 * and a Roth IRA left out (synthetic). */
export const taxSummaryOut = (over: Partial<Schemas["TaxSummaryOut"]> = {}): Schemas["TaxSummaryOut"] => ({
  year: 2026,
  years: [2026, 2025],
  as_of: "2026-11-20",
  accounts: [{ account_id: "a-1", name: "Index Brokerage", tax_treatment: "taxable" }],
  left_out: [{ account_id: "a-9", name: "Roth IRA", tax_treatment: "tax_free" }],
  sold: {
    gain: "250.0000", short_term_gain: "50.0000", long_term_gain: "200.0000", unknown_term_gain: "0",
    sales: 1, without_gain: 0, without_term: 0,
  },
  not_sold: { gain: "-80.0000", short_term_gain: "120.0000", long_term_gain: "-200.0000", lots: 3 },
  income: { total: "46.0000", dividends: "40.0000", interest: "6.0000", uncategorized_rows: 0 },
  losses: { gain: "-200.0000", short_term_gain: "0", long_term_gain: "-200.0000", lots: 1 },
  excluded: { not_in_lot: [], over_count: [], without_lots: 0, no_cost_lots: 0, no_price_lots: 0 },
  turning_long: [taxLotOut()],
  ...over,
});

export const taxLotOut = (over: Partial<Schemas["TaxLotOut"]> = {}): Schemas["TaxLotOut"] => ({
  lot_id: "lot-1",
  account_id: "a-1",
  account_name: "Index Brokerage",
  position_id: "p-1",
  symbol: "VTI",
  acquired_on: "2025-12-21",
  long_from: "2026-12-22",
  quantity: "1",
  cost_basis: "10.0000",
  value: "30.0000",
  gain: "20.0000",
  term: "short",
  ...over,
});

const termTotal = (over: Partial<Schemas["TaxTermTotalOut"]> = {}): Schemas["TaxTermTotalOut"] => ({
  rows: 0, quantity: "0", proceeds: "0", cost_basis: "0", realized_gain: "0", wash_sale_adjustment: "0",
  without_gain: 0, ...over,
});

export const taxSaleOut = (over: Partial<Schemas["TaxSaleOut"]> = {}): Schemas["TaxSaleOut"] => ({
  id: "d-1",
  disposition_id: "d-1",
  event_id: "e-1",
  capture_id: null,
  origin: "event",
  account_id: "a-1",
  account_name: "Index Brokerage",
  position_id: "p-1",
  symbol: "VTI",
  lot_id: "lot-a",
  quantity: "5",
  acquired_on: "2024-03-01",
  disposed_on: "2026-06-01",
  proceeds: "150.0000",
  cost_basis: "50.0000",
  realized_gain: "100.0000",
  term: "long",
  cost_source: "lot",
  wash_sale_adjustment: null,
  ...over,
});

export const taxSalesOut = (over: Partial<Schemas["TaxSalesOut"]> = {}): Schemas["TaxSalesOut"] => ({
  year: 2026,
  accounts: [{ account_id: "a-1", name: "Index Brokerage", tax_treatment: "taxable" }],
  left_out: [],
  sales: 1,
  totals: {
    short: termTotal({ rows: 1, quantity: "4", proceeds: "120.0000", cost_basis: "70.0000", realized_gain: "50.0000" }),
    long: termTotal({ rows: 1, quantity: "5", proceeds: "150.0000", cost_basis: "50.0000", realized_gain: "100.0000" }),
    unknown: termTotal(),
  },
  rows: [
    taxSaleOut(),
    taxSaleOut({ id: "d-2", disposition_id: "d-2", lot_id: "lot-b", quantity: "4", acquired_on: "2026-01-10",
      proceeds: "120.0000", cost_basis: "70.0000", realized_gain: "50.0000", term: "short" }),
  ],
  total: 2,
  next_cursor: null,
  feed_accounts: [],
  ...over,
});

export const taxHoldingOut = (over: Partial<Schemas["TaxHoldingOut"]> = {}): Schemas["TaxHoldingOut"] => ({
  account_id: "a-1",
  account_name: "Index Brokerage",
  position_id: "p-1",
  symbol: "VTI",
  name: "Total Market Index",
  quantity: "20",
  market_value: "600.0000",
  lot_count: 2,
  lots_cost_basis: "700.0000",
  lots_value: "600.0000",
  short_term_gain: "100.0000",
  long_term_gain: "-200.0000",
  not_in_lot: "0",
  over_count: "0",
  lots_without_gain: 0,
  ...over,
});

/** GET /investments/tax/unsold (#1346): what is not sold yet (synthetic). */
export const taxUnsoldOut = (over: Partial<Schemas["TaxUnsoldOut"]> = {}): Schemas["TaxUnsoldOut"] => ({
  view: "holding",
  as_of: "2026-11-20",
  accounts: [{ account_id: "a-1", name: "Index Brokerage", tax_treatment: "taxable" }],
  left_out: [],
  holdings: [taxHoldingOut()],
  lots: [],
  totals: { rows: 2, cost_basis: "700.0000", value: "600.0000", short_term_gain: "100.0000", long_term_gain: "-200.0000" },
  total: 1,
  next_cursor: null,
  excluded: { not_in_lot: [], over_count: [], without_lots: 0, no_cost_lots: 0, no_price_lots: 0 },
  ...over,
});

/** A signed-in browser session, with scopes overridden by permission tests. */
export const sessionOut = (over: Partial<Schemas["SessionOut"]> = {}): Schemas["SessionOut"] => ({
  user: {
    id: "u-1",
    email: "admin@example.test",
    display_name: null,
    role: "admin",
    has_password: true,
    has_oidc: false,
    created_at: "2026-01-05T12:00:00Z",
  },
  token_name: "session:password:admin@example.test",
  scopes: ["read", "write", "admin"],
  inert: false,
  purser_version: "2027.1.0",
  redacted_reads: false,
  role_access: true,
  ...over,
});

type TagOut = components["schemas"]["TagOut"];

/** A tag of the list, its id from its name. */
export const tagOut = (name: string, over: Partial<TagOut> = {}): TagOut => ({
  id: `id-${name.toLowerCase().replace(/\s+/g, "-")}`,
  name,
  color: "teal",
  description: null,
  count: 0,
  schedules: 0,
  rules: 0,
  ...over,
});

/** The tag as a transaction or a split line carries it. */
export const brief = ({ id, name, color }: TagOut): components["schemas"]["TagBrief"] => ({ id, name, color });
