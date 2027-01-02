/** The Dashboard's Needs attention card as the page's preview (#750, #770:
 * tabs, small cards, fewer links), and
 * the Dashboard links the MCP needs_attention tool handed out before #750
 * (#719): each still opens its item. */
import { screen, waitFor, within } from "@testing-library/react";
import { Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { components } from "../api/schema";
import { apiMock, fail, mockApi, ok } from "../test/api";
import {
  accountOut,
  attentionSummaryOut,
  balanceChartRoute,
  matchSuggestion,
  splitEntriesOut,
  combinationOut,
  splitSuggestion,
  splitBackingSuggestion,
  transferPairSuggestion,
} from "../test/fixtures";
import {
  bankLoginsInventory,
  lateBill,
  reviewAccount,
  routeAttention,
  suggestionCalls,
  emptyReview,
} from "../test/attention";
import { ATTENTION_KEY } from "../lib/attention";
import { renderWithProviders } from "../test/render";
import { shownText, spokenText } from "../test/a11y";
import AccountRegister from "../pages/AccountRegister";
import Dashboard from "../pages/Dashboard";
import NeedsAttentionPage from "../pages/NeedsAttention";
import NeedsAttention from "./NeedsAttention";
import { attentionRedirect, reviewRedirect } from "./attentionLink";

type SuggestionOut = components["schemas"]["SuggestionOut"];
type TransactionOut = components["schemas"]["TransactionOut"];

const match = (n: number) =>
  matchSuggestion({
    id: `m-${n}`,
    headline: `Example Electric ${n}`,
    draft: { ...matchSuggestion().draft, label: `Example Electric ${n}` },
  });
const pair = (n: number): SuggestionOut =>
  transferPairSuggestion({ id: `tp-${n}`, headline: `Link Example Pair ${n} as one transfer` });
const backing = (n: number): SuggestionOut =>
  splitBackingSuggestion({ id: `sb-${n}`, headline: `Attach Example Backing ${n}` });
const schedule = (n: number): SuggestionOut =>
  transferPairSuggestion({
    id: `sched-${n}`,
    kind: "schedule",
    headline: `Bill ${n}: monthly -10.00 on Checking`,
    draft: { name: `Bill ${n}`, account: "assets.checking", amount: "-10.00", rrule: "FREQ=MONTHLY", dtstart: "2026-10-01" },
  });

const card = () => screen.getByRole("region", { name: "Needs attention" });
const tablist = () => within(card()).getByRole("tablist", { name: "Needs attention by type" });
const tabNames = () => within(tablist()).getAllByRole("tab").map((t) => spokenText(t));
const tab = (name: string | RegExp) => within(card()).getByRole("tab", { name });
const panel = () => within(card()).getByRole("tabpanel");
const autoRow = (n: number) => ({
  match_id: `m${n}`, schedule_id: `s${n}`, label: `Example Power ${n}`, account_id: "a1",
  account_name: "Checking", expected_date: "2026-10-01", expected_amount: "-50.00",
  posted_date: "2026-10-02", posted_amount: "-51.00", posted_description: null,
  variance: "-1.00", rule: "within" as const, decided_at: "2026-10-02T12:00:00Z",
});
const accounts = (n: number, field: "uncategorized" | "reconciliation_adjustments" | "agent_pending") =>
  Array.from({ length: n }, (_, i) =>
    reviewAccount({ account_id: `a${i + 1}`, name: `Example Account ${i + 1}`, [field]: i + 1, total: i + 1 }),
  );

/** A world with two problem types, two decide types and both recommendations. */
function busyWorld() {
  return routeAttention({
    bills: [lateBill(1), lateBill(2)],
    counts: { reconciliation_adjustments: 1, uncategorized: 371 },
    recent: 25,
    review: {
      ...emptyReview,
      accounts: [
        reviewAccount({ uncategorized: 300, reconciliation_adjustments: 1, total: 301 }),
        reviewAccount({ account_id: "a2", name: "Rewards Card", uncategorized: 71, total: 71 }),
      ],
    },
    open: [match(1), schedule(1), schedule(2), splitSuggestion()],
  });
}

describe("Needs attention card: header and tabs (#770)", () => {
  it("heads the card with the counted problems and decisions, and no link", async () => {
    busyWorld();
    renderWithProviders(<NeedsAttention />);
    expect(await within(card()).findByText("3 problems")).toBeInTheDocument();
    // 1 confirmation + 25 recent uncategorized; recommendations add nothing.
    expect(within(card()).getByText("26 to decide")).toBeInTheDocument();
    expect(within(card()).queryByText("All clear.")).not.toBeInTheDocument();
    // The page is in the main navigation: no Open all, no bare Show.
    expect(within(card()).queryByRole("link", { name: /Open all|^Show/ })).not.toBeInTheDocument();
    expect(within(card()).queryByText(/^(Open all|Show)$/)).not.toBeInTheDocument();
  });

  it("has one tab per problem or decide type with something, then Recommendations, the first selected", async () => {
    busyWorld();
    renderWithProviders(<NeedsAttention />);
    await within(card()).findByRole("tablist");
    // In the summary's order; the number is what each adds to the counted
    // total (uncategorized: the 25 recent ones, not 371); the problem
    // marker and the count are in each tab's name.
    expect(tabNames()).toEqual([
      "Problems: Late bills 2",
      "Problems: Reconciliation adjustments 1",
      "Confirm matches 1",
      "Uncategorized transactions 25",
      "Recommendations 3",
    ]);
    const first = tab(/Late bills/);
    expect(first).toHaveAttribute("aria-selected", "true");
    expect(first).toHaveAttribute("tabindex", "0");
    expect(tab(/Confirm matches/)).toHaveAttribute("aria-selected", "false");
    expect(tab(/Confirm matches/)).toHaveAttribute("tabindex", "-1");
    // The marker is words, not colour alone.
    expect(within(first).getByText("Problems:")).toHaveClass("sr-only");
    // The panel belongs to the selected tab and shows the type's help line.
    expect(panel()).toHaveAttribute("aria-labelledby", first.id);
    expect(first).toHaveAttribute("aria-controls", panel().id);
    expect(within(panel()).getByText(/^Planned payments, deposits and transfers past their date/)).toBeInTheDocument();
    expect(await within(panel()).findByText("Example Bill 2")).toBeInTheDocument();
    // Nothing of the other types is drawn.
    expect(within(card()).queryByText(/in the last 90 days/)).not.toBeInTheDocument();
    expect(suggestionCalls(apiMock.GET)).toEqual([]);
  });

  it("switches the panel with a click", async () => {
    busyWorld();
    const { user } = renderWithProviders(<NeedsAttention />);
    await user.click(await within(card()).findByRole("tab", { name: /Uncategorized transactions/ }));
    expect(tab(/Uncategorized transactions/)).toHaveAttribute("aria-selected", "true");
    expect(tab(/Late bills/)).toHaveAttribute("aria-selected", "false");
    expect(panel()).toHaveTextContent("25 in the last 90 days · 371 in all");
    expect(within(panel()).queryByText("Example Bill 1")).not.toBeInTheDocument();
    await user.click(tab(/Confirm matches/));
    expect(await within(panel()).findByRole("heading", { name: "Example Electric 1" })).toBeInTheDocument();
    expect(within(panel()).getByRole("button", { name: "Confirm match" })).toBeInTheDocument();
  });

  it("moves between tabs with the arrow keys, Home and End, selecting as it goes", async () => {
    busyWorld();
    const { user } = renderWithProviders(<NeedsAttention />);
    await within(card()).findByRole("tablist");
    // One tab stop: Tab reaches the selected tab.
    tab(/Late bills/).focus();
    await user.keyboard("{ArrowRight}");
    expect(tab(/Reconciliation adjustments/)).toHaveFocus();
    expect(tab(/Reconciliation adjustments/)).toHaveAttribute("aria-selected", "true");
    expect(tab(/Reconciliation adjustments/)).toHaveAttribute("tabindex", "0");
    expect(tab(/Late bills/)).toHaveAttribute("tabindex", "-1");
    await user.keyboard("{End}");
    expect(tab(/Recommendations/)).toHaveFocus();
    expect(tab(/Recommendations/)).toHaveAttribute("aria-selected", "true");
    await user.keyboard("{ArrowRight}");
    expect(tab(/Late bills/)).toHaveFocus();
    await user.keyboard("{ArrowLeft}");
    expect(tab(/Recommendations/)).toHaveFocus();
    await user.keyboard("{Home}");
    expect(tab(/Late bills/)).toHaveFocus();
    expect(tab(/Late bills/)).toHaveAttribute("aria-selected", "true");
  });

  it("previews the bank logins that need the person, with Repair in Connections (#688)", async () => {
    routeAttention({
      counts: { bank_connections: 3 },
      over: { "GET /connections/inventory": ok(bankLoginsInventory()) },
    });
    renderWithProviders(<NeedsAttention />);
    const repair = await within(card()).findByRole("link", { name: "Repair in Connections: Example Brokerage" });
    expect(repair).toHaveAttribute("href", "/settings/connections");
    expect(within(card()).getByText("Example Bank")).toBeInTheDocument();
    expect(within(card()).getByText("Sign in again at SimpleFIN Bridge")).toBeInTheDocument();
    expect(within(card()).getByText(/Plaid no longer has this link/)).toBeInTheDocument();
  });

  it("draws a single type without a tab strip", async () => {
    routeAttention({ bills: [lateBill(1), lateBill(2)] });
    renderWithProviders(<NeedsAttention />);
    expect(await within(card()).findByText("Example Bill 2")).toBeInTheDocument();
    expect(within(card()).queryByRole("tablist")).not.toBeInTheDocument();
    expect(within(card()).queryByRole("tab")).not.toBeInTheDocument();
    const heading = within(card()).getByRole("heading", { level: 3 });
    expect(spokenText(heading)).toBe("Problems: Late bills 2");
    expect(within(card()).getByText(/^Planned payments, deposits and transfers past their date/)).toBeInTheDocument();
  });

  it("pins the first tab when the counts arrive: a refresh that adds a more urgent type moves nothing", async () => {
    routeAttention({ open: [match(1), transferPairSuggestion()] });
    const { queryClient } = renderWithProviders(<NeedsAttention />);
    expect(await within(card()).findByRole("tab", { name: /Confirm matches/ })).toHaveAttribute("aria-selected", "true");
    expect(await within(panel()).findByRole("heading", { name: "Example Electric 1" })).toBeInTheDocument();
    // Untouched, a refresh brings a late bill: its tab comes first, but the
    // shown tab stays.
    routeAttention({ bills: [lateBill(1)], open: [match(1), transferPairSuggestion()] });
    await queryClient.invalidateQueries({ queryKey: ATTENTION_KEY });
    await waitFor(() => expect(tabNames()[0]).toBe("Problems: Late bills 1"));
    expect(tab(/Confirm matches/)).toHaveAttribute("aria-selected", "true");
    expect(within(panel()).getByRole("heading", { name: "Example Electric 1" })).toBeInTheDocument();
  });

  it("keeps the picked tab when the counts refresh", async () => {
    busyWorld();
    const { user, queryClient } = renderWithProviders(<NeedsAttention />);
    await user.click(await within(card()).findByRole("tab", { name: /Uncategorized transactions/ }));
    routeAttention({
      bills: [lateBill(1), lateBill(2), lateBill(3)],
      counts: { uncategorized: 380 },
      recent: 30,
      open: [match(1)],
    });
    await queryClient.invalidateQueries({ queryKey: ATTENTION_KEY });
    await waitFor(() => expect(tab(/Uncategorized transactions/)).toHaveAccessibleName("Uncategorized transactions 30"));
    expect(tab(/Uncategorized transactions/)).toHaveAttribute("aria-selected", "true");
  });

  it("keeps a selected tab whose type empties, without a number, until the person picks another", async () => {
    busyWorld();
    const { user, queryClient } = renderWithProviders(<NeedsAttention />);
    await user.click(await within(card()).findByRole("tab", { name: /Uncategorized transactions/ }));
    // Its type empties, and so does one the person is not on.
    routeAttention({ bills: [lateBill(1)], open: [match(1), schedule(1)] });
    await queryClient.invalidateQueries({ queryKey: ATTENTION_KEY });
    await waitFor(() => expect(within(card()).queryByRole("tab", { name: /Reconciliation/ })).not.toBeInTheDocument());
    expect(tab(/Uncategorized transactions/)).toHaveAccessibleName("Uncategorized transactions");
    expect(tab(/Uncategorized transactions/)).toHaveAttribute("aria-selected", "true");
    expect(tabNames()).toEqual([
      "Problems: Late bills 1",
      "Confirm matches 1",
      "Uncategorized transactions",
      "Recommendations 1",
    ]);
    // Leaving it: it goes.
    await user.click(tab(/Late bills/));
    expect(within(card()).queryByRole("tab", { name: /Uncategorized/ })).not.toBeInTheDocument();
    expect(tabNames()).toEqual(["Problems: Late bills 1", "Confirm matches 1", "Recommendations 1"]);
  });

  it("keeps a decided card's Undo across a round trip to another tab", async () => {
    let open = [match(1), transferPairSuggestion()];
    routeAttention({ open });
    mockApi({
      "GET /attention/summary": () =>
        ok(attentionSummaryOut({ kinds: { match: open.filter((s) => s.kind === "match").length, transfer_pair: 1 } })),
      "GET /suggestions": (init) => ok(open.filter((s) => s.kind === init.params?.query?.kind)),
      "POST /suggestions/{suggestion_id}/decide": () => {
        open = open.filter((s) => s.kind !== "match");
        return ok({ suggestion: { ...match(1), status: "accepted" } });
      },
    });
    const { user, queryClient } = renderWithProviders(<NeedsAttention />);
    await user.click(await within(card()).findByRole("button", { name: "Confirm match" }));
    expect(await within(panel()).findByText("Confirmed.")).toBeInTheDocument();
    await user.click(tab(/Possible transfers/));
    expect(await within(panel()).findByRole("button", { name: "Link as transfer…" })).toBeInTheDocument();
    // The visited panel is hidden, out of the accessibility tree.
    expect(within(card()).queryByText("Confirmed.")).not.toBeVisible();
    expect(within(card()).getAllByRole("tabpanel")).toHaveLength(1);
    await user.click(tab(/Confirm matches/));
    expect(within(panel()).getByText("Confirmed.")).toBeInTheDocument();
    expect(within(panel()).getByRole("button", { name: "Undo" })).toBeInTheDocument();
    // A refresh with the type now empty keeps the tab and the Undo (the
    // person is on it).
    await queryClient.invalidateQueries({ queryKey: ATTENTION_KEY });
    await waitFor(() => expect(tab(/Confirm matches/)).toHaveAccessibleName("Confirm matches"));
    expect(within(panel()).getByRole("button", { name: "Undo" })).toBeInTheDocument();
  });

  it("does not mount a tab's panel before it is shown", async () => {
    busyWorld();
    renderWithProviders(<NeedsAttention />);
    await within(card()).findByRole("tablist");
    expect(suggestionCalls(apiMock.GET)).toEqual([]);
    expect(tab(/Confirm matches/)).not.toHaveAttribute("aria-controls");
  });

  it("keeps a single type and its Undo when its last card is decided, all clear only on the next visit", async () => {
    let open = [match(1)];
    routeAttention({ open });
    mockApi({
      "GET /attention/summary": () => ok(attentionSummaryOut({ kinds: { match: open.length } })),
      "GET /suggestions": (init) => ok(open.filter((s) => s.kind === init.params?.query?.kind)),
      "POST /suggestions/{suggestion_id}/decide": () => {
        open = [];
        return ok({ suggestion: { ...match(1), status: "accepted" } });
      },
    });
    const view = renderWithProviders(<NeedsAttention />);
    await view.user.click(await within(card()).findByRole("button", { name: "Confirm match" }));
    expect(await within(card()).findByText("Confirmed.")).toBeInTheDocument();
    await view.queryClient.invalidateQueries({ queryKey: ATTENTION_KEY });
    await waitFor(() => expect(within(card()).queryByText("1 to decide")).not.toBeInTheDocument());
    // Still the single-type layout, under the person's Undo; no all-clear yet.
    expect(spokenText(within(card()).getByRole("heading", { level: 3 }))).toBe("Confirm matches");
    expect(within(card()).getByRole("button", { name: "Undo" })).toBeInTheDocument();
    expect(within(card()).queryByText("All clear.")).not.toBeInTheDocument();
    // The next visit is all clear.
    view.unmount();
    renderWithProviders(<NeedsAttention />);
    expect(await within(card()).findByText("All clear.")).toBeInTheDocument();
    expect(within(card()).queryByRole("heading", { level: 3 })).not.toBeInTheDocument();
  });

  it("keeps the previous counts and the selection when a refresh fails, and says so", async () => {
    busyWorld();
    const { user, queryClient } = renderWithProviders(<NeedsAttention />);
    await user.click(await within(card()).findByRole("tab", { name: /Uncategorized transactions/ }));
    mockApi({ "GET /attention/summary": fail(503, "Summary unavailable") });
    await queryClient.invalidateQueries({ queryKey: ATTENTION_KEY });
    expect(await within(card()).findByText("Needs attention could not be checked: Summary unavailable")).toBeInTheDocument();
    expect(within(card()).getByRole("button", { name: "Retry attention checks" })).toBeInTheDocument();
    expect(tab(/Uncategorized transactions/)).toHaveAttribute("aria-selected", "true");
    expect(tabNames()).toHaveLength(5);
    expect(within(card()).getByText("26 to decide")).toBeInTheDocument();
  });

  it("keeps an uncategorized tab with no number when only older rows are left", async () => {
    routeAttention({
      open: [splitSuggestion()],
      counts: { uncategorized: 4 },
      recent: 0,
      review: { ...emptyReview, accounts: [reviewAccount({ uncategorized: 4, total: 4 })] },
    });
    const { user } = renderWithProviders(<NeedsAttention />);
    expect(await within(card()).findByText("Nothing new needs a decision.")).toBeInTheDocument();
    expect(within(card()).queryByText(/problems?$/)).not.toBeInTheDocument();
    expect(tabNames()).toEqual(["Uncategorized transactions", "Recommendations 1"]);
    expect(panel()).toHaveTextContent("0 in the last 90 days · 4 in all");
    expect(await within(panel()).findByText("4 with no category")).toBeInTheDocument();
    await user.click(tab(/Recommendations/));
    expect(within(panel()).getByRole("link", { name: "Review 1: Category rules" })).toBeInTheDocument();
  });

  it("is all clear when nothing counts, recommendations alone without a strip", async () => {
    routeAttention({ open: [splitSuggestion(), schedule(1)] });
    renderWithProviders(<NeedsAttention />);
    expect(await within(card()).findByText("All clear.")).toBeInTheDocument();
    // No zero badges in the header.
    expect(within(card()).queryByText(/^0 /)).not.toBeInTheDocument();
    expect(within(card()).queryByRole("tablist")).not.toBeInTheDocument();
    expect(spokenText(within(card()).getByRole("heading", { level: 3 }))).toBe("Recommendations 2");
    expect(within(card()).getByRole("link", { name: "Review 1: Category rules" })).toBeInTheDocument();
    // The recommendation cards themselves are not read.
    expect(suggestionCalls(apiMock.GET)).toEqual([]);
  });

  it("is all clear with nothing at all: no tabs, no footer", async () => {
    routeAttention();
    renderWithProviders(<NeedsAttention />);
    expect(await within(card()).findByText("All clear.")).toBeInTheDocument();
    expect(within(card()).queryByRole("tab")).not.toBeInTheDocument();
    expect(within(card()).queryByRole("heading", { level: 3 })).not.toBeInTheDocument();
    expect(within(card()).queryByRole("link")).not.toBeInTheDocument();
  });
});

describe("Needs attention card: panels (#770)", () => {
  it("shows three late bills as cards, each name opening its register entry, then See all", async () => {
    routeAttention({
      bills: [
        lateBill(1, { schedule_id: "s-1" }),
        // A one-off a person planned ahead: a hand entry, and still a bill.
        lateBill(2, { hand_entry: true }),
        lateBill(3),
        lateBill(4),
        lateBill(5),
      ],
    });
    renderWithProviders(<NeedsAttention />);
    expect(await screen.findByText("Example Bill 3")).toBeInTheDocument();
    expect(screen.queryByText("Example Bill 4")).not.toBeInTheDocument();
    const cards = within(card()).getAllByRole("listitem");
    expect(cards).toHaveLength(3);
    // Each card: its name, the account, one line of fact, its actions.
    expect(within(cards[0]).getByText("Example Card")).toBeInTheDocument();
    // The fact line breaks only between its parts.
    const fact = within(cards[0]).getByText("1 day ago");
    expect(fact).toHaveClass("whitespace-nowrap");
    expect(fact.parentElement).toHaveTextContent(/^-\$20\.00 · expected Nov 10, 2026 · 1 day ago$/);
    expect(within(cards[1]).getByText("2 days ago")).toBeInTheDocument();
    // A late hand entry is in its register's Unmatched view; every other
    // late expected row (a schedule occurrence, an uncleared imported row)
    // is a plan, in Upcoming (#1186).
    // The name is the link (#1188); "Review expectation" is gone.
    expect(within(cards[0]).getByRole("link", { name: "Example Bill 1" })).toHaveAttribute(
      "href",
      "/accounts/a1?status=upcoming&start=2026-11-10&end=2026-11-10&transaction=t1",
    );
    expect(within(cards[1]).getByRole("link", { name: "Example Bill 2" })).toHaveAttribute(
      "href",
      "/accounts/a1?status=unmatched&start=2026-11-10&end=2026-11-10&transaction=t2",
    );
    expect(within(cards[2]).getByRole("link", { name: "Example Bill 3" })).toHaveAttribute(
      "href",
      "/accounts/a1?status=upcoming&start=2026-11-10&end=2026-11-10&transaction=t3",
    );
    expect(within(card()).queryByText("Review expectation")).not.toBeInTheDocument();
    // Two buttons and More on each.
    expect(within(cards[0]).getAllByRole("button").map((b) => b.textContent)).toEqual([
      "Find payment",
      "Change expected date",
      "More",
    ]);
    const all = within(card()).getByRole("link", { name: "See all 5 late bills: Late bills, on the Needs attention page" });
    expect(all).toHaveTextContent(/^See all 5 late bills$/);
    expect(all).toHaveAttribute("href", "/needs-attention?type=late_bills");
  });

  it("has no See all when nothing was left out", async () => {
    routeAttention({
      bills: [lateBill(1), lateBill(2), lateBill(3)],
      counts: { reconciliation_adjustments: 3 },
      review: { ...emptyReview, accounts: accounts(3, "reconciliation_adjustments") },
    });
    const { user } = renderWithProviders(<NeedsAttention />);
    expect(await screen.findByText("Example Bill 3")).toBeInTheDocument();
    expect(within(card()).queryByRole("link", { name: /^See/ })).not.toBeInTheDocument();
    await user.click(tab(/Reconciliation adjustments/));
    expect(await within(panel()).findByText("Example Account 3")).toBeInTheDocument();
    expect(within(card()).queryByRole("link", { name: /^See/ })).not.toBeInTheDocument();
  });

  it("marks an estimated late bill ≈ with no label, and gives a paused one a badge", async () => {
    routeAttention({
      bills: [lateBill(2, { account_name: "Checking", amount: "-20", amount_estimated: true, schedule_status: "paused" })],
    });
    renderWithProviders(<NeedsAttention />);
    expect(await screen.findByText("Scheduled transaction paused")).toBeInTheDocument();
    expect(screen.queryByText("Estimate")).toBeNull();
    expect(screen.queryByText(/verify details/)).not.toBeInTheDocument();
    // The estimated amount reads "≈ −$20.00", heard as "estimated" (#556).
    const line = screen.getByText(/^expected /).parentElement!;
    expect(shownText(line)).toContain("≈ −$20.00 · expected");
    expect(spokenText(line)).toContain("estimated −$20.00 · expected");
    expect(screen.getByText("Checking")).toBeInTheDocument();
    expect(screen.getByText("Scheduled transaction paused")).toBeInTheDocument();
  });

  it("shows a type's first three suggestion cards across its kinds, then See all", async () => {
    routeAttention({ open: [pair(1), pair(2), backing(1), backing(2)] });
    renderWithProviders(<NeedsAttention />);
    expect(await screen.findAllByRole("heading", { name: "Possible transfer" })).toHaveLength(2);
    expect(await screen.findByText(/Attach Example Backing 1/)).toBeInTheDocument();
    expect(screen.queryByText(/Attach Example Backing 2/)).not.toBeInTheDocument();
    // Kinds in the summary's order; each asked only for what the preview shows.
    expect(suggestionCalls(apiMock.GET)).toEqual([
      { kind: "transfer_pair", limit: 2, offset: 0, sort: "oldest" },
      { kind: "split_backing", limit: 1, offset: 0, sort: "oldest" },
    ]);
    // The same buttons as the page.
    expect(within(card()).getAllByRole("button", { name: "Link as transfer…" })).toHaveLength(2);
    const all = within(card()).getByRole("link", {
      name: "See all 4 possible transfers: Possible transfers, on the Needs attention page",
    });
    expect(all).toHaveAttribute("href", "/needs-attention?type=possible_transfers");
  });

  it("keeps the bulk confirm button", async () => {
    const small = (id: string, posted: string) =>
      matchSuggestion({ id, draft: { ...matchSuggestion().draft, posted_amount: posted } });
    routeAttention({ open: [small("m-1", "-183.00"), small("m-2", "-178.00")] });
    renderWithProviders(<NeedsAttention />);
    expect(await within(card()).findByRole("button", { name: "Confirm 2 with small differences" })).toBeInTheDocument();
  });

  it("gives uncategorized transactions both numbers and its accounts, most rows first", async () => {
    routeAttention({
      counts: { uncategorized: 26 },
      recent: 26,
      review: {
        ...emptyReview,
        accounts: [
          reviewAccount({ account_id: "a1", name: "Checking", uncategorized: 2, total: 2 }),
          reviewAccount({ account_id: "a2", name: "Example Card", uncategorized: 20, total: 20 }),
          reviewAccount({ account_id: "a3", name: "Rewards Card", uncategorized: 3, total: 3 }),
          reviewAccount({ account_id: "a4", name: "Savings", uncategorized: 1, total: 1 }),
        ],
      },
    });
    renderWithProviders(<NeedsAttention />);
    // A single type: no strip.
    const section = await within(card()).findByRole("region", { name: /Uncategorized transactions/ });
    expect(section).toHaveTextContent("26 in the last 90 days · 26 in all");
    expect(within(section).getByText("Bank transactions with no category. Find older ones in Transactions.")).toBeInTheDocument();
    await within(section).findByText("Example Card");
    const names = within(section).getAllByRole("listitem").map((li) => li.querySelector("p")?.textContent);
    expect(names).toEqual(["Example Card", "Rewards Card", "Checking"]);
    expect(within(section).getByText("20 with no category")).toBeInTheDocument();
    expect(within(section).getByRole("link", { name: "Open in register: Example Card" })).toHaveAttribute(
      "href",
      "/accounts/a2?needs_review=true",
    );
    const all = within(section).getByRole("link", {
      name: "See all 4 accounts: Uncategorized transactions, on the Needs attention page",
    });
    expect(all).toHaveTextContent(/^See all 4 accounts$/);
    expect(all).toHaveAttribute("href", "/needs-attention?type=uncategorized");
  });

  it("shows the review types' accounts as cards, linking each register", async () => {
    routeAttention({
      counts: { reconciliation_adjustments: 2 },
      review: {
        ...emptyReview,
        accounts: [
          reviewAccount({ reconciliation_adjustments: 2, total: 2 }),
          // A pending row an API token wrote is no type of its own (#1186).
          reviewAccount({ account_id: "a2", name: "Savings", pending: 1, agent_pending: 1 }),
        ],
      },
    });
    renderWithProviders(<NeedsAttention />);
    // The count is that reason's, in words; the link promises no number.
    expect(await within(card()).findByText("2 reconciliation adjustments")).toBeInTheDocument();
    expect(within(card()).getByRole("link", { name: "Open in register: Checking" })).toHaveAttribute(
      "href",
      "/accounts/a1?needs_review=true",
    );
    expect(within(card()).queryByRole("tab", { name: /proposal/i })).not.toBeInTheDocument();
    expect(within(card()).queryByText("Savings")).not.toBeInTheDocument();
  });

  it("gives Recommendations one card per type with a Review button to the page", async () => {
    busyWorld();
    const { user } = renderWithProviders(<NeedsAttention />);
    await user.click(await within(card()).findByRole("tab", { name: /Recommendations/ }));
    expect(within(panel()).getByText("Optional. Things Purser could do for you from now on.")).toBeInTheDocument();
    const cards = within(panel()).getAllByRole("listitem");
    expect(cards.map((c) => c.querySelector("p")?.textContent)).toEqual([
      "Recommended scheduled transactions",
      "Category rules",
    ]);
    expect(within(cards[0]).getByText("Repeating payments Purser found, to add to your forecast.")).toBeInTheDocument();
    const review = within(cards[0]).getByRole("link", { name: "Review 2: Recommended scheduled transactions" });
    expect(review).toHaveTextContent(/^Review 2$/);
    expect(review).toHaveAttribute("href", "/needs-attention?type=recommended_schedules");
    expect(within(cards[1]).getByRole("link", { name: "Review 1: Category rules" })).toHaveAttribute(
      "href",
      "/needs-attention?type=category_rules",
    );
    // No recommendation cards, no See all.
    expect(suggestionCalls(apiMock.GET)).toEqual([]);
    expect(within(panel()).queryByRole("link", { name: /^See/ })).not.toBeInTheDocument();
  });

  it("puts what was confirmed automatically in one quiet line at the bottom", async () => {
    routeAttention({ bills: [lateBill(1)], auto: [autoRow(1), autoRow(2)] });
    renderWithProviders(<NeedsAttention />);
    const line = await within(card()).findByText("Done for you · 2 confirmed automatically");
    const link = within(card()).getByRole("link", { name: "See them: Confirmed automatically, on the Needs attention page" });
    expect(link).toHaveAttribute("href", "/needs-attention?type=confirmed_automatically");
    expect(line.parentElement).toContainElement(link);
    // Not a tab, and the rows themselves are not read.
    expect(within(card()).queryByRole("tab")).not.toBeInTheDocument();
    expect(apiMock.GET).not.toHaveBeenCalledWith("/matching/auto-confirmed", expect.anything());
  });

  it("says See it for one confirmed automatically", async () => {
    routeAttention({ bills: [lateBill(1)], auto: [autoRow(1)] });
    renderWithProviders(<NeedsAttention />);
    expect(await within(card()).findByText("Done for you · 1 confirmed automatically")).toBeInTheDocument();
    const link = within(card()).getByRole("link", { name: "See it: Confirmed automatically, on the Needs attention page" });
    expect(link).toHaveTextContent(/^See it$/);
    expect(link).toHaveAttribute("href", "/needs-attention?type=confirmed_automatically");
  });

  it("names a type it cannot draw in its link to the page", async () => {
    const loyalty = {
      key: "loyalty_offer", title: "Loyalty offer", help: "Offers from a newer server.", level: "decide" as const,
      count: 2, counted: 2, kinds: [{ kind: "loyalty_offer", count: 2 }], legacy_keys: [],
    };
    routeAttention({ extra: [loyalty] });
    renderWithProviders(<NeedsAttention />);
    const link = await within(card()).findByRole("link", { name: /^See all 2 loyalty offer:/ });
    expect(link).toHaveTextContent(/^See all 2 loyalty offer$/);
    expect(link).toHaveAttribute("href", "/needs-attention?type=loyalty_offer");
  });

  it("has no footer line when nothing was confirmed automatically", async () => {
    routeAttention({ bills: [lateBill(1)] });
    renderWithProviders(<NeedsAttention />);
    await screen.findByText("Example Bill 1");
    expect(within(card()).queryByText(/confirmed automatically/)).not.toBeInTheDocument();
  });

  it("shows a type's own failed read with a retry, never an empty list under its count", async () => {
    routeAttention({ bills: [lateBill(1)], open: [transferPairSuggestion()] });
    mockApi({ "GET /matching/unmatched": fail(503, "Bank check unavailable") });
    const { user } = renderWithProviders(<NeedsAttention />);
    expect(await within(card()).findByText("Could not load late bills: Bank check unavailable")).toBeInTheDocument();
    mockApi({ "GET /matching/unmatched": ok([lateBill(1)]) });
    await user.click(within(panel()).getByRole("button", { name: "Retry" }));
    expect(await within(panel()).findByText("Example Bill 1")).toBeInTheDocument();
    // The other types are unaffected.
    await user.click(tab(/Possible transfers/));
    expect(await within(panel()).findByRole("button", { name: "Link as transfer…" })).toBeInTheDocument();
  });

  it("says a type's list is loading while its read is out", async () => {
    let answer: (v: unknown) => void = () => {};
    routeAttention({
      bills: [lateBill(1)],
      over: { "GET /matching/unmatched": () => new Promise((r) => (answer = r)).then(() => ok([lateBill(1)])) },
    });
    renderWithProviders(<NeedsAttention />);
    expect(await within(card()).findByText("Loading late bills…")).toBeInTheDocument();
    expect(within(card()).queryByText("Nothing here now.")).not.toBeInTheDocument();
    answer(null);
    expect(await within(card()).findByText("Example Bill 1")).toBeInTheDocument();
  });

  it("no longer carries the scheduled transactions link", async () => {
    routeAttention();
    renderWithProviders(<NeedsAttention />);
    await screen.findByText("All clear.");
    expect(screen.queryByRole("link", { name: "Manage scheduled transactions" })).not.toBeInTheDocument();
  });
});

/** The router's current path and query. */
function Where() {
  const { pathname, search } = useLocation();
  return <output data-testid="where">{pathname + search}</output>;
}

const scrolled = vi.fn();
const scrolledTo = () => scrolled.mock.contexts as Element[];

describe("Dashboard links issued before #750", () => {
  beforeEach(() => {
    scrolled.mockClear();
    Element.prototype.scrollIntoView = scrolled;
  });
  afterEach(() => {
    delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
  });

  const app = (route: string) =>
    renderWithProviders(
      <>
        <Routes>
          <Route path="/" element={<Dashboard />} />
          <Route path="/needs-attention" element={<NeedsAttentionPage />} />
          <Route path="/accounts/:accountId" element={<AccountRegister />} />
        </Routes>
        <Where />
      </>,
      { route },
    );

  it.each([
    ["match", "m-2", "payment_variations"],
    ["transfer_pair", "s-4", "possible_transfers"],
    ["schedule", "sched-1", "recommended_schedules"],
    ["split", "s-5", "category_rules"],
  ])("/?attention=%s&card=<id> opens the page on its type and card", async (old, id, type) => {
    routeAttention({
      open: [match(1), match(2), transferPairSuggestion(), schedule(1), splitSuggestion()],
      over: { "GET /categories": ok([]) },
    });
    app(`/?attention=${old}&card=${id}`);
    await waitFor(() =>
      expect(screen.getByTestId("where").textContent).toBe(`/needs-attention?type=${type}&card=${id}`),
    );
    await waitFor(() => expect(scrolledTo()).toContain(document.getElementById(`attention-card-${id}`)));
    // Nothing of the Dashboard was read.
    expect(apiMock.GET).not.toHaveBeenCalledWith("/networth", expect.anything());
  });

  it.each([
    ["late_bills", "t2", "late_bills"],
    ["auto_confirmed", "m1", "confirmed_automatically"],
  ])("/?attention=%s&card=<id> opens the page at the row", async (old, id, type) => {
    routeAttention({
      bills: [lateBill(1), lateBill(2)],
      auto: [
        {
          match_id: "m1", schedule_id: "s1", label: "Example Power", account_id: "a1",
          account_name: "Checking", expected_date: "2026-10-01", expected_amount: "-50.00",
          posted_date: "2026-10-02", posted_amount: "-51.00", posted_description: null,
          variance: "-1.00", rule: "within", decided_at: "2026-10-02T12:00:00Z",
        },
      ],
    });
    app(`/?attention=${old}&card=${id}`);
    await waitFor(() =>
      expect(screen.getByTestId("where").textContent).toBe(`/needs-attention?type=${type}&card=${id}`),
    );
    await waitFor(() => expect(scrolledTo()).toEqual([document.getElementById(`attention-card-${id}`)]));
  });

  it("/?attention=review without an account opens the whole page, as it used to", async () => {
    routeAttention({
      counts: { uncategorized: 1, reconciliation_adjustments: 1 },
      review: {
        ...emptyReview,
        accounts: [reviewAccount({ uncategorized: 1, reconciliation_adjustments: 1, total: 2 })],
      },
    });
    app("/?attention=review");
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/needs-attention"));
    for (const name of ["Uncategorized transactions", "Reconciliation adjustments"])
      expect(await screen.findByRole("region", { name })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Needs attention 2" })).toHaveAttribute("aria-selected", "true");
  });

  it("attentionRedirect forwards review links to the register and the rest to the page", () => {
    const at = (q: string) => attentionRedirect(new URLSearchParams(q));
    expect(at("attention=review&account=a1")).toBe("/accounts/a1?needs_review=true");
    expect(at("attention=match&card=m-1")).toBe("/needs-attention?type=match&card=m-1");
    expect(at("attention=review")).toBe("/needs-attention?type=review");
    expect(at("attention=feed&account=a1")).toBe("/accounts/a1?feed_settings=1");
    // A stale prices item's link (#1457): the account's Holdings tab.
    expect(at("attention=holdings&account=a1")).toBe("/accounts/a1?tab=holdings");
    // Other uncategorized transactions' link (#796): the Transactions page,
    // searched, on the account when it names one.
    expect(at("attention=transactions&q=category%3Auncategorized+-is%3Aneeds-review")).toBe(
      "/transactions?q=category%3Auncategorized+-is%3Aneeds-review",
    );
    expect(at("attention=transactions&q=x&account=a1&card=c")).toBe("/transactions?q=x&account=a1");
    expect(at("")).toBeNull();
  });

  it("reviewRedirect forwards review links only", () => {
    const at = (q: string) => reviewRedirect(new URLSearchParams(q));
    expect(at("attention=review&account=a1&transaction=t1")).toBe(
      "/accounts/a1?needs_review=true&transaction=t1",
    );
    expect(at("attention=review&account=a1")).toBe("/accounts/a1?needs_review=true");
    // A link to an agent's pending rows, issued before #1186: the same register view.
    expect(at("attention=review&account=a1&status=pending")).toBe("/accounts/a1?needs_review=true");
    expect(at("attention=review")).toBeNull();
    expect(at("attention=late_bills&account=a1")).toBeNull();
  });

  it("/?attention=review&account=<id>&transaction=<id> opens the register on the row", async () => {
    const row: TransactionOut = {
      id: "tx-9",
      date: "2026-11-05",
      payee: "Example Payee",
      description: "EXAMPLE BANK TEXT",
      memo: "EXAMPLE ROW",
      status: "posted",
      origin: "import",
      amount: "-12.0000",
      account_path: "assets.checking",
      category_path: "expenses.uncategorized",
      transfer_account_path: null,
      is_transfer: false,
      has_linked_originals: false,
      transfer_editable: false,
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
      opening_balance: false,
      split_unbacked: false,
      clearing_marked: false,
      created_at: "2026-11-05T12:00:00Z",
    };
    mockApi({
      "GET /categories": ok([]),
      "GET /accounts": ok([]),
      "GET /accounts/{account_id}": ok(accountOut({ id: "a1" })),
      "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
      "GET /transactions": ok({ items: [row], total: 1, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
    });
    app("/?attention=review&account=a1&transaction=tx-9");
    expect(await screen.findByText("EXAMPLE ROW")).toBeInTheDocument();
    const query = apiMock.GET.mock.calls.find(([path]) => path === "/transactions")?.[1] as {
      params: { query: Record<string, unknown> };
    };
    expect(query.params.query).toMatchObject({ account: "a1", needs_review: true });
    await waitFor(() => expect(scrolledTo()).toContain(document.getElementById("transaction-tx-9")));
  });
});

describe("Needs attention card — split entries to match (#1042)", () => {
  it("shows one small card per account with a supported combination, with Review opening the page on it", async () => {
    // Entries and rows that form no combination: the register's, not listed here (#1186).
    const waitingOnly = splitEntriesOut({ account_id: "acct-quiet", account_name: "Quiet Plan" });
    const combined = splitEntriesOut({ combinations: [combinationOut()] });
    routeAttention({
      counts: { split_entries: 1 },
      over: { "GET /merges": ok([combined, waitingOnly]) },
    });
    renderWithProviders(<NeedsAttention />);
    expect(await screen.findByText("1 combined match")).toBeInTheDocument();
    expect(apiMock.GET).toHaveBeenCalledWith("/merges", { params: { query: {} } });
    expect(screen.queryByText("Quiet Plan")).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Review split entries: Example 401(k)" })).toHaveAttribute(
      "href",
      "/needs-attention?type=split_entries&card=acct-401k",
    );
  });
});
