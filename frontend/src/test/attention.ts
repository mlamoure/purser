/* Routes for everything Needs attention reads (#750): the summary, and the
 * item reads the page and the Dashboard preview share. The summary's kind
 * counts follow the open suggestions, and `GET /suggestions` pages them like
 * the server (by kind, offset and limit). Synthetic data only. */

import type { components } from "../api/schema";
import { mockApi, ok, type Route } from "./api";
import { attentionSummaryOut } from "./fixtures";

type Schemas = components["schemas"];

export const emptyReview: Schemas["ReviewSummary"] = {
  total: 0,
  uncategorized: 0,
  reconciliation_adjustments: 0,
  pending: 0,
  agent_pending: 0,
  oldest_date: null,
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

/** A late bill as GET /matching/unmatched lists it. */
export const lateBill = (n: number, over: Partial<Schemas["UnmatchedOut"]> = {}): Schemas["UnmatchedOut"] =>
  ({
    transaction_id: `t${n}`,
    account_id: "a1",
    account_name: "Example Card",
    amount: "-20.00",
    date: "2026-11-10",
    aging_days: n,
    late: n > 0,
    has_proposed_match: false,
    description: `Example Bill ${n}`,
    ...over,
  }) as Schemas["UnmatchedOut"];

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
  /** Counts of the types that hold no suggestions; late bills and
   * confirmed automatically default to the rows routed. */
  counts?: Record<string, number>;
  recent?: number;
  days?: number;
  extra?: Schemas["AttentionTypeOut"][];
  over?: Record<string, Route>;
} = {}) {
  const kinds: Record<string, number> = {};
  for (const s of open) kinds[s.kind] = (kinds[s.kind] ?? 0) + 1;
  const late = bills.filter((b) => b.late && !b.has_proposed_match).length;
  const summary = attentionSummaryOut({
    counts: {
      late_bills: late,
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
    "GET /matching/unmatched": ok(bills),
    "GET /matching/auto-confirmed": ok(auto),
    "GET /suggestions/attached-automatically": ok(attached),
    "GET /transactions/review-summary": ok(review),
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
    history_pending: false,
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
    {
      // Unavailable long enough for its account to go stale: wait.
      connection_id: "88888888-8888-4888-8888-888888888888",
      provider: "plaid",
      status: "active",
      last_sync_at: null,
      stale_days: 4,
      logins: [
        {
          ...login("Example Securities", null, null),
          issue: { code: "gen.unavailable", message: "The institution is unavailable through Plaid" },
          accounts: [
            {
              name: "Example Securities IRA",
              external_id: null,
              account: "assets.securities_ira",
              connected: true,
              closed: false,
              balance_date: "2026-05-01",
              days_since_balance: 30,
              stale: true,
              holdings: 0,
              transactions: 0,
              unvested: false,
              holdings_missing: true,
              reconciliation_affected: false,
              ambiguous: false,
              ignored: false,
            },
          ],
        },
      ],
    },
  ];
}
