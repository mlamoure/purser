/** The links the MCP needs_attention tool hands out (#719, decision 148)
 * resolve to their item: one test per link shape. The tool's own tests
 * (tests/test_attention.py) pin the shapes it emits. */
import { screen, waitFor } from "@testing-library/react";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { components } from "../api/schema";
import { apiMock, mockApi, ok } from "../test/api";
import { accountOut, balanceHistoryOut, transferPairSuggestion } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import AccountRegister from "../pages/AccountRegister";
import NeedsAttention from "./NeedsAttention";
import { reviewRedirect } from "./attentionLink";

type SuggestionOut = components["schemas"]["SuggestionOut"];
type TransactionOut = components["schemas"]["TransactionOut"];

const emptyReview = {
  total: 0,
  uncategorized: 0,
  reconciliation_adjustments: 0,
  pending: 0,
  agent_pending: 0,
  oldest_date: null,
  accounts: [],
};

/** The card's reads; the inbox pages like the server does. */
function cardReads(open: SuggestionOut[] = [], over: Record<string, unknown> = {}) {
  const kinds = ["match", "schedule", "transfer_link", "transfer_pair", "split", "trade_rule"];
  const counts = Object.fromEntries(kinds.map((k) => [k, open.filter((s) => s.kind === k).length]));
  mockApi({
    "GET /accounts": ok([]),
    "GET /suggestions/counts": ok({ total: open.length, ...counts }),
    "GET /suggestions": (init) => {
      const query = init.params?.query ?? {};
      const offset = Number(query.offset ?? 0);
      const limit = Number(query.limit ?? 25);
      return ok(open.filter((s) => s.kind === query.kind).slice(offset, offset + limit));
    },
    "GET /matching/unmatched": ok([]),
    "GET /matching/auto-confirmed": ok([]),
    "GET /transactions/review-summary": ok(emptyReview),
    ...over,
  });
}

const schedule = (n: number): SuggestionOut =>
  transferPairSuggestion({
    id: `sched-${n}`,
    kind: "schedule",
    headline: `Bill ${n}: monthly -10.00 on Checking`,
    draft: { name: `Bill ${n}`, account: "assets.checking", amount: "-10.00", rrule: "FREQ=MONTHLY", dtstart: "2026-10-01" },
  });

const scrolled = vi.fn();
beforeEach(() => {
  scrolled.mockClear();
  Element.prototype.scrollIntoView = scrolled;
});
afterEach(() => {
  delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
});

/** The elements scrollIntoView was called on. */
const scrolledTo = () => scrolled.mock.contexts as Element[];

describe("needs_attention links", () => {
  it("/?attention=<kind>&card=<id> expands the group and scrolls to the card", async () => {
    const pair = transferPairSuggestion({ id: "pair-1" });
    cardReads([pair]);
    renderWithProviders(<NeedsAttention />, { route: "/?attention=transfer_pair&card=pair-1" });
    const group = await screen.findByRole("button", { name: /Possible transfers/ });
    expect(group).toHaveAttribute("aria-expanded", "true");
    expect(await screen.findByRole("button", { name: "Link as transfer" })).toBeInTheDocument();
    const card = document.getElementById("attention-card-pair-1");
    expect(card).not.toBeNull();
    await waitFor(() => expect(scrolledTo()).toContain(card));
  });

  it("loads further pages until a linked card beyond the first is shown", async () => {
    cardReads(Array.from({ length: 25 }, (_, n) => schedule(n)));
    renderWithProviders(<NeedsAttention />, { route: "/?attention=schedule&card=sched-22" });
    expect(await screen.findByText(/Bill 22: monthly/)).toBeInTheDocument();
    await waitFor(() => expect(scrolledTo()).toContain(document.getElementById("attention-card-sched-22")));
    const offsets = apiMock.GET.mock.calls
      .filter(([path]) => path === "/suggestions")
      .map(([, init]) => (init as { params: { query: { offset: number } } }).params.query.offset);
    expect(offsets).toEqual([0, 10, 20]);
  });

  it("/?attention=late_bills&card=<id> scrolls to the late bill", async () => {
    cardReads([], {
      "GET /matching/unmatched": ok([
        { transaction_id: "t1", account_id: "a1", account_name: "Checking", amount: "-20", date: "2026-10-01", aging_days: 2, has_proposed_match: false, description: "Example utility" },
        { transaction_id: "t2", account_id: "a1", account_name: "Checking", amount: "-30", date: "2026-10-02", aging_days: 1, has_proposed_match: false, description: "Example water" },
      ]),
    });
    renderWithProviders(<NeedsAttention />, { route: "/?attention=late_bills&card=t2" });
    expect(await screen.findByText("Example water")).toBeInTheDocument();
    const row = document.getElementById("attention-card-t2");
    await waitFor(() => expect(scrolledTo()).toEqual([row]));
  });

  it("/?attention=auto_confirmed&card=<id> opens Confirmed automatically at the row", async () => {
    cardReads([], {
      "GET /matching/auto-confirmed": ok([
        {
          match_id: "m1",
          schedule_id: "s1",
          label: "Example Power",
          account_id: "a1",
          account_name: "Checking",
          expected_date: "2026-10-01",
          expected_amount: "-50.00",
          posted_date: "2026-10-02",
          posted_amount: "-51.00",
          posted_description: null,
          variance: "-1.00",
          rule: "within",
          decided_at: "2026-10-02T12:00:00Z",
        },
      ]),
    });
    renderWithProviders(<NeedsAttention />, { route: "/?attention=auto_confirmed&card=m1" });
    const summary = await screen.findByText(/Confirmed automatically/);
    expect(summary.closest("details")).toHaveAttribute("open");
    await waitFor(() => expect(scrolledTo()).toEqual([document.getElementById("attention-card-m1")]));
  });

  it("/?attention=review opens Transactions that need review", async () => {
    cardReads([], {
      "GET /transactions/review-summary": ok({
        ...emptyReview,
        total: 1,
        uncategorized: 1,
        accounts: [{ account_id: "a1", path: "assets.checking", name: "Checking", total: 1, uncategorized: 1, reconciliation_adjustments: 0, pending: 0, agent_pending: 0 }],
      }),
    });
    renderWithProviders(<NeedsAttention />, { route: "/?attention=review" });
    const summary = await screen.findByText(/Transactions that need review/);
    expect(summary.closest("details")).toHaveAttribute("open");
    expect(screen.getByRole("link", { name: "1 to review" })).toHaveAttribute(
      "href",
      "/accounts/a1?needs_review=true",
    );
  });

  it("without a link nothing is expanded or scrolled", async () => {
    cardReads([transferPairSuggestion({ id: "pair-1" })]);
    renderWithProviders(<NeedsAttention />);
    const group = await screen.findByRole("button", { name: /Possible transfers/ });
    expect(group).toHaveAttribute("aria-expanded", "false");
    expect(scrolled).not.toHaveBeenCalled();
  });

  it("reviewRedirect forwards review links only", () => {
    const at = (q: string) => reviewRedirect(new URLSearchParams(q));
    expect(at("attention=review&account=a1&transaction=t1")).toBe(
      "/accounts/a1?needs_review=true&transaction=t1",
    );
    expect(at("attention=review&account=a1")).toBe("/accounts/a1?needs_review=true");
    expect(at("attention=review&account=a1&status=pending")).toBe("/accounts/a1?status=pending");
    expect(at("attention=review")).toBeNull();
    expect(at("attention=late_bills&account=a1")).toBeNull();
  });

  it("/?attention=review&account=<id>&transaction=<id> opens the register on the row", async () => {
    const row: TransactionOut = {
      id: "tx-9",
      date: "2026-11-05",
      payee: "Example Payee",
      description: "EXAMPLE ROW",
      status: "posted",
      origin: "import",
      amount: "-12.0000",
      account_path: "assets.checking",
      category_path: "expenses.uncategorized",
      transfer_account_path: null,
      is_transfer: false,
      has_linked_originals: false,
      needs_review: true,
      review_reason: "uncategorized",
      schedule_id: null,
      schedule_pinned: false,
      split_lines: 0,
      securities_trade: false,
      securities_trade_locked: false,
      balance_adjustment: false,
      value_change: false,
      money_put_in: false,
      starting_balance: false,
      created_at: "2026-11-05T12:00:00Z",
    };
    mockApi({
      "GET /categories": ok([]),
      "GET /accounts": ok([]),
      "GET /accounts/{account_id}": ok(accountOut({ id: "a1" })),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /transactions": ok({ items: [row], total: 1, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
    });
    renderWithProviders(
      <Routes>
        <Route path="/" element={<NeedsAttention />} />
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/?attention=review&account=a1&transaction=tx-9" },
    );
    expect(await screen.findByText("EXAMPLE ROW")).toBeInTheDocument();
    const query = apiMock.GET.mock.calls.find(([path]) => path === "/transactions")?.[1] as {
      params: { query: Record<string, unknown> };
    };
    expect(query.params.query).toMatchObject({ account: "a1", needs_review: true });
    await waitFor(() => expect(scrolledTo()).toContain(document.getElementById("transaction-tx-9")));
  });
});
