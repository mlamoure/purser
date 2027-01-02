import { screen, waitFor, within } from "@testing-library/react";
import { useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { components } from "../api/schema";
import { apiMock, fail, mockApi, ok, type Reply } from "../test/api";
import {
  accountOut,
  attentionSummaryOut,
  matchSuggestion,
  linkPreview,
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
import { shownText } from "../test/a11y";
import { renderWithProviders } from "../test/render";
import NeedsAttentionPage from "./NeedsAttention";
import { closeTip, focusTip } from "../test/tooltip";

type SuggestionOut = components["schemas"]["SuggestionOut"];

const schedule = (n: number): SuggestionOut =>
  transferPairSuggestion({
    id: `sched-${n}`,
    kind: "schedule",
    headline: `Bill ${n}: monthly -10.00 on Checking`,
    attention_charges: [{ date: "2026-10-01", account: "Checking", amount: "-10.00" }],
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
const tabs = () => screen.getByRole("tablist", { name: "Needs attention views" });
const tab = (name: string | RegExp) => within(tabs()).getByRole("tab", { name });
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

describe("Needs attention tabs and rows", () => {
  it("opens on what needs a decision and switches tabs by keyboard", async () => {
    busyWorld();
    const { user } = page();
    await screen.findByRole("tab", { name: "Needs attention 30" });
    expect(within(tabs()).getAllByRole("tab").map((button) => button.textContent)).toEqual([
      "Needs attention30", "Recommendations2", "Done for you",
    ]);
    expect(tab("Needs attention 30")).toHaveAttribute("aria-selected", "true");
    expect(screen.queryByRole("button", { name: /^All/ })).not.toBeInTheDocument();
    expect(sections()).toEqual(["Late bills", "Reconciliation adjustments", "Confirm matches", "Possible transfers", "Uncategorized transactions"]);
    const bills = within(screen.getByRole("region", { name: "Late bills" }));
    const dates = await bills.findAllByText("Nov 10", { selector: "time" });
    expect(dates[0]).toHaveAttribute("aria-label", "Nov 10, 2026");
    expect(dates[0]).toHaveClass("whitespace-nowrap");
    tab("Needs attention 30").focus();
    await user.keyboard("{ArrowRight}");
    expect(tab("Recommendations 2")).toHaveFocus();
    expect(tab("Recommendations 2")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("where")).toHaveTextContent("?tab=recommendations");
    expect(sections()).toEqual(["Recommended scheduled transactions", "Category rules"]);
  });

  it("shows the server’s short phrase and keeps the explanation in its help", async () => {
    routeAttention({ extra: [{
      key: "example", title: "Example", count: 1, counted: 1, level: "problem",
      short_help: "A short phrase", help: "The full explanation.",
      kinds: [], legacy_keys: [],
    }] });
    const { user } = page();
    const group = await screen.findByRole("region", { name: "Example" });
    expect(within(group).getByText("A short phrase")).toBeVisible();
    expect(within(group).queryByText("The full explanation.")).not.toBeInTheDocument();
    await user.tab();
    await user.click(within(group).getByRole("button", { name: "About Example" }));
    expect(await screen.findByRole("tooltip")).toHaveTextContent("The full explanation.");
  });

  it("shows one open line and the schedule’s charges without a detail read", async () => {
    const charge = { date: "2026-10-01", account: "Checking", amount: "-10.00", transaction_id: "charge-1" };
    const warning = "This pattern is on a loan or investment account.";
    const price = /Recent amount changed to/;
    routeAttention({ open: [
      {
        ...schedule(1), attention_charges: [charge],
        evidence_summary: { cadence: "monthly", count: 4, warning, price_changed: true, latest_amount: "-10.00" },
      },
      { ...schedule(2), attention_charges: [charge] },
      { ...schedule(3), attention_charges: [] },
    ] });
    const { user } = page("/needs-attention?tab=recommendations");
    const first = await screen.findByRole("button", { name: "Bill 1" });
    const second = screen.getByRole("button", { name: "Bill 2" });
    expect(screen.getAllByRole("button", { name: "Create scheduled transaction" })).toHaveLength(3);
    expect(screen.getByText("Bill 3")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Bill 3" })).not.toBeInTheDocument();
    expect(screen.getByText(warning)).toBeVisible();
    expect(screen.getByText(price)).toBeVisible();
    expect(first).toHaveAttribute("aria-expanded", "false");
    first.focus();
    await user.keyboard("{Enter}");
    expect(first).toHaveAttribute("aria-expanded", "true");
    const details = within(screen.getByRole("region", { name: "Bill 1" }));
    expect(details.getByText("Checking")).toBeVisible();
    expect(details.getByText(warning)).toBeVisible();
    expect(details.getByText(price)).toBeVisible();
    expect(details.getByText("The latest 1 of 4 occurrences")).toBeVisible();
    expect(details.getByRole("link")).toHaveAttribute("href", "/selection?id=charge-1");
    expect(screen.queryByText(/pattern strength|checked 4 times|creates an active/i)).not.toBeInTheDocument();
    await user.click(second);
    expect(second).toHaveAttribute("aria-expanded", "true");
    expect(first).toHaveAttribute("aria-expanded", "false");
    expect(apiMock.GET.mock.calls.some(([path]) => path === "/suggestions/{suggestion_id}")).toBe(false);
    await user.click(screen.getByRole("button", { name: "More actions for Bill 1" }));
    expect(screen.getByRole("menuitem", { name: "Never for this payee" })).toHaveAccessibleDescription(
      "Also suppresses future patterns for this account and payee.",
    );
  });

  it("opens the empty first tab with shortcuts for both other counts and keeps the older footer", async () => {
    routeAttention({
      open: [schedule(1)], counts: { uncategorized: 12, confirmed_automatically: 4 },
      recent: 0,
      over: { "GET /transactions/review-batch": ok({
        rows: [], total: 0, remaining: 0,
        older: { count: 12, q: "category:uncategorized is:needs-review status:pending,posted date:<2026-08-19" },
      }) },
    });
    const { user } = page();
    expect(await screen.findByText("Nothing needs your attention")).toBeVisible();
    expect(tab("Needs attention")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("button", { name: "4 confirmed for you in the last 7 days" })).toBeVisible();
    expect(screen.getByText(/12 older transactions have no category/)).toBeVisible();
    const empty = within(screen.getByRole("tabpanel", { name: "Needs attention" }));
    expect(empty.queryByText("Payee")).not.toBeInTheDocument();
    expect(empty.queryByRole("heading", { name: "Uncategorized transactions" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "1 recommendation" }));
    expect(tab("Recommendations 1")).toHaveAttribute("aria-selected", "true");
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
    expect(within(section).getByRole("button", { name: "About Category rules" })).toBeVisible();
  });

  it.each([
    { kind: "split", card: splitSuggestion(), name: "EXAMPLE PAYROLL", never: "Never for this payee",
      scope: "this account and payee", answer: "Reject this one", rejectScope: "exact" },
    { kind: "trade rule", card: tradeRule(), name: "Example Brokerage", never: "Never for this account",
      scope: "this account", answer: "Never for this account", rejectScope: "counterparty" },
  ])("opens the $kind rejection choices and their explanation together", async ({ card, name, never, scope, answer, rejectScope }) => {
    routeAttention({
      open: [card],
      over: {
        "GET /accounts": ok([accountOut({ id: "acct-b", name: "Example Brokerage", path: "assets.broker", type: "brokerage" })]),
        "GET /categories": ok([]),
        "POST /suggestions/{suggestion_id}/decide": ok({ suggestion: { ...card, status: "rejected" } }),
      },
    });
    const { user } = page("/needs-attention?type=category_rules");
    const line = await screen.findByRole("button", { name });
    expect(line).toHaveAttribute("aria-expanded", "false");
    await user.click(screen.getByRole("button", { name: `More actions for ${name}` }));
    await user.click(screen.getByRole("menuitem", { name: "Reject" }));
    expect(apiMock.POST).not.toHaveBeenCalled();
    expect(line).toHaveAttribute("aria-expanded", "true");
    const panel = within(screen.getByRole("region", { name }));
    expect(panel.getByText(`Reject this one remembers this pattern. ${never} also suppresses future patterns for ${scope}. Neither changes bank transactions.`))
      .toBeVisible();
    expect(panel.getByRole("button", { name: "Reject this one" })).toBeVisible();
    expect(panel.getByRole("button", { name: never })).toBeVisible();
    await user.click(panel.getByRole("button", { name: answer }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: card.id } }, body: { decision: "reject", reject_scope: rejectScope },
    });
    expect(await screen.findByText(rejectScope === "exact" ? "Rejected." : "Hidden.")).toBeVisible();
    expect(panel.queryByRole("button", { name: never })).not.toBeInTheDocument();
  });

  it("marks a draft rule’s activation question while another line stays open", async () => {
    const card = tradeRule();
    let finish!: (reply: Reply) => void;
    const response = new Promise<Reply>((resolve) => { finish = resolve; });
    routeAttention({
      open: [card, splitSuggestion()],
      over: {
        "GET /accounts": ok([accountOut({ id: "acct-b", name: "Example Brokerage", path: "assets.broker", type: "brokerage" })]),
        "GET /categories": ok([]),
        "POST /suggestions/{suggestion_id}/decide": () => response,
      },
    });
    const { user } = page("/needs-attention?type=category_rules");
    const line = await screen.findByRole("button", { name: "Example Brokerage" });
    expect(line).toHaveAttribute("aria-expanded", "false");
    await user.click(screen.getByRole("button", { name: "Create draft rule" }));
    const other = screen.getByRole("button", { name: "EXAMPLE PAYROLL" });
    await user.click(other);
    finish(ok({ suggestion: { ...card, status: "accepted" }, rule: ruleOut(), projected_matches: 3 }));
    expect(await screen.findByText("Question waiting")).toBeVisible();
    expect(other).toHaveAttribute("aria-expanded", "true");
    expect(line).toHaveAttribute("aria-expanded", "false");
    await user.click(line);
    const panel = within(await screen.findByRole("region", { name: "Example Brokerage" }));
    expect(panel.getByText("Activate this rule to mark new bank transactions as securities trades?")).toBeVisible();
    expect(panel.getByText("Would mark 3 rows now")).toBeVisible();
    expect(panel.getByRole("button", { name: "Activate" })).toBeVisible();
    await user.click(panel.getByRole("button", { name: "Leave as draft" }));
    expect(await screen.findByText("Left as draft.")).toBeVisible();
    await user.click(line);
    expect(screen.queryByText("Question waiting")).not.toBeInTheDocument();
  });

  it("shows a schedule change as its own optional type without a bulk action", async () => {
    routeAttention({
      open: [schedule(0), transferLinkSuggestion({
        id: "schedule-change-1", kind: "schedule_update", source: "agent",
        headline: "Proposed schedule change for Example Supply",
        draft: { schedule_id: "sched-0", current: { match_days: 3 }, proposed: { match_days: 5 } },
        evidence_summary: { note: "Payments arrived later." },
      })],
      over: { "GET /categories": ok([]) },
    });
    page("/needs-attention?type=schedule_changes");
    const group = await screen.findByRole("region", { name: "Proposed schedule changes" });
    expect(await within(group).findByRole("button", { name: "Apply changes" })).toBeInTheDocument();
    expect(within(group).queryByRole("button", { name: "Dismiss all" })).not.toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Needs attention" })).toBeInTheDocument();
  });

  it("opens an old key's type, loads pages until the card shows and scrolls to it", async () => {
    routeAttention({ open: Array.from({ length: 25 }, (_, n) => schedule(n)) });
    page("/needs-attention?type=schedule&card=sched-22");
    expect(await screen.findByRole("button", { name: "Bill 22" })).toHaveAttribute("aria-expanded", "true");
    await waitFor(() => expect(scrolled.mock.contexts).toContain(document.getElementById("attention-card-sched-22")));
    expect(suggestionCalls(apiMock.GET).map((q) => q.offset)).toEqual([0, 10, 20]);
    // The URL names the type by its own key.
    await waitFor(() =>
      expect(screen.getByTestId("where").textContent).toBe(
        "/needs-attention?type=recommended_schedules&card=sched-22",
      ),
    );
  });

  it("files a category on the line, keeps the replacement editable, and leaves splits in the register", async () => {
    const row = (id: string, name: string, split = false): components["schemas"]["ReviewBatchRow"] => ({
      id, payee: name, account: "assets.checking", account_name: "Checking", account_id: "a1", currency: "USD",
      date: "2026-11-11", description: null, amount: "-25.00", status: "posted", reason: "uncategorized",
      category: "expenses.uncategorized", is_split: split,
    });
    let open = [
      row("tx-2", "Example Split", true), row("tx-1", "Example Market"),
      ...Array.from({ length: 25 }, (_, i) => row(`extra-${i}`, `Extra Market ${i}`, true)),
    ];
    let release: (() => void) | undefined;
    routeAttention({
      review: { ...emptyReview, accounts: [reviewAccount({ reconciliation_adjustments: 1, total: 1 })] },
      over: {
        "GET /attention/summary": () => ok(attentionSummaryOut({ counts: { uncategorized: open.length, reconciliation_adjustments: 1 } })),
        "GET /transactions/review-batch": async () => {
          if (open.length === 26 && !release) await new Promise<void>((resolve) => { release = resolve; });
          return ok({
            rows: open.slice(0, 25), total: open.length, remaining: open.length - 25,
            older: { count: 0, q: "" },
          });
        },
        "GET /categories": ok([
          accountOut({ path: "expenses.food", name: "Food", is_virtual: true, type: "category_expense" }),
          accountOut({ path: "expenses.supplies", name: "Supplies", is_virtual: true, type: "category_expense" }),
        ]),
        "PATCH /transactions/{tx_id}": ({ body, params }) => {
          open = open.filter((item) => item.id !== params?.path?.tx_id);
          return ok({ id: "tx-9-saved", category_path: (body as { category: string }).category });
        },
      },
    });
    const { user } = page();
    const picker = await screen.findByRole("combobox", { name: "Category for Example Market" });
    expect(screen.queryByRole("combobox", { name: "Category for Example Split" })).not.toBeInTheDocument();
    const split = document.getElementById("attention-card-tx-2")!;
    expect(within(split).getByRole("link", { name: "Open in register" })).toHaveAttribute("href", "/accounts/a1?transaction=tx-2");
    await within(picker).findByRole("option", { name: "Food" });
    const more = screen.getByRole("button", { name: "Show 2 more" });
    await user.selectOptions(picker, "expenses.food");
    await waitFor(() => expect(picker).toHaveValue("expenses.food"));
    await waitFor(() => expect(more).toBeDisabled());
    release!();
    expect(await screen.findByRole("button", { name: "Show 1 more" })).toBeEnabled();
    await waitFor(() => expect(tab("Needs attention 27")).toBeVisible());
    const lines = screen.getByRole("region", { name: "Uncategorized transactions" }).querySelectorAll("[data-attention-line]");
    expect([...lines].slice(0, 2).map((line) => line.id)).toEqual(["attention-card-tx-2", "attention-card-tx-9-saved"]);
    expect(apiMock.PATCH).toHaveBeenCalledWith("/transactions/{tx_id}", {
      params: { path: { tx_id: "tx-1" } }, body: { category: "expenses.food", account: "assets.checking" },
    });
    await user.selectOptions(picker, "expenses.supplies");
    await waitFor(() => expect(picker).toHaveValue("expenses.supplies"));
    expect(apiMock.PATCH).toHaveBeenLastCalledWith("/transactions/{tx_id}", {
      params: { path: { tx_id: "tx-9-saved" } }, body: { category: "expenses.supplies", account: "assets.checking" },
    });
    expect(screen.getByRole("link", { name: "Open in register: Checking" })).toBeVisible();
  });

  it("keeps the review heading when the last recent transaction is filed", async () => {
    let filed = false;
    const row = { id: "tx-1", payee: "Example Market", account: "assets.checking", account_name: "Checking",
      date: "2026-11-11", amount: "-25.00", status: "posted", reason: "uncategorized",
      category: "expenses.uncategorized", is_split: false };
    routeAttention({
      over: {
        "GET /attention/summary": () => ok(attentionSummaryOut({ counts: { uncategorized: filed ? 1 : 2 }, recent: filed ? 0 : 1 })),
        "GET /transactions/review-batch": () => ok({ rows: filed ? [] : [row], total: filed ? 0 : 1,
          remaining: 0, older: { count: 1, q: "date:<2026-09-01" } }),
        "GET /categories": ok([accountOut({ path: "expenses.food", name: "Food", is_virtual: true, type: "category_expense" })]),
        "PATCH /transactions/{tx_id}": () => {
          filed = true;
          return ok({ id: "tx-2", category_path: "expenses.food" });
        },
      },
    });
    const { user } = page();
    const picker = await screen.findByRole("combobox", { name: "Category for Example Market" });
    await within(picker).findByRole("option", { name: "Food" });
    await user.selectOptions(picker, "expenses.food");
    expect(await screen.findByText("Nothing needs your attention")).toBeVisible();
    expect(screen.getByRole("heading", { name: "Uncategorized transactions" })).toBeVisible();
    expect(picker).toHaveValue("expenses.food");
    expect(screen.getByRole("link", { name: "Show in Transactions" })).toBeVisible();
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
    expect(within(other).getByText("Jan 2, 2019–Dec 30, 2025")).toBeVisible();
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
    await user.click(await within(other).findByRole("button", { name: "More actions for Other uncategorized transactions" }));
    await user.click(await screen.findByRole("menuitem", { name: "Don't show this again" }));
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
    expect(within(section).getByText("Checking · $11.40 more (10%) · 1 day late")).toBeVisible();
    await user.click(within(section).getByRole("button", { name: "Send to review" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/matching/{match_id}/review", { params: { path: { match_id: "mt-1" } } });
  });

  it("lists a row attached to a split line beside them, newest first, with Undo (#627)", async () => {
    let undone = false;
    const attached = {
      suggestion_id: "s-auto", split_transaction_id: "tx-split", label: "EXAMPLE PAYROLL",
      account_id: "a5", account_name: "Example 401(k)", line_target: "[assets.retirement]",
      split_date: "2026-11-24", posted_date: "2026-11-26", posted_amount: "600.00", rows: 1,
      decided_at: "2026-11-26T09:00:00Z",
    };
    routeAttention({
      auto: [
        {
          match_id: "mt-1", schedule_id: "sch-1", label: "Example Power", account_id: "a1",
          account_name: "Checking", expected_date: "2026-11-10", expected_amount: "-120.00",
          posted_date: "2026-11-11", posted_amount: "-131.40", posted_description: "EXAMPLE POWER",
          variance: "-11.40", rule: "any", decided_at: "2026-11-11T08:00:00Z",
        },
      ],
      attached: [attached],
      over: {
        "GET /suggestions/attached-automatically": () => ok(undone ? [] : [attached]),
        "POST /suggestions/{suggestion_id}/undo": () => {
          undone = true;
          return ok(splitBackingSuggestion({ status: "rejected" }));
        },
      },
    });
    const { user, queryClient } = page("/needs-attention?type=confirmed_automatically");
    const section = await screen.findByRole("region", { name: "Confirmed automatically" });
    await within(section).findByText("EXAMPLE PAYROLL");
    const items = [...section.querySelectorAll("[data-attention-line]")] as HTMLElement[];
    expect(items[0]).toHaveTextContent("EXAMPLE PAYROLL");
    expect(items[0]).toHaveTextContent(
      "Example 401(k) · matched to the split of Nov 24, 2026",
    );
    expect(items[1]).toHaveTextContent("Example Power");
    await user.click(within(items[0]).getByRole("button", { name: "Undo" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/undo", {
      params: { path: { suggestion_id: "s-auto" } },
    });
    await waitFor(() => expect(queryClient.getQueryData(["auto-confirmed", ""])).toEqual([
      expect.objectContaining({ kind: "rule" }),
    ]));
    expect([...section.querySelectorAll("[data-attention-line]")].map((line) => line.id)).toEqual([
      "attention-card-s-auto", "attention-card-mt-1",
    ]);
    expect(items[0]).toHaveTextContent("Match undone");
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
    const paired = [
      { ...expense, attention_competitor: { suggestion_id: pay.id, match_id: "match-pay", source_match_id: "match-expense", draft: pay.draft } },
      { ...pay, attention_competitor: { suggestion_id: expense.id, match_id: "match-expense", source_match_id: "match-pay", draft: expense.draft } },
    ];
    const ordinary = matchSuggestion({ id: "m-ordinary", draft: { ...matchSuggestion().draft, label: "Example Power" } });
    const tail = matchSuggestion({ id: "m-tail", draft: { ...matchSuggestion().draft, label: "Example Water" } });
    let decided = false;
    let confirmed = false;
    let returned = false;
    routeAttention({
      open: [expense, pay, ordinary, tail],
      over: {
        "GET /attention/summary": () => ok(attentionSummaryOut({ kinds: { match: (confirmed ? 0 : 2) + (decided ? 1 : 2) } })),
        "GET /suggestions": () => {
          const matches = confirmed ? [] : returned
            ? [
              { ...expense, id: "returned-expense", draft: { ...expense.draft, reason: "returned", posted_id: "b-expense" } },
              { ...pay, id: "returned-pay", draft: { ...pay.draft, reason: "returned", posted_id: "b-payroll" } },
            ]
            : paired;
          return ok([...matches, ...(decided ? [] : [ordinary]), tail]);
        },
        "POST /suggestions/{suggestion_id}/decide": () => {
          decided = true;
          return ok({ suggestion: { ...ordinary, status: "accepted" } });
        },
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
    const { user, queryClient } = page("/needs-attention?type=payment_variations");
    const pair = await screen.findByRole("button", { name: "Northwind · Expenses & Paycheck" });
    expect(apiMock.GET.mock.calls.some(([path]) => path === "/matching/competing-proposal/{suggestion_id}")).toBe(false);
    expect(pair).toHaveAttribute("aria-expanded", "false");
    const ordinaryLine = (await screen.findByRole("button", { name: /^Example Power/ })).closest<HTMLElement>("[data-attention-line]")!;
    await user.click(within(ordinaryLine).getByRole("button", { name: "Confirm match" }));
    expect(await within(ordinaryLine).findByText("Confirmed.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Confirm both" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Compare bank transactions" }));
    expect(pair).toHaveAttribute("aria-expanded", "true");
    const row = pair.closest<HTMLElement>("[data-attention-line]")!;
    const card = within(row.querySelector("article")!);
    expect(card.getAllByText("2 possible pairings")).toHaveLength(1);
    expect(card.getByText(/Two bank transactions could fit these entries/)).toBeVisible();
    expect(card.queryByRole("button", { name: "Confirm match" })).not.toBeInTheDocument();
    await user.click(card.getByText("Review matches individually"));
    expect(await card.findAllByRole("button", { name: "Not this one" })).toHaveLength(2);
    await user.click(card.getByText("Review matches individually"));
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
    await user.click(pair);
    expect(within(row).getByText("Question waiting")).toBeVisible();
    await user.click(pair);
    expect(within(row).getByLabelText("Also match this bank text next time")).toHaveValue("PAYROLL");
    await user.click(within(row).getByRole("button", { name: "No thanks" }));
    await user.click(pair);
    expect(within(row).queryByText("Question waiting")).not.toBeInTheDocument();
    await waitFor(() => expect(queryClient.getQueryData(["suggestions", "match", "", "oldest", 10, "payment_variations"]))
      .toMatchObject({ pages: [[{ id: tail.id }]] }));
    const section = screen.getByRole("region", { name: "Confirm matches" });
    expect([...section.querySelectorAll("[data-attention-line]")].map((line) => line.id)).toEqual([
      "attention-card-m-expense", "attention-card-m-ordinary", "attention-card-m-tail",
    ]);
    expect(apiMock.POST).toHaveBeenCalledWith("/matching/confirm-proposals", {
      body: { suggestion_ids: [expense.id, pay.id], match_ids: ["match-expense", "match-pay"], swapped: true },
    });
    await user.click(within(row).getAllByRole("button", { name: "Undo" })[0]);
    expect(apiMock.POST).toHaveBeenCalledWith("/matching/undo-proposals", {
      body: { match_ids: ["confirmed-expense", "confirmed-pay"] },
    });
    expect(await screen.findAllByRole("button", { name: "Confirm match" })).toHaveLength(3);
  });

  it.each([
    {
      followUp: "update the schedule",
      offer: { price_change_offer: { schedule_id: "sch-1", from_amount: "-180.00", to_amount: "-95.00" } },
      question: "Change City Utilities from -$180.00 to -$95.00?",
      answers: ["Update the schedule", "No thanks"],
      moveToAnother: true,
    },
    {
      followUp: "choose a tolerance",
      offer: { amount_match_offer: { schedule_id: "sch-1", suggested_percent: 5 } },
      question: "Confirm City Utilities automatically from now on?",
      answers: ["Within 5%", "Any amount", "No thanks"],
      moveToAnother: false,
    },
  ])("keeps the selected line when a match asks to $followUp", async ({ offer, question, answers, moveToAnother }) => {
    const match = matchSuggestion();
    const other = matchSuggestion({ id: "other", draft: { ...match.draft, label: "Example Water" } });
    let open = [match, other];
    let finish!: () => void;
    routeAttention({
      open,
      over: {
        "GET /attention/summary": () => ok(attentionSummaryOut({ kinds: { match: open.length } })),
        "GET /suggestions": () => ok(open),
        "POST /suggestions/{suggestion_id}/decide": () => new Promise<Reply>((resolve) => {
          finish = () => {
            open = [other];
            resolve(ok({ suggestion: { ...match, status: "accepted" }, ...offer }));
          };
        }),
      },
    });
    const { user } = page();
    const line = await screen.findByRole("button", { name: /^City Utilities/ });
    const row = within(line.closest<HTMLElement>("[data-attention-line]")!);
    const otherLine = screen.getByRole("button", { name: /^Example Water/ });
    if (!moveToAnother) await user.click(line);
    await user.click(row.getByRole("button", { name: "Confirm match" }));
    if (moveToAnother) await user.click(otherLine);
    finish();
    expect(await row.findByText("Confirmed.")).toBeVisible();
    if (moveToAnother) {
      expect(line).toHaveAttribute("aria-expanded", "false");
      expect(otherLine).toHaveAttribute("aria-expanded", "true");
      expect(row.getByText("Question waiting")).toBeVisible();
      await user.click(line);
    }
    expect(line).toHaveAttribute("aria-expanded", "true");
    const panel = within(await screen.findByRole("region", { name: /^City Utilities/ }));
    expect(panel.getByText(question)).toBeVisible();
    for (const label of answers) expect(panel.getByRole("button", { name: label })).toBeVisible();
    await user.click(panel.getByRole("button", { name: "No thanks" }));
    await user.click(line);
    expect(row.queryByText("Question waiting")).not.toBeInTheDocument();
    await user.click(line);
    expect(panel.queryByText(question)).not.toBeInTheDocument();
  });

  it("marks the question after picking the correct bank transaction", async () => {
    const match = matchSuggestion();
    const other = matchSuggestion({ id: "other", draft: { ...match.draft, label: "Example Water" } });
    let finish!: (reply: Reply) => void;
    const response = new Promise<Reply>((resolve) => { finish = resolve; });
    routeAttention({
      open: [match, other],
      over: {
        "POST /suggestions/{suggestion_id}/decide": ok({ suggestion: { ...match, status: "rejected" } }),
        "GET /transactions": ok({
          items: [{ id: "bank-replacement", date: "2026-07-20", payee: "City Utilities", amount: "-180.00" }],
          next_cursor: null,
        }),
        "POST /matching/match": () => response,
      },
    });
    const { user } = page();
    const line = await screen.findByRole("button", { name: /^City Utilities/ });
    const row = within(line.closest<HTMLElement>("[data-attention-line]")!);
    await user.click(row.getByRole("button", { name: "Not this one" }));
    await user.click(await row.findByRole("button", { name: "Pick the right one" }));
    await user.click(await row.findByRole("button", { name: /Jul 20, 2026/ }));
    const otherLine = screen.getByRole("button", { name: /^Example Water/ });
    await user.click(otherLine);
    finish(ok({ bank_text: { schedule_id: "sch-1", accepted: false, offer: "CTY WTR UTIL" } }));
    expect(await row.findByText("Question waiting")).toBeVisible();
    expect(otherLine).toHaveAttribute("aria-expanded", "true");
    await user.click(line);
    expect(row.getByLabelText("Also match this bank text next time")).toHaveValue("CTY WTR UTIL");
  });

  it("keeps only the bank-text offer from bulk-confirming matches with small differences (#705)", async () => {
    const small = (id: string, posted: string) => matchSuggestion({
      id, draft: { ...matchSuggestion().draft, label: `Example Bill ${id}`, posted_amount: posted },
    });
    const first = small("m-1", "-183.00");
    const second = small("m-2", "-178.00");
    routeAttention({
      open: [first, second, matchSuggestion({ id: "m-3" })],
      over: {
        "POST /suggestions/{suggestion_id}/decide": ({ params }) => params?.path?.suggestion_id === first.id
          ? ok({
            suggestion: { ...first, status: "accepted" },
            price_change_offer: { schedule_id: "sch-1", from_amount: "-180.00", to_amount: "-183.00" },
            amount_match_offer: { schedule_id: "sch-1", suggested_percent: 5 },
          })
          : ok({
            suggestion: { ...second, status: "accepted" },
            match: { bank_text: { schedule_id: "sch-2", accepted: false, offer: "EXAMPLE BILL" } },
          }),
      },
    });
    const { user } = page("/needs-attention?type=payment_variations");
    await user.click(await screen.findByRole("button", { name: "Confirm 2 with small differences" }));
    const decided = apiMock.POST.mock.calls
      .filter(([path]) => path === "/suggestions/{suggestion_id}/decide")
      .map(([, init]) => (init as { params: { path: { suggestion_id: string } } }).params.path.suggestion_id);
    expect(decided).toEqual(["m-1", "m-2"]);
    expect(await screen.findByText("Question waiting")).toBeVisible();
    await user.click(screen.getByRole("button", { name: /^Example Bill m-1/ }));
    const firstPanel = within(screen.getByRole("region", { name: /^Example Bill m-1/ }));
    expect(firstPanel.queryByRole("button", { name: "Update the schedule" })).not.toBeInTheDocument();
    expect(firstPanel.queryByRole("button", { name: /Within 5%|Any amount/ })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^Example Bill m-2/ }));
    expect(screen.getByLabelText("Also match this bank text next time")).toHaveValue("EXAMPLE BILL");
    expect(screen.queryByText("Question waiting")).not.toBeInTheDocument();
  });

  it("leaves a card with a category chosen out of the bulk confirm (#1836)", async () => {
    const cards = ["-183.00", "-178.00", "-182.00"].map((posted, i) =>
      matchSuggestion({
        id: `m-${i}`,
        draft: { ...matchSuggestion().draft, label: `Bill ${i}`, expected_id: `e-${i}`, posted_id: `t-${i}`, posted_amount: posted },
      }),
    );
    const proposal = {
      id: "p-1", expected_id: "e-1", posted_id: "t-1", schedule_name: "Bill 1",
      recorded_lines: [{ target: "expenses.fees", amount: "-178.00", difference: "2.00", scheduled_amount: "-180.00" }],
      difference_placement: {
        amount: "2.00", more: false, against: "scheduled", goes: "line", target: "expenses.fees",
        scheduled_amount: "-180.00", new_amount: "-178.00", can_change: true, can_keep: true,
      },
    };
    routeAttention({
      open: cards,
      over: {
        "GET /matching/proposed": ok([proposal]),
        "GET /matching/{match_id}/preview": ok(proposal),
        "GET /categories": ok([{ path: "expenses.power", name: "Power" }, { path: "expenses.fees", name: "Fees" }]),
        "POST /suggestions/{suggestion_id}/decide": ok({ suggestion: matchSuggestion({ status: "accepted" }) }),
      },
    });
    const { user } = page("/needs-attention?type=payment_variations");
    expect(await screen.findByRole("button", { name: "Confirm 3 with small differences" })).toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: /^Bill 1/ }));
    await user.click(await screen.findByRole("button", { name: "Change" }));
    await user.selectOptions(await screen.findByRole("combobox", { name: "Category for the difference" }), "expenses.power");
    await user.click(await screen.findByRole("button", { name: "Confirm 2 with small differences" }));
    const decided = apiMock.POST.mock.calls
      .filter(([path]) => path === "/suggestions/{suggestion_id}/decide")
      .map(([, init]) => (init as { params: { path: { suggestion_id: string } } }).params.path.suggestion_id);
    expect(decided).toEqual(["m-0", "m-2"]);
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("combobox", { name: "Category for the difference" })).not.toBeInTheDocument();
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
    expect(suggestionCalls(apiMock.GET)).toContainEqual({ kind: "transfer_pair", limit: 10, offset: 0, sort: "oldest", attention: true, account: "a1" });
    await user.selectOptions(screen.getByLabelText("Suggestion order"), "confidence");
    await waitFor(() =>
      expect(suggestionCalls(apiMock.GET)).toContainEqual({ kind: "transfer_pair", limit: 10, offset: 0, sort: "confidence", attention: true, account: "a1" }),
    );
  });

  it("lists the bank logins that need the person, each with what to do (#688)", async () => {
    routeAttention({
      counts: { bank_connections: 3 },
      over: { "GET /connections/inventory": ok(bankLoginsInventory()) },
    });
    page();
    const section = await screen.findByRole("region", { name: "Bank connections" });
    expect(tab("Needs attention 3")).toBeVisible();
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
      await within(section).findByText("Files to Card, which is closed"),
    ).toBeInTheDocument();
    expect(section.querySelectorAll("[data-attention-line]")).toHaveLength(1);
    expect(within(section).getByRole("link", { name: "Rules" })).toHaveAttribute("href", "/settings/rules");
  });

  it("names each account's holdings on an old price, with Record price and Open holdings (#1457)", async () => {
    const stale = portfolioAccountOut({
      account_id: "acct-plan",
      name: "Example Plan",
      lines: [
        { ...portfolioAccountOut().lines[0], symbol: "EXCIT", market_value: "120.0000", price_as_of: "2026-10-01", stale_price: true },
        { ...portfolioAccountOut().lines[0], symbol: "EXNEXT", stale_price: true },
        { ...portfolioAccountOut().lines[1], symbol: "EXFRESH", stale_price: false },
      ],
    });
    const current = portfolioAccountOut({ account_id: "acct-fresh", name: "Example Brokerage" });
    const posted: unknown[] = [];
    routeAttention({
      counts: { stale_prices: 1 },
      over: {
        "GET /holdings/portfolio": () => ok(portfolioOut([current, posted.length
          ? { ...stale, lines: stale.lines.slice(1) } : stale])),
        "POST /prices": ({ body }) => {
          posted.push(body);
          return ok({ symbol: "EXCIT", date: "2026-11-17", close: "31.00", previous: null, accounts_reprojected: 1, feed_accounts_revalued: 0 });
        },
      },
    });
    const { user, queryClient } = page("/needs-attention?type=stale_prices&card=acct-plan");
    const section = await screen.findByRole("region", { name: "Stale prices" });
    expect(await within(section).findAllByText("Example Plan")).toHaveLength(2);
    expect(within(section).queryByText("Example Brokerage")).not.toBeInTheDocument();
    expect(within(section).queryByText("EXFRESH")).not.toBeInTheDocument();
    expect(within(section).getByText(/EXCIT · valued at the price of/)).toBeInTheDocument();
    expect(within(section).getAllByRole("link", { name: "Open holdings: Example Plan" })[0]).toHaveAttribute(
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
    await waitFor(() => expect(queryClient.getQueryData(["holdings-portfolio", {}]))
      .toMatchObject({ accounts: [current, { ...stale, lines: stale.lines.slice(1) }] }));
    await waitFor(() => expect(within(section).queryByRole("form")).not.toBeInTheDocument());
    const rows = [...section.querySelectorAll("[data-attention-line]")];
    expect(rows.map((row) => row.id)).toEqual(["attention-card-acct-plan", "attention-card-acct-plan/EXNEXT"]);
    expect(rows[0]).toHaveTextContent("Price recorded");
    expect(rows[1]).toHaveTextContent("EXNEXT");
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
    expect(within(section).queryByText(/no heading for yet/)).not.toBeInTheDocument();
    expect(within(section).getByRole("button", { name: "About Loyalty offer" })).toBeVisible();
    expect(tab("Needs attention 2")).toBeVisible();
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
    expect(await screen.findByRole("button", { name: "Bill 9" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Bill 10" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Show 10 more of 20" }));
    expect(await screen.findByRole("button", { name: "Bill 19" })).toBeInTheDocument();
    expect(suggestionCalls(apiMock.GET)).toEqual([
      { kind: "schedule", limit: 10, offset: 0, sort: "oldest", attention: true },
      { kind: "schedule", limit: 10, offset: 10, sort: "oldest", attention: true },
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
    const { user } = page("/needs-attention?tab=recommendations");
    const schedules = await screen.findByRole("region", { name: "Recommended scheduled transactions" });
    await within(schedules).findByRole("button", { name: "Bill 0" });

    // Only the two Recommendations types of cards offer it.
    const rules = screen.getByRole("region", { name: "Category rules" });
    expect(within(rules).getByRole("button", { name: "Dismiss all" })).toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Other uncategorized transactions" })).queryByRole("button", { name: "Dismiss all" })).toBeNull();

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
    expect(within(schedules).queryByRole("button", { name: "Bill 0" })).toBeNull();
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
    await within(schedules).findByRole("button", { name: "Bill 0" });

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
    let open = [matchSuggestion({ id: "m-1" }), matchSuggestion({ id: "m-2" })];
    routeAttention({ open });
    mockApi({
      "GET /attention/summary": () => ok(attentionSummaryOut({ kinds: { match: open.length } })),
      "GET /suggestions": (init) => ok(open.filter((s) => s.kind === init.params?.query?.kind)),
      "POST /suggestions/{suggestion_id}/decide": () => {
        open = open.slice(0, 1);
        return ok({ suggestion: matchSuggestion({ id: "m-2", status: "accepted" }) });
      },
    });
    const { user, queryClient } = page();
    const section = await screen.findByRole("region", { name: "Confirm matches" });
    const confirms = await within(section).findAllByRole("button", { name: "Confirm match" });
    await user.click(confirms[1]);
    const result = await screen.findByText("Confirmed.");
    await waitFor(() => expect(suggestionCalls(apiMock.GET).length).toBeGreaterThan(1));
    const lines = () => [...section.querySelectorAll("[data-attention-line]")];
    expect(lines().map((line) => line.id)).toEqual(["attention-card-m-1", "attention-card-m-2"]);
    expect(lines()[1]).toContainElement(result);
    await user.click(within(lines()[1] as HTMLElement).getByRole("button", { name: /^City Utilities/ }));
    expect(within(lines()[1] as HTMLElement).getByText("Scheduled")).toBeVisible();
    expect(within(lines()[1] as HTMLElement).getByText("Bank")).toBeVisible();
    open = [];
    await queryClient.invalidateQueries({ queryKey: ["suggestions"] });
    // The decision refreshes the summary (the app shell does it on every write).
    await queryClient.invalidateQueries({ queryKey: ["attention"] });
    await waitFor(() => expect(tab("Needs attention")).toBeInTheDocument());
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
    expect(await screen.findByText("Nothing needs your attention")).toBeVisible();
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
    expect(await screen.findByRole("tab", { name: "Needs attention 1" })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByRole("region", { name: "Late bills" })).toBeInTheDocument();
  });

  it("marks a late bill's estimated amount ≈ and its estimated date around (#1901)", async () => {
    routeAttention({
      bills: [lateBill(1), lateBill(2, { amount_estimated: true, amount_source: "Same as the last payment" }), lateBill(3, { date_estimated: true })],
    });
    page();
    await screen.findByRole("button", { name: "Example Bill 1" });
    const bills = [...screen.getByRole("region", { name: "Late bills" }).querySelectorAll("[data-attention-line]")] as HTMLElement[];
    expect(bills.map((li) => shownText(li).includes("≈"))).toEqual([false, true, false]);
    expect(await focusTip(bills[1].querySelector<HTMLElement>('span[tabindex="0"]')!)).toHaveTextContent("Same as the last payment");
    await closeTip();
    expect(bills.map((li) => /around/.test(li.textContent!))).toEqual([false, false, true]);
    expect(bills[2].querySelector("time")).toHaveAccessibleName(/^around .*\d{4}$/);
    expect(bills[2].querySelector("time")!.textContent).toMatch(/^around \w+ \d+$/);
    expect(screen.queryByText("Estimate")).toBeNull();
    expect(screen.queryByText(/verify details/)).not.toBeInTheDocument();
  });

  it("marks a proposed schedule ≈ only when its amount is an estimate (#1901)", async () => {
    const proposal = (n: number, kind: string) => ({ ...schedule(n), draft: { ...schedule(n).draft, amount_type: kind, amount: "-20.00" } });
    routeAttention({ open: [proposal(1, "fixed"), proposal(2, "estimated")] });
    page("/needs-attention?tab=recommendations");
    await screen.findAllByRole("button", { name: "Create scheduled transaction" });
    const rows = [...document.querySelectorAll<HTMLElement>("[data-attention-line]")];
    expect(rows.map((r) => shownText(r).includes("≈")).sort()).toEqual([false, true]);
  });

  it("keeps a link to Bills & income", async () => {
    routeAttention();
    page();
    expect(await screen.findByRole("link", { name: "Bills & income" })).toHaveAttribute("href", "/schedules");
    expect(screen.getByRole("heading", { level: 1, name: "Needs attention" })).toBeInTheDocument();
  });
});

describe("Needs attention page — split entries to match (#1042)", () => {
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
    const region = await screen.findByRole("region", { name: "Split entries to match" });
    expect(await within(region).findByText("EXAMPLE PLAN CONTRIBUTION")).toBeInTheDocument();
    expect(within(region).getByText("EXAMPLE PAYROLL")).toBeInTheDocument();
    expect(within(region).getByText("2 days before the bank transaction")).toBeInTheDocument();
    expect(within(region).queryByText("Quiet Plan")).not.toBeInTheDocument();
    expect(document.getElementById("attention-card-acct-401k")).toBeInTheDocument();
    // Nothing is merged, and nothing kept, from here without the review.
    expect(within(region).queryByRole("button", { name: /^(Match|Keep)/ })).not.toBeInTheDocument();
    await user.click(within(region).getByRole("button", { name: "Review: Example 401(k), Nov 16, 2026 $600.00" }));
    expect(await within(region).findByRole("heading", { name: "Match split entries on Example 401(k)" })).toBeInTheDocument();
    expect(await within(region).findByRole("checkbox", { name: /EXAMPLE PLAN CONTRIBUTION/ })).toBeChecked();
    expect(apiMock.POST).not.toHaveBeenCalled();
  });

  it("keeps a matched account before the accounts still waiting after refresh", async () => {
    const first = splitEntriesOut({ combinations: [combinationOut()] });
    const other = splitEntriesOut({ account_id: "acct-other", account_name: "Other Plan", combinations: [combinationOut()] });
    let matched = false;
    routeAttention({
      counts: { split_entries: 2 },
      over: {
        "GET /merges": ({ params }) => ok(params?.query?.account ? [first] : matched ? [other] : [first, other]),
        "POST /matching/link-preview": ok(linkPreview()),
        "POST /merges": ({ body }) => {
          const dryRun = (body as { dry_run: boolean }).dry_run;
          if (!dryRun) matched = true;
          return ok(mergeOut({ dry_run: dryRun }));
        },
      },
    });
    const { user, queryClient } = page("/needs-attention?type=split_entries");
    const region = await screen.findByRole("region", { name: "Split entries to match" });
    const firstLine = (await within(region).findByRole("button", { name: "Example 401(k)" }))
      .closest<HTMLElement>("[data-attention-line]")!;
    await user.click(within(firstLine).getByRole("button", { name: /^Review$/ }));
    await user.click(await within(firstLine).findByRole("button", { name: "Preview" }));
    await user.click(await within(firstLine).findByRole("button", { name: /^Match$/ }));
    await waitFor(() => expect(queryClient.getQueryData(["merges", ""])).toEqual([other]));
    expect([...region.querySelectorAll("[data-attention-line]")].map((line) => line.id)).toEqual([
      "attention-card-acct-401k", "attention-card-acct-other",
    ]);
    expect(firstLine).toHaveTextContent("Matched 2 split entries.");
  });

  it("passes the account filter to the read", async () => {
    routeAttention({
      counts: { split_entries: 1 },
      over: { "GET /merges": ok([]), "GET /accounts": ok([accountOut({ id: "acct-401k", name: "Example 401(k)" })]) },
    });
    const { user } = page("/needs-attention?type=split_entries");
    await screen.findByRole("heading", { name: "Split entries to match" });
    await user.selectOptions(await screen.findByLabelText("Account"), "acct-401k");
    await waitFor(() =>
      expect(apiMock.GET).toHaveBeenCalledWith("/merges", { params: { query: { account: "acct-401k" } } }),
    );
  });
});
