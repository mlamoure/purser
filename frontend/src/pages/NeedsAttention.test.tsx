/** The Needs attention page (#750, decision 154): chips by type, hidden when
 * empty, the type and card a link selects, merged kinds, the three review
 * types, both uncategorized numbers, the account filter and the order. */
import { screen, waitFor, within } from "@testing-library/react";
import { useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { components } from "../api/schema";
import { apiMock, fail, mockApi, ok } from "../test/api";
import {
  accountOut,
  attentionSummaryOut,
  matchSuggestion,
  mergeOut,
  splitEntriesOut,
  combinationOut,
  splitSuggestion,
  transferLinkSuggestion,
  splitBackingSuggestion,
  transferPairSuggestion,
  ruleOut,
  portfolioAccountOut,
  portfolioOut,
} from "../test/fixtures";
import {
  bankLoginsInventory,
  emptyReview,
  lateBill,
  reviewAccount,
  routeAttention,
  suggestionCalls,
} from "../test/attention";
import { renderWithProviders } from "../test/render";
import NeedsAttentionPage from "./NeedsAttention";

type SuggestionOut = components["schemas"]["SuggestionOut"];

const schedule = (n: number): SuggestionOut =>
  transferPairSuggestion({
    id: `sched-${n}`,
    kind: "schedule",
    headline: `Bill ${n}: monthly -10.00 on Checking`,
    draft: { name: `Bill ${n}`, account: "assets.checking", amount: "-10.00", rrule: "FREQ=MONTHLY", dtstart: "2026-10-01" },
  });
const tradeRule = (): SuggestionOut =>
  transferLinkSuggestion({
    id: "s-trade",
    kind: "trade_rule",
    source: "mark",
    headline: "Mark buy rows like the one you marked on Example Brokerage",
    draft: {
      version: 1,
      account: "assets.broker",
      account_id: "acct-b",
      match_field: "payee_or_description",
      match_mode: "prefix",
      match_text: "Example Buy",
      direction: "debit",
    },
  });

function Where() {
  const { pathname, search } = useLocation();
  return <output data-testid="where">{pathname + search}</output>;
}

const page = (route = "/needs-attention") =>
  renderWithProviders(
    <>
      <NeedsAttentionPage />
      <Where />
    </>,
    { route },
  );
const chips = () => screen.getByRole("group", { name: "Filter by type" });
const chipNames = () => within(chips()).getAllByRole("button").map((b) => b.textContent);
const sections = () => screen.getAllByRole("region").map((r) => r.getAttribute("aria-label"));

/** A world with something in most types. */
function busyWorld() {
  return routeAttention({
    bills: [lateBill(1), lateBill(2)],
    open: [matchSuggestion(), transferPairSuggestion(), schedule(1), splitSuggestion()],
    counts: { uncategorized: 371, reconciliation_adjustments: 1 },
    recent: 25,
    review: {
      ...emptyReview,
      accounts: [
        reviewAccount({ name: "Example Card", uncategorized: 300, reconciliation_adjustments: 1, total: 301 }),
        reviewAccount({ account_id: "a2", name: "Rewards Card", uncategorized: 71, total: 71 }),
      ],
    },
    over: { "GET /categories": ok([]) },
  });
}

describe("Needs attention page — chips", () => {
  it("offers All and one chip per type with something in it, quieter levels last", async () => {
    busyWorld();
    page();
    await screen.findByRole("group", { name: "Filter by type" });
    expect(chipNames()).toEqual([
      "All 30",
      "Problems: Late bills 2",
      "Problems: Reconciliation adjustments 1",
      "Confirm matches 1",
      "Possible transfers 1",
      // What it adds to the counted total, as the Dashboard's tab shows.
      "Uncategorized transactions 25",
      "Recommended scheduled transactions 1",
      "Category rules 1",
    ]);
    // Empty types have no chip: nothing confirmed automatically.
    expect(within(chips()).queryByRole("button", { name: /Confirmed automatically/ })).not.toBeInTheDocument();
    // The quieter chips are their own row, named by their level's title.
    const row = within(chips()).getByRole("group", { name: "Recommendations" });
    expect(within(row).getAllByRole("button").map((b) => b.textContent)).toEqual([
      "Recommended scheduled transactions 1",
      "Category rules 1",
    ]);
    expect(within(chips()).queryByRole("group", { name: "Done for you" })).not.toBeInTheDocument();
    // A real toggle: the selected chip says so; its count is in its name.
    expect(within(chips()).getByRole("button", { name: "All 30" })).toHaveAttribute("aria-pressed", "true");
    expect(within(chips()).getByRole("button", { name: "Problems: Late bills 2" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    // All shows every type with something in it, in order.
    await waitFor(() =>
      expect(sections()).toEqual([
        "Late bills",
        "Reconciliation adjustments",
        "Confirm matches",
        "Possible transfers",
        "Uncategorized transactions",
        "Recommended scheduled transactions",
        "Category rules",
      ]),
    );
  });

  it("filters to one type with a chip, in the URL, and back to All", async () => {
    busyWorld();
    const { user } = page();
    await user.click(await within(await screen.findByRole("group", { name: "Filter by type" })).findByRole("button", { name: /^Possible transfers/ }));
    expect(screen.getByTestId("where").textContent).toBe("/needs-attention?type=possible_transfers");
    expect(within(chips()).getByRole("button", { name: /^Possible transfers/ })).toHaveAttribute("aria-pressed", "true");
    expect(sections()).toEqual(["Possible transfers"]);
    expect(await screen.findByRole("button", { name: "Link as transfer…" })).toBeInTheDocument();
    await user.click(within(chips()).getByRole("button", { name: /^All/ }));
    expect(screen.getByTestId("where").textContent).toBe("/needs-attention");
    expect(sections()).toHaveLength(7);
  });

  it("puts the chips in rows by level, each label first and in sentence case (#770)", async () => {
    routeAttention({
      bills: [lateBill(1)],
      open: [schedule(1), splitSuggestion()],
      auto: [
        {
          match_id: "m1", schedule_id: "s1", label: "Example Power", account_id: "a1",
          account_name: "Checking", expected_date: "2026-10-01", expected_amount: "-50.00",
          posted_date: "2026-10-02", posted_amount: "-51.00", posted_description: null,
          variance: "-1.00", rule: "within", decided_at: "2026-10-02T12:00:00Z",
        },
      ],
      over: { "GET /categories": ok([]) },
    });
    page();
    const recommendations = await within(await screen.findByRole("group", { name: "Filter by type" })).findByRole("group", {
      name: "Recommendations",
    });
    const done = within(chips()).getByRole("group", { name: "Done for you" });
    // The first row holds All and the problems and decisions, no label.
    const first = within(chips()).getByRole("button", { name: /^All/ }).parentElement!;
    expect(within(first).getAllByRole("button").map((b) => b.textContent)).toEqual(["All 1", "Problems: Late bills 1"]);
    // Each quieter row: its label, then its chips, in one row element.
    for (const [row, label, names] of [
      [recommendations, "Recommendations", ["Recommended scheduled transactions 1", "Category rules 1"]],
      [done, "Done for you", ["Confirmed automatically 1"]],
    ] as const) {
      const wrapper = row.parentElement!;
      const title = wrapper.firstElementChild!;
      expect(title).toHaveTextContent(label);
      expect(title.className).not.toMatch(/uppercase/);
      expect(title.nextElementSibling).toBe(row);
      expect(within(row).getAllByRole("button").map((b) => b.textContent)).toEqual(names);
    }
    // The section labels read in sentence case too.
    const sectionLabel = screen.getAllByText("Recommendations").find((el) => !chips().contains(el))!;
    expect(sectionLabel.className).not.toMatch(/uppercase/);
  });

  it("gives uncategorized no number when none of its rows count, like the tab", async () => {
    routeAttention({ counts: { uncategorized: 4 }, recent: 0 });
    page();
    await screen.findByRole("group", { name: "Filter by type" });
    expect(chipNames()).toEqual(["All 0", "Uncategorized transactions"]);
    // The section keeps both numbers.
    expect(await screen.findByText(/in the last 90 days/)).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Uncategorized transactions" })).toHaveTextContent(
      "0 in the last 90 days · 4 in all",
    );
  });

  it("shows no number on an empty selected chip, at any level", async () => {
    routeAttention({ open: [matchSuggestion()], over: { "GET /categories": ok([]) } });
    page("/needs-attention?type=category_rules");
    await screen.findByRole("group", { name: "Filter by type" });
    await waitFor(() => expect(chipNames()).toContain("Category rules"));
    expect(within(chips()).getByRole("button", { name: "Category rules" })).toHaveAttribute("aria-pressed", "true");
  });

  it("has no Open all and no bare Show", async () => {
    busyWorld();
    page();
    await screen.findByRole("group", { name: "Filter by type" });
    expect(screen.queryByRole("link", { name: /^(Open all|Show)/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^(Open all|Show)$/ })).not.toBeInTheDocument();
  });

  it("is all clear when nothing counts", async () => {
    routeAttention({ open: [schedule(1)] });
    page();
    expect(await screen.findByText("All clear.")).toBeInTheDocument();
    expect(chipNames()).toEqual(["All 0", "Recommended scheduled transactions 1"]);
  });
});

describe("Needs attention page — types", () => {
  const scrolled = vi.fn();
  beforeEach(() => {
    scrolled.mockClear();
    Element.prototype.scrollIntoView = scrolled;
  });
  afterEach(() => {
    delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
  });

  it("shows a merged type's cards kind by kind, in the summary's order", async () => {
    routeAttention({
      open: [tradeRule(), splitSuggestion()],
      over: { "GET /categories": ok([]), "GET /accounts": ok([accountOut({ id: "acct-b", name: "Example Brokerage", path: "assets.broker", type: "brokerage" })]) },
    });
    page("/needs-attention?type=category_rules");
    const section = await screen.findByRole("region", { name: "Category rules" });
    expect(await within(section).findByRole("button", { name: "Split like this" })).toBeInTheDocument();
    expect(await within(section).findAllByRole("button", { name: "Create draft rule" })).toHaveLength(1);
    expect(suggestionCalls(apiMock.GET).map((q) => q.kind)).toEqual(["split", "trade_rule"]);
    // Cards stand in kind order on the page.
    const ids = [...section.querySelectorAll("[id^=attention-card-]")].map((e) => e.id);
    expect(ids).toEqual(["attention-card-s-5", "attention-card-s-trade"]);
    expect(within(section).getByText(/^Ways to file incoming transactions like ones you filed before\./)).toBeInTheDocument();
  });

  it("opens an old key's type, loads pages until the card shows and scrolls to it", async () => {
    routeAttention({ open: Array.from({ length: 25 }, (_, n) => schedule(n)) });
    page("/needs-attention?type=schedule&card=sched-22");
    expect(await screen.findByText(/Bill 22: monthly/)).toBeInTheDocument();
    await waitFor(() => expect(scrolled.mock.contexts).toContain(document.getElementById("attention-card-sched-22")));
    expect(suggestionCalls(apiMock.GET).map((q) => q.offset)).toEqual([0, 10, 20]);
    // The URL names the type by its own key.
    await waitFor(() =>
      expect(screen.getByTestId("where").textContent).toBe(
        "/needs-attention?type=recommended_schedules&card=sched-22",
      ),
    );
  });

  it("splits review into two types, each linking its accounts' registers", async () => {
    routeAttention({
      counts: { uncategorized: 371, reconciliation_adjustments: 2 },
      recent: 25,
      review: {
        ...emptyReview,
        accounts: [
          reviewAccount({ name: "Example Card", uncategorized: 300, reconciliation_adjustments: 2, total: 302 }),
          // Its pending rows from an API token are no type of their own (#1186).
          reviewAccount({ account_id: "a2", name: "Rewards Card", uncategorized: 71, total: 71, pending: 3, agent_pending: 3 }),
        ],
      },
    });
    page();
    const uncategorized = await screen.findByRole("region", { name: "Uncategorized transactions" });
    expect(uncategorized).toHaveTextContent("25 in the last 90 days · 371 in all");
    // Each account's count of that type, in words, and a register link that
    // promises no number (the register shows every row that needs review).
    const rows = () => within(uncategorized).getAllByRole("listitem").map((li) => li.textContent);
    expect(rows()).toEqual([
      "Example Card · 300 with no categoryOpen in register",
      "Rewards Card · 71 with no categoryOpen in register",
    ]);
    expect(within(uncategorized).getByRole("link", { name: "Open in register: Example Card" })).toHaveAttribute(
      "href",
      "/accounts/a1?needs_review=true",
    );
    const adjustments = screen.getByRole("region", { name: "Reconciliation adjustments" });
    expect(within(adjustments).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
      "Example Card · 2 reconciliation adjustmentsOpen in register",
    ]);
    expect(screen.queryByRole("region", { name: /proposal/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/proposal/i)).not.toBeInTheDocument();
    // The chip shows what counts, as the Dashboard's tab does (#770); the
    // section keeps both numbers.
    expect(within(chips()).getByRole("button", { name: "Uncategorized transactions 25" })).toBeInTheDocument();
    expect(within(chips()).getByRole("button", { name: "All 27" })).toBeInTheDocument();
  });

  it("shows other uncategorized transactions as one recommendation with a link to them (#796)", async () => {
    routeAttention({
      counts: { uncategorized_other: 1 },
      review: {
        ...emptyReview,
        uncategorized_other: {
          count: 3733,
          oldest_date: "2019-01-02",
          newest_date: "2025-12-30",
          q: "category:uncategorized -is:needs-review status:pending,posted",
        },
      },
    });
    page("/needs-attention?type=uncategorized_other");
    const other = await screen.findByRole("region", { name: "Other uncategorized transactions" });
    expect(await within(other).findByText(/3733/)).toBeInTheDocument();
    expect(other).toHaveTextContent("3733 transactions, Jan 2, 2019 to Dec 30, 2025");
    expect(within(other).getByRole("link", { name: "Show them" })).toHaveAttribute(
      "href",
      "/transactions?q=category%3Auncategorized+-is%3Aneeds-review+status%3Apending%2Cposted",
    );
  });

  it("snoozes other uncategorized transactions or hides them for good, and undoes it (#796)", async () => {
    let answer = { kind: "uncategorized_other", hidden: true, until: "2026-12-31" as string | null };
    routeAttention({
      counts: { uncategorized_other: 1 },
      review: {
        ...emptyReview,
        uncategorized_other: {
          count: 12,
          oldest_date: "2019-01-02",
          newest_date: "2025-12-30",
          q: "category:uncategorized -is:needs-review status:pending,posted",
        },
      },
      over: { "POST /attention/dismiss": () => ok(answer) },
    });
    const { user } = page("/needs-attention?type=uncategorized_other");
    const other = await screen.findByRole("region", { name: "Other uncategorized transactions" });
    await user.click(await within(other).findByRole("button", { name: "Snooze 30d" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/attention/dismiss", {
      body: { kind: "uncategorized_other", decision: "snooze" },
    });
    // The answer is said, and the buttons give way to Undo.
    expect(await within(other).findByRole("status")).toHaveTextContent("Snoozed until Dec 31, 2026.");
    expect(within(other).queryByRole("button", { name: "Don't show this again" })).toBeNull();
    answer = { kind: "uncategorized_other", hidden: false, until: null };
    await user.click(within(other).getByRole("button", { name: "Undo" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/attention/dismiss", {
      body: { kind: "uncategorized_other", decision: "restore" },
    });
    answer = { kind: "uncategorized_other", hidden: true, until: null };
    await user.click(await within(other).findByRole("button", { name: "Don't show this again" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/attention/dismiss", {
      body: { kind: "uncategorized_other", decision: "never" },
    });
    expect(await within(other).findByRole("status")).toHaveTextContent("Hidden. It won't show here again.");
    expect(within(other).getByRole("button", { name: "Undo" })).toBeInTheDocument();
  });

  it("lists what was confirmed automatically, with Send to review", async () => {
    routeAttention({
      auto: [
        {
          match_id: "mt-1", schedule_id: "sch-1", label: "Example Power", account_id: "a1",
          account_name: "Checking", expected_date: "2026-11-10", expected_amount: "-120.00",
          posted_date: "2026-11-11", posted_amount: "-131.40", posted_description: "EXAMPLE POWER",
          variance: "-11.40", rule: "any", decided_at: "2026-11-11T08:00:00Z",
        },
      ],
      over: { "POST /matching/{match_id}/review": ok({ match_id: "mt-2", suggestion_id: "s-9" }) },
    });
    const { user } = page("/needs-attention?type=confirmed_automatically");
    const section = await screen.findByRole("region", { name: "Confirmed automatically" });
    expect(await within(section).findByText("Example Power")).toBeInTheDocument();
    expect(within(section).getByRole("listitem")).toHaveTextContent("Checking · -$131.40 on Nov 11, 2026 · $11.40 more (10%) · 1 day late");
    await user.click(within(section).getByRole("button", { name: "Send to review" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/matching/{match_id}/review", { params: { path: { match_id: "mt-1" } } });
  });

  it("lists a row attached to a split line beside them, newest first, with Undo (#627)", async () => {
    routeAttention({
      auto: [
        {
          match_id: "mt-1", schedule_id: "sch-1", label: "Example Power", account_id: "a1",
          account_name: "Checking", expected_date: "2026-11-10", expected_amount: "-120.00",
          posted_date: "2026-11-11", posted_amount: "-131.40", posted_description: "EXAMPLE POWER",
          variance: "-11.40", rule: "any", decided_at: "2026-11-11T08:00:00Z",
        },
      ],
      attached: [
        {
          suggestion_id: "s-auto", split_transaction_id: "tx-split", label: "EXAMPLE PAYROLL",
          account_id: "a5", account_name: "Example 401(k)", line_target: "[assets.retirement]",
          split_date: "2026-11-24", posted_date: "2026-11-26", posted_amount: "600.00", rows: 1,
          decided_at: "2026-11-26T09:00:00Z",
        },
      ],
      over: { "POST /suggestions/{suggestion_id}/undo": ok(splitBackingSuggestion({ status: "rejected" })) },
    });
    const { user } = page("/needs-attention?type=confirmed_automatically");
    const section = await screen.findByRole("region", { name: "Confirmed automatically" });
    const items = await within(section).findAllByRole("listitem");
    expect(items[0]).toHaveTextContent("EXAMPLE PAYROLL");
    expect(items[0]).toHaveTextContent(
      "Example 401(k) · $600.00 on Nov 26, 2026 · attached to the split of Nov 24, 2026",
    );
    expect(items[1]).toHaveTextContent("Example Power");
    await user.click(within(items[0]).getByRole("button", { name: "Undo" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/undo", {
      params: { path: { suggestion_id: "s-auto" } },
    });
  });

  it("compares competing bank transactions and confirms and undoes a swapped pairing together", async () => {
    const draft = { ...matchSuggestion().draft, reason: "ambiguous" };
    const expense = matchSuggestion({
      id: "m-expense",
      draft: { ...draft, label: "Northwind", note: "Expenses", expected_id: "e-expense", expected_amount: "810.00",
        posted_id: "b-payroll", posted_description: "PAYROLL", posted_amount: "2398.00" },
    });
    const pay = matchSuggestion({
      id: "m-pay",
      draft: { ...draft, label: "Northwind", note: "Paycheck", expected_id: "e-pay", expected_amount: "2400.00",
        posted_id: "b-expense", posted_description: "PAYMENTS", posted_amount: "840.00" },
    });
    let confirmed = false;
    let returned = false;
    routeAttention({
      open: [expense, pay],
      over: {
        "GET /attention/summary": () => ok(attentionSummaryOut({ kinds: { match: confirmed ? 0 : 2 } })),
        "GET /suggestions": () => ok(confirmed ? [] : returned
          ? [
            { ...expense, id: "returned-expense", draft: { ...expense.draft, reason: "returned", posted_id: "b-expense" } },
            { ...pay, id: "returned-pay", draft: { ...pay.draft, reason: "returned", posted_id: "b-payroll" } },
          ]
          : [expense, pay]),
        "GET /matching/competing-proposal/{suggestion_id}": ({ params }) =>
          params?.path?.suggestion_id === expense.id
            ? ok({ suggestion_id: pay.id, match_id: "match-pay", source_match_id: "match-expense", draft: pay.draft })
            : ok({ suggestion_id: expense.id, match_id: "match-expense", source_match_id: "match-pay", draft: expense.draft }),
        "POST /matching/confirm-proposals": () => {
          confirmed = true;
          return ok([
            { id: "confirmed-expense", expected_id: "e-expense", bank_text: null },
            { id: "confirmed-pay", expected_id: "e-pay",
              bank_text: { schedule_id: "sch-pay", accepted: false, offer: "PAYROLL" } },
          ]);
        },
        "POST /matching/undo-proposals": () => {
          confirmed = false;
          returned = true;
          return ok(undefined, 204);
        },
      },
    });
    const { user } = page("/needs-attention?type=payment_variations");
    const heading = await screen.findByRole("heading", { name: "Northwind · Expenses & Paycheck" });
    const card = within(heading.closest("article")!);
    expect(screen.getAllByText("2 possible pairings")).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Confirm match" })).not.toBeInTheDocument();
    await user.click(card.getByText("Review matches individually"));
    expect(await card.findAllByRole("button", { name: "Not this one" })).toHaveLength(2);
    await user.click(card.getByText("Review matches individually"));
    await user.click(card.getByText("Compare bank transactions"));
    const confirm = card.getByRole("button", { name: "Confirm both" });
    expect(confirm).toBeDisabled();
    await user.selectOptions(card.getByLabelText("Bank transaction for Expenses"), "b-expense");
    expect(within(card.getByLabelText("Bank transaction for Paycheck")).getByRole("option", { name: /PAYMENTS/ }))
      .toBeDisabled();
    await user.selectOptions(card.getByLabelText("Bank transaction for Paycheck"), "b-payroll");
    expect(card.getByText(/Expenses · \$30.00 more/)).toBeInTheDocument();
    expect(card.getByText(/Paycheck · \$2.00 less/)).toBeInTheDocument();
    await user.click(confirm);
    expect(await card.findByText("Both matches confirmed.")).toBeInTheDocument();
    // The one whose bank text its schedule does not look for (#1622).
    expect(card.getAllByLabelText("Also match this bank text next time")).toHaveLength(1);
    await waitFor(() => expect(apiMock.GET.mock.calls.filter(([path]) => path === "/suggestions").length).toBeGreaterThan(1));
    expect(apiMock.POST).toHaveBeenCalledWith("/matching/confirm-proposals", {
      body: { suggestion_ids: [expense.id, pay.id], match_ids: ["match-expense", "match-pay"], swapped: true },
    });
    await user.click(card.getByRole("button", { name: "Undo" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/matching/undo-proposals", {
      body: { match_ids: ["confirmed-expense", "confirmed-pay"] },
    });
    expect(await screen.findAllByRole("button", { name: "Confirm match" })).toHaveLength(2);
  });

  it("confirms the scheduled transactions with small differences in one go (#705)", async () => {
    const small = (id: string, posted: string) =>
      matchSuggestion({ id, draft: { ...matchSuggestion().draft, posted_amount: posted } });
    routeAttention({
      open: [small("m-1", "-183.00"), small("m-2", "-178.00"), matchSuggestion({ id: "m-3" })],
      over: { "POST /suggestions/{suggestion_id}/decide": ok({ suggestion: matchSuggestion({ status: "accepted" }) }) },
    });
    const { user } = page("/needs-attention?type=payment_variations");
    await user.click(await screen.findByRole("button", { name: "Confirm 2 with small differences" }));
    const decided = apiMock.POST.mock.calls
      .filter(([path]) => path === "/suggestions/{suggestion_id}/decide")
      .map(([, init]) => (init as { params: { path: { suggestion_id: string } } }).params.path.suggestion_id);
    expect(decided).toEqual(["m-1", "m-2"]);
    expect(await screen.findAllByText("Confirmed.")).toHaveLength(2);
  });

  it("narrows every count and list to one account, and orders suggestions", async () => {
    routeAttention({
      bills: [lateBill(1), lateBill(2, { account_id: "a2", account_name: "Savings" })],
      open: [transferPairSuggestion()],
      over: {
        "GET /accounts": ok([accountOut({ id: "a1", name: "Example Card" }), accountOut({ id: "a2", name: "Savings" })]),
      },
    });
    const { user } = page();
    expect(await screen.findByText("Example Bill 2")).toBeInTheDocument();
    await user.selectOptions(await screen.findByLabelText("Account"), "a1");
    await waitFor(() => expect(screen.queryByText("Example Bill 2")).not.toBeInTheDocument());
    expect(screen.getByText("Example Bill 1")).toBeInTheDocument();
    expect(apiMock.GET).toHaveBeenCalledWith("/attention/summary", { params: { query: { account: "a1" } } });
    expect(suggestionCalls(apiMock.GET)).toContainEqual({ kind: "transfer_pair", limit: 10, offset: 0, sort: "oldest", account: "a1" });
    await user.selectOptions(screen.getByLabelText("Suggestion order"), "confidence");
    await waitFor(() =>
      expect(suggestionCalls(apiMock.GET)).toContainEqual({ kind: "transfer_pair", limit: 10, offset: 0, sort: "confidence", account: "a1" }),
    );
  });

  it("lists the bank logins that need the person, each with what to do (#688)", async () => {
    routeAttention({
      counts: { bank_connections: 3 },
      over: { "GET /connections/inventory": ok(bankLoginsInventory()) },
    });
    page();
    const section = await screen.findByRole("region", { name: "Bank connections" });
    expect(within(chips()).getByRole("button", { name: /Bank connections 3/ })).toBeInTheDocument();
    const repair = await within(section).findByRole("link", { name: "Repair in Connections: Example Brokerage" });
    expect(repair).toHaveAttribute("href", "/settings/connections");
    expect(repair).toHaveTextContent("Repair in Connections");
    expect(within(section).getByText("The brokerage asks you to sign in again")).toBeInTheDocument();
    expect(within(section).getByText("Sign in again at SimpleFIN Bridge")).toBeInTheDocument();
    expect(within(section).getByText(/Plaid no longer has this link/)).toBeInTheDocument();
    // A login that needs nothing is not listed.
    expect(within(section).queryByText("Example Credit Union")).not.toBeInTheDocument();
  });

  it("lists a connection whose SimpleFIN Bridge access was refused (#1098)", async () => {
    const message =
      "SimpleFIN Bridge refused Purser's access: renew Purser's access at SimpleFIN Bridge";
    const inventory = bankLoginsInventory().filter((c) => c.provider !== "plaid");
    inventory[0] = {
      ...inventory[0],
      access_refused: message,
      logins: inventory[0].logins.map((l) => ({ ...l, action: null, issue: null })),
    };
    routeAttention({
      counts: { bank_connections: 1 },
      over: { "GET /connections/inventory": ok(inventory) },
    });
    page();
    const section = await screen.findByRole("region", { name: "Bank connections" });
    expect(await within(section).findByText(message)).toBeInTheDocument();
    expect(within(section).getByText("Sign in again at SimpleFIN Bridge")).toBeInTheDocument();
  });

  it("warns about a rule whose target account is closed (#1105)", async () => {
    routeAttention({
      counts: { rules_to_closed_accounts: 1 },
      over: {
        "GET /rules": ok([
          ruleOut({
            id: "r-closed", type: "categorize", state: "active", predicate: 'payee contains "autopay"',
            action: "-> [liabilities.card]", window_days: null, payee_scope: null, target_closed: true,
          }),
          ruleOut({ id: "r-open", type: "categorize", state: "active", action: "-> [assets.savings]" }),
          ruleOut({ id: "r-paused", state: "disabled", target_closed: true }),
        ]),
      },
    });
    page();
    const section = await screen.findByRole("region", { name: "Rules to closed accounts" });
    expect(
      await within(section).findByText(
        'Rule payee contains "autopay" sends rows to liabilities.card, which is closed: reopen the account or change the rule.',
      ),
    ).toBeInTheDocument();
    expect(within(section).getAllByRole("listitem")).toHaveLength(1);
    expect(within(section).getByRole("link", { name: "Rules" })).toHaveAttribute("href", "/settings/rules");
  });

  it("names each account's holdings on an old price, with Record price and Open holdings (#1457)", async () => {
    const stale = portfolioAccountOut({
      account_id: "acct-plan",
      name: "Example Plan",
      lines: [
        { ...portfolioAccountOut().lines[0], symbol: "EXCIT", market_value: "120.0000", price_as_of: "2026-10-01", stale_price: true },
        { ...portfolioAccountOut().lines[1], symbol: "EXFRESH", stale_price: false },
      ],
    });
    const current = portfolioAccountOut({ account_id: "acct-fresh", name: "Example Brokerage" });
    const posted: unknown[] = [];
    routeAttention({
      counts: { stale_prices: 1 },
      over: {
        "GET /holdings/portfolio": ok(portfolioOut([current, stale])),
        "POST /prices": ({ body }) => {
          posted.push(body);
          return ok({ symbol: "EXCIT", date: "2026-11-17", close: "31.00", previous: null, accounts_reprojected: 1, feed_accounts_revalued: 0 });
        },
      },
    });
    const { user } = page("/needs-attention?type=stale_prices&card=acct-plan");
    const section = await screen.findByRole("region", { name: "Stale prices" });
    expect(await within(section).findByText("Example Plan")).toBeInTheDocument();
    expect(within(section).queryByText("Example Brokerage")).not.toBeInTheDocument();
    expect(within(section).queryByText("EXFRESH")).not.toBeInTheDocument();
    expect(within(section).getByText(/\$120\.00 at the price of/)).toBeInTheDocument();
    expect(within(section).getByRole("link", { name: "Open holdings: Example Plan" })).toHaveAttribute(
      "href",
      "/accounts/acct-plan?tab=holdings",
    );
    await user.click(within(section).getByRole("button", { name: "Record price: EXCIT" }));
    const form = within(section).getByRole("form", { name: "Record price: EXCIT" });
    await user.type(within(form).getByLabelText("Price per share"), "31.00");
    const date = within(form).getByLabelText("Date");
    await user.clear(date);
    await user.type(date, "2026-11-17");
    await user.click(within(form).getByRole("button", { name: "Save price" }));
    await waitFor(() => expect(posted).toEqual([{ symbol: "EXCIT", date: "2026-11-17", close: "31.00" }]));
    await waitFor(() => expect(within(section).queryByRole("form")).not.toBeInTheDocument());
  });

  it("shows a type a newer server adds, counted, with its own words", async () => {
    routeAttention({
      extra: [
        {
          key: "loyalty_offer", title: "Loyalty offer", level: "decide", count: 2, counted: 2,
          help: "Suggestions of a kind this version of Purser has no heading for yet.",
          kinds: [{ kind: "loyalty_offer", count: 2 }], legacy_keys: [],
        },
      ],
    });
    page();
    const section = await screen.findByRole("region", { name: "Loyalty offer" });
    expect(within(section).getByText(/no heading for yet/)).toBeInTheDocument();
    expect(within(chips()).getByRole("button", { name: "Loyalty offer 2" })).toBeInTheDocument();
    expect(within(chips()).getByRole("button", { name: "All 2" })).toBeInTheDocument();
    // No card this version cannot draw.
    expect(suggestionCalls(apiMock.GET)).toEqual([]);
  });

  it("finds a linked card in a merged type's second kind without paging the first", async () => {
    const pairs = Array.from({ length: 12 }, (_, n) =>
      transferPairSuggestion({ id: `tp-${n}`, headline: `Link Example Pair ${n} as one transfer` }),
    );
    const backing = splitBackingSuggestion({ id: "sb-1" });
    routeAttention({ open: [...pairs, backing] });
    page("/needs-attention?type=possible_transfers&card=sb-1");
    await waitFor(() => expect(scrolled.mock.contexts).toContain(document.getElementById("attention-card-sb-1")));
    // One read names the card's kind; the transfer pairs stay on their first page.
    expect(apiMock.GET).toHaveBeenCalledWith("/suggestions/{suggestion_id}", { params: { path: { suggestion_id: "sb-1" } } });
    expect(suggestionCalls(apiMock.GET).filter((q) => q.kind === "transfer_pair").map((q) => q.offset)).toEqual([0]);
    expect(screen.getByRole("button", { name: "Show 2 more of 2" })).toBeInTheDocument();
  });

  it("pages each kind and keeps the server's order", async () => {
    routeAttention({ open: Array.from({ length: 30 }, (_, n) => schedule(n)) });
    const { user } = page("/needs-attention?type=recommended_schedules");
    expect(await screen.findByText(/Bill 9: monthly/)).toBeInTheDocument();
    expect(screen.queryByText(/Bill 10: monthly/)).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Show 10 more of 20" }));
    expect(await screen.findByText(/Bill 19: monthly/)).toBeInTheDocument();
    expect(suggestionCalls(apiMock.GET)).toEqual([
      { kind: "schedule", limit: 10, offset: 0, sort: "oldest" },
      { kind: "schedule", limit: 10, offset: 10, sort: "oldest" },
    ]);
    const ids = [...document.querySelectorAll("[id^=attention-card-]")].map((e) => e.id);
    expect(ids.slice(0, 3)).toEqual(["attention-card-sched-0", "attention-card-sched-1", "attention-card-sched-2"]);
  });

  it("dismisses every card of a Recommendations type after one confirmation that names the count (#1192)", async () => {
    let open: SuggestionOut[] = [
      ...Array.from({ length: 18 }, (_, n) => schedule(n)),
      splitSuggestion(),
      matchSuggestion({ id: "m-1" }),
    ];
    const kinds = () => {
      const out: Record<string, number> = {};
      for (const s of open) out[s.kind] = (out[s.kind] ?? 0) + 1;
      return out;
    };
    routeAttention({
      open,
      counts: { uncategorized_other: 1 },
      review: { ...emptyReview, uncategorized_other: { ...emptyReview.uncategorized_other, count: 3 } },
      over: {
        "GET /attention/summary": () => ok(attentionSummaryOut({ kinds: kinds(), counts: { uncategorized_other: 1 } })),
        "GET /suggestions": (init) => ok(open.filter((s) => s.kind === init.params?.query?.kind).slice(0, 10)),
        "POST /attention/dismiss": () => {
          open = open.filter((s) => s.kind !== "schedule");
          return ok({ kind: "recommended_schedules", dismissed: 18 });
        },
        "GET /categories": ok([]),
      },
    });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    const { user } = page("/needs-attention");
    const schedules = await screen.findByRole("region", { name: "Recommended scheduled transactions" });
    await within(schedules).findByText(/Bill 0: monthly/);

    // Only the two Recommendations types of cards offer it.
    const rules = screen.getByRole("region", { name: "Category rules" });
    expect(within(rules).getByRole("button", { name: "Dismiss all" })).toBeInTheDocument();
    for (const name of ["Confirm matches", "Other uncategorized transactions"])
      expect(within(screen.getByRole("region", { name })).queryByRole("button", { name: "Dismiss all" })).toBeNull();

    // One confirmation names the count and what it means; cancelling sends nothing.
    await user.click(within(schedules).getByRole("button", { name: "Dismiss all" }));
    expect(confirm).toHaveBeenLastCalledWith(
      "Dismiss all 18 recommended scheduled transactions? Purser won't suggest them again; " +
        "you can still add any of them yourself.",
    );
    expect(apiMock.POST).not.toHaveBeenCalled();

    confirm.mockReturnValue(true);
    await user.click(within(schedules).getByRole("button", { name: "Dismiss all" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/attention/dismiss", {
      body: { kind: "recommended_schedules", decision: "reject", confirm_count: 18 },
    });
    // The type shows empty, and says what was done.
    await waitFor(() => expect(schedules).toHaveTextContent("Dismissed 18."));
    expect(within(schedules).queryByText(/Bill 0: monthly/)).toBeNull();
    expect(within(schedules).queryByRole("button", { name: "Dismiss all" })).toBeNull();

    // The other type's words, for one card.
    confirm.mockReturnValue(false);
    await user.click(within(rules).getByRole("button", { name: "Dismiss all" }));
    expect(confirm).toHaveBeenLastCalledWith(
      "Dismiss 1 category rule recommendation? Purser won't suggest it again; " +
        "you can still create that rule yourself.",
    );
    confirm.mockRestore();
  });

  it("says in plain words when the list changed before Dismiss all, and reads the count again (#1192)", async () => {
    let open: SuggestionOut[] = Array.from({ length: 18 }, (_, n) => schedule(n));
    const kinds = () => ({ schedule: open.length });
    routeAttention({
      open,
      over: {
        "GET /attention/summary": () => ok(attentionSummaryOut({ kinds: kinds() })),
        "GET /suggestions": (init) => ok(open.filter((s) => s.kind === init.params?.query?.kind).slice(0, 10)),
        "POST /attention/dismiss": (init) => {
          const sent = (init.body as { confirm_count: number }).confirm_count;
          if (sent !== open.length)
            return fail(
              422,
              `Recommended scheduled transactions: ${open.length} open now; re-send with ` +
                `confirm_count=${open.length} to reject them all for good`,
            );
          const n = open.length;
          open = [];
          return ok({ kind: "recommended_schedules", dismissed: n });
        },
      },
    });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user } = page("/needs-attention?type=recommended_schedules");
    const schedules = await screen.findByRole("region", { name: "Recommended scheduled transactions" });
    await within(schedules).findByText(/Bill 0: monthly/);

    // A card is filed after the page read 18.
    open = [...open, schedule(18)];
    await user.click(within(schedules).getByRole("button", { name: "Dismiss all" }));
    expect(apiMock.POST).toHaveBeenLastCalledWith("/attention/dismiss", {
      body: { kind: "recommended_schedules", decision: "reject", confirm_count: 18 },
    });
    expect(
      await within(schedules).findByText("The list changed since this page loaded. Check it and dismiss again."),
    ).toBeInTheDocument();
    expect(schedules).not.toHaveTextContent("confirm_count");

    // The count is read again, so the next try names and confirms 19.
    await waitFor(() => expect(within(schedules).getByText("19")).toBeInTheDocument());
    await user.click(within(schedules).getByRole("button", { name: "Dismiss all" }));
    expect(confirm).toHaveBeenLastCalledWith(
      "Dismiss all 19 recommended scheduled transactions? Purser won't suggest them again; " +
        "you can still add any of them yourself.",
    );
    expect(apiMock.POST).toHaveBeenLastCalledWith("/attention/dismiss", {
      body: { kind: "recommended_schedules", decision: "reject", confirm_count: 19 },
    });
    await waitFor(() => expect(schedules).toHaveTextContent("Dismissed 19."));
    confirm.mockRestore();
  });

  it("keeps a decided confirmation, with its Undo, when the counts drop to zero", async () => {
    let open = [matchSuggestion({ id: "m-1" })];
    routeAttention({ open });
    mockApi({
      "GET /attention/summary": () => ok(attentionSummaryOut({ kinds: { match: open.length } })),
      "GET /suggestions": (init) => ok(open.filter((s) => s.kind === init.params?.query?.kind)),
      "POST /suggestions/{suggestion_id}/decide": () => {
        open = [];
        return ok({ suggestion: matchSuggestion({ id: "m-1", status: "accepted" }) });
      },
    });
    const { user, queryClient } = page();
    await user.click(await screen.findByRole("button", { name: "Confirm match" }));
    expect(await screen.findByText("Confirmed.")).toBeInTheDocument();
    // The decision refreshes the summary (the app shell does it on every write).
    await queryClient.invalidateQueries({ queryKey: ["attention"] });
    await waitFor(() => expect(within(chips()).getByRole("button", { name: "All 0" })).toBeInTheDocument());
    expect(screen.getByRole("region", { name: "Confirm matches" })).toBeInTheDocument();
    expect(screen.getByText("Confirmed.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Undo" })).toBeInTheDocument();
  });

  it("keeps showing the page while another account's counts load", async () => {
    let answer: () => void = () => {};
    routeAttention({
      bills: [lateBill(1)],
      over: {
        "GET /accounts": ok([accountOut({ id: "a1", name: "Example Card" })]),
        "GET /attention/summary": (init) =>
          init.params?.query?.account
            ? new Promise<void>((r) => (answer = r)).then(() => ok(attentionSummaryOut({ counts: { late_bills: 1 } })))
            : ok(attentionSummaryOut({ counts: { late_bills: 1 } })),
      },
    });
    const { user } = page();
    expect(await screen.findByText("Example Bill 1")).toBeInTheDocument();
    await user.selectOptions(await screen.findByLabelText("Account"), "a1");
    expect(screen.getByText("Example Bill 1")).toBeInTheDocument();
    expect(screen.queryByText("Checking attention items…")).not.toBeInTheDocument();
    answer();
    expect(await screen.findByText("Example Bill 1")).toBeInTheDocument();
  });

  it("says nothing new needs a decision when only older uncategorized rows are left", async () => {
    routeAttention({ open: [schedule(1)], counts: { uncategorized: 4 }, recent: 0 });
    page();
    expect(await screen.findByText("Nothing new needs a decision.")).toBeInTheDocument();
    expect(screen.queryByText("All clear.")).not.toBeInTheDocument();
  });

  it("says so when a kind comes back empty against a stale count", async () => {
    routeAttention();
    mockApi({ "GET /attention/summary": ok(attentionSummaryOut({ kinds: { transfer_pair: 1 } })) });
    page("/needs-attention?type=possible_transfers");
    expect(await screen.findByText("No open suggestions of this kind now.")).toBeInTheDocument();
  });

  it("shows All for a type key no type claims", async () => {
    routeAttention({ bills: [lateBill(1)] });
    page("/needs-attention?type=review");
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/needs-attention"));
    expect(within(chips()).getByRole("button", { name: /^All/ })).toHaveAttribute("aria-pressed", "true");
    expect(await screen.findByRole("region", { name: "Late bills" })).toBeInTheDocument();
  });

  it("tags a late bill whose amount or date is an estimate Estimate (#1186)", async () => {
    routeAttention({
      bills: [lateBill(1), lateBill(2, { amount_estimated: true }), lateBill(3, { date_estimated: true })],
    });
    page();
    const bills = within(await screen.findByRole("region", { name: "Late bills" })).getAllByRole("listitem");
    expect(bills.map((li) => within(li).queryByText("Estimate") !== null)).toEqual([false, true, true]);
    expect(screen.queryByText(/verify details/)).not.toBeInTheDocument();
  });

  it("keeps a link to Bills & income", async () => {
    routeAttention();
    page();
    expect(await screen.findByRole("link", { name: "Bills & income" })).toHaveAttribute("href", "/schedules");
    expect(screen.getByRole("heading", { level: 1, name: "Needs attention" })).toBeInTheDocument();
  });
});

describe("Needs attention page — split entries to merge (#1042)", () => {
  it("lists each account's supported combinations, with Review opening the merge with them ticked", async () => {
    // An account whose entries and rows form no combination is the register's, not listed (#1186).
    const waitingOnly = splitEntriesOut({ account_id: "acct-quiet", account_name: "Quiet Plan" });
    routeAttention({
      counts: { split_entries: 1 },
      over: {
        "GET /merges": ok([splitEntriesOut({ combinations: [combinationOut()] }), waitingOnly]),
        "POST /merges": ok(mergeOut()),
      },
    });
    const { user } = page("/needs-attention?type=split_entries&card=acct-401k");
    const region = await screen.findByRole("region", { name: "Split entries to merge" });
    expect(await within(region).findByText("EXAMPLE PLAN CONTRIBUTION")).toBeInTheDocument();
    expect(within(region).getByText("EXAMPLE PAYROLL")).toBeInTheDocument();
    expect(within(region).getByText("2 days before the row")).toBeInTheDocument();
    expect(within(region).queryByText("Quiet Plan")).not.toBeInTheDocument();
    expect(document.getElementById("attention-card-acct-401k")).toBeInTheDocument();
    // Nothing is merged, and nothing kept, from here without the review.
    expect(within(region).queryByRole("button", { name: /^(Merge|Keep)/ })).not.toBeInTheDocument();
    await user.click(within(region).getByRole("button", { name: "Review: Example 401(k), Nov 16, 2026 $600.00" }));
    expect(await within(region).findByRole("heading", { name: "Merge split entries on Example 401(k)" })).toBeInTheDocument();
    expect(await within(region).findByRole("checkbox", { name: /EXAMPLE PLAN CONTRIBUTION/ })).toBeChecked();
    expect(apiMock.POST).not.toHaveBeenCalled();
  });

  it("passes the account filter to the read", async () => {
    routeAttention({
      counts: { split_entries: 1 },
      over: { "GET /merges": ok([]), "GET /accounts": ok([accountOut({ id: "acct-401k", name: "Example 401(k)" })]) },
    });
    const { user } = page("/needs-attention?type=split_entries");
    expect(await screen.findByText("Nothing here now.")).toBeInTheDocument();
    await user.selectOptions(await screen.findByLabelText("Account"), "acct-401k");
    await waitFor(() =>
      expect(apiMock.GET).toHaveBeenCalledWith("/merges", { params: { query: { account: "acct-401k" } } }),
    );
  });
});
