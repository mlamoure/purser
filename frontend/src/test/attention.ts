/* Routes for everything Needs attention reads (#750): the summary, and the
 * item reads the page and the Dashboard preview share. The summary's kind
 * counts follow the open suggestions, and `GET /suggestions` pages them like
 * the server (by kind, offset and limit). Synthetic data only. */

import type { components } from "../api/schema";
import { fail, mockApi, ok, type Route } from "./api";
import { attentionSummaryOut } from "./fixtures";

type Schemas = components["schemas"];

export const emptyReview: Schemas["ReviewSummary"] = {
  total: 0,
  uncategorized: 0,
  reconciliation_adjustments: 0,
  pending: 0,
  agent_pending: 0,
  oldest_date: null,
  uncategorized_other: {
    count: 0,
    oldest_date: null,
    newest_date: null,
    q: "category:uncategorized -is:needs-review status:pending,posted",
  },
  accounts: [],
};

/** One account's review counts. */
export const reviewAccount = (
  over: Partial<Schemas["ReviewAccountSummary"]> = {},
): Schemas["ReviewAccountSummary"] => ({
  account_id: "a1",
  path: "assets.checking",
  name: "Checking",
  total: 0,
  uncategorized: 0,
  reconciliation_adjustments: 0,
  pending: 0,
  agent_pending: 0,
  ...over,
});

/** A late bill as GET /matching/unmatched lists it: a payment planned on
 * an account with a bank feed, with no series behind it. `attention` is the
 * server's word for where it is listed (#1188): a late bill while it is
 * late and no proposal holds it. */
export const lateBill = (n: number, over: Partial<Schemas["UnmatchedOut"]> = {}): Schemas["UnmatchedOut"] => {
  const late = over.late ?? n > 0;
  return {
    transaction_id: `t${n}`,
    account_id: "a1",
    account_name: "Example Card",
    amount: "-20.00",
    date: "2026-11-10",
    aging_days: n,
    late,
    has_proposed_match: false,
    description: `Example Bill ${n}`,
    payee: null,
    hand_entry: false,
    pending: false,
    attention: late && !over.has_proposed_match ? "late_bill" : null,
    flow: "payment",
    connected: true,
    one_time: !over.schedule_id,
    remind_on: null,
    ...over,
  };
};

/** An unmatched entry (#1188): a hand entry recorded after the fact that no
 * bank transaction has matched, as GET /matching/unmatched lists it. */
export const unmatchedEntry = (n: number, over: Partial<Schemas["UnmatchedOut"]> = {}): Schemas["UnmatchedOut"] =>
  lateBill(n, {
    transaction_id: `e${n}`,
    account_name: "Checking",
    description: `Example Entry ${n}`,
    hand_entry: true,
    attention: "unmatched_entry",
    aging_days: 8 + n,
    ...over,
  });

/** GET /expected/{id} for a row of the unmatched report (#1188): open, on
 * ledger day 2026-11-17 unless `over` says otherwise. */
export const expectedOut = (
  bill: Schemas["UnmatchedOut"],
  over: Partial<Schemas["ExpectedOut"]> = {},
): Schemas["ExpectedOut"] => ({
  transaction_id: bill.transaction_id,
  open: true,
  can_match: over.open ?? true,
  status: "expected",
  account_id: bill.account_id ?? null,
  account_name: bill.account_name ?? null,
  currency: "USD",
  counterparty_name: null,
  payee: bill.payee ?? null,
  description: bill.description ?? null,
  date: bill.date,
  amount: bill.amount ?? null,
  flow: bill.flow ?? "payment",
  connected: bill.connected ?? true,
  schedule_id: bill.schedule_id ?? null,
  one_time: bill.one_time ?? true,
  recurring: !!bill.schedule_id && !bill.one_time,
  next_date: null,
  hand_entry: bill.hand_entry ?? false,
  late: bill.late ?? true,
  attention: bill.attention ?? null,
  remind_on: null,
  ledger_today: "2026-11-17",
  resolution: null,
  ...over,
});

/** A bank transaction GET /expected/{id}/candidates offers. */
export const candidateOut = (n: number, over: Partial<Schemas["CandidateOut"]> = {}): Schemas["CandidateOut"] => ({
  transaction_id: `bank-${n}`,
  account_id: "a1",
  account_name: "Example Card",
  date: "2026-11-12",
  amount: "-20.00",
  payee: `EXAMPLE BILL PMT ${n}`,
  description: null,
  status: "posted",
  days_apart: 2,
  amount_difference: "0.00",
  in_automatic_window: true,
  ...over,
});

/** GET /expected/{id}/candidates: the automatic window (3 days) unless
 * `over` says otherwise. */
export const candidatesOut = (
  rows: Schemas["CandidateOut"][],
  over: Partial<Schemas["CandidatesOut"]> = {},
): Schemas["CandidatesOut"] => ({
  transaction_id: "t1",
  days: 3,
  automatic_days: 3,
  wider_days: 30,
  rows,
  truncated: false,
  ...over,
});

/** The 409 of an /expected/{id}/... call on a row that is no longer open:
 * what settled it, without payee or amount (GET /expected/{id} has them). */
export const settledReply = (resolution: Schemas["ResolutionOut"]) =>
  fail(409, {
    code: "expected_settled",
    message: "expected transaction is no longer open; nothing was changed",
    resolution,
  });

export function routeAttention({
  open = [],
  bills = [],
  review = emptyReview,
  auto = [],
  attached = [],
  counts = {},
  recent,
  days,
  extra,
  over = {},
}: {
  open?: Schemas["SuggestionOut"][];
  bills?: Schemas["UnmatchedOut"][];
  review?: Schemas["ReviewSummary"];
  auto?: Schemas["RuleConfirmedOut"][];
  /** Bank rows attached to a split line automatically (#627). */
  attached?: Schemas["AttachedAutomaticallyOut"][];
  /** Counts of the types that hold no suggestions; late bills, unmatched
   * entries and confirmed automatically default to the rows routed. */
  counts?: Record<string, number>;
  recent?: number;
  days?: number;
  extra?: Schemas["AttentionTypeOut"][];
  over?: Record<string, Route>;
} = {}) {
  const kinds: Record<string, number> = {};
  for (const s of open) kinds[s.kind] = (kinds[s.kind] ?? 0) + 1;
  const late = bills.filter((b) => b.attention === "late_bill").length;
  const summary = attentionSummaryOut({
    counts: {
      late_bills: late,
      unmatched_entries: bills.filter((b) => b.attention === "unmatched_entry").length,
      confirmed_automatically: auto.length + attached.length,
      ...counts,
    },
    kinds,
    recent,
    days,
    extra,
  });
  mockApi({
    "GET /attention/summary": ok(summary),
    "GET /accounts": ok([]),
    "GET /suggestions": (init) => {
      const query = init.params?.query ?? {};
      const offset = Number(query.offset ?? 0);
      const limit = Number(query.limit ?? 25);
      return ok(open.filter((s) => s.kind === query.kind).slice(offset, offset + limit));
    },
    "GET /suggestions/{suggestion_id}": (init) => {
      const id = init.params?.path?.suggestion_id;
      const found = open.find((s) => s.id === id);
      return found ? ok({ ...found, evidence: null }) : { error: { detail: "not found" }, status: 404 };
    },
    "GET /matching/proposed": ok([]),
    "GET /matching/unmatched": ok(bills),
    "GET /matching/auto-confirmed": ok(auto),
    "GET /suggestions/attached-automatically": ok(attached),
    "GET /transactions/review-summary": ok(review),
    "GET /transactions/review-batch": ok({ total: 0, rows: [], remaining: 0 }),
    "GET /clock": ok({ ledger_today: "2026-11-17", timezone: "UTC" }),
    ...over,
  });
  return summary;
}

/** The query of each GET /suggestions call so far, in order. */
export function suggestionCalls(get: { mock: { calls: unknown[][] } }) {
  return get.mock.calls
    .filter(([path]) => path === "/suggestions")
    .map(([, init]) => (init as { params: { query: Record<string, unknown> } }).params.query);
}

/** GET /connections/inventory with bank logins that need the person (#688):
 * a Plaid link to repair, one Plaid no longer has, a SimpleFIN sign-in, and
 * a healthy login that needs nothing. */
export function bankLoginsInventory(): Schemas["InventoryConnectionOut"][] {
  const login = (
    institution: string,
    action: Schemas["InventoryLoginOut"]["action"],
    message: string | null,
  ): Schemas["InventoryLoginOut"] => ({
    institution,
    conn_id: `conn-${institution}`,
    issue: message ? { code: "con.auth", message } : null,
    action,
    other_accounts: 0,
    accounts: [],
  });
  return [
    {
      connection_id: "55555555-5555-4555-8555-555555555555",
      provider: "simplefin",
      status: "warning",
      last_sync_at: null,
      stale_days: 4,
      logins: [
        login("Example Bank", "simplefin_bridge", "Sign in to Example Bank again"),
        login("Example Credit Union", null, null),
      ],
    },
    {
      connection_id: "66666666-6666-4666-8666-666666666666",
      provider: "plaid",
      status: "warning",
      last_sync_at: null,
      stale_days: 4,
      logins: [login("Example Brokerage", "repair", "The brokerage asks you to sign in again")],
    },
    {
      connection_id: "77777777-7777-4777-8777-777777777777",
      provider: "plaid",
      status: "warning",
      last_sync_at: null,
      stale_days: 4,
      logins: [login("Example Investments", "link_again", "Plaid removed this link")],
    },
  ];
}
