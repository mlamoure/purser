import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { useQuery } from "@tanstack/react-query";
import axe from "axe-core";
import { describe, expect, it, vi } from "vitest";
import { AgentProvider } from "../../agent-ui/AgentProvider";
import { createMockAgentUi } from "../../agent-ui/testClient";
import type { components } from "../../api/schema";
import { apiMock, fail, mockApi, ok, type Reply } from "../../test/api";
import { accountOut, brief, linkPreview, splitSuggestion, tagOut } from "../../test/fixtures";
import { candidateOut, candidatesOut } from "../../test/attention";
import { shownText, spokenText } from "../../test/a11y";
import { FakeLive } from "../../test/live";
import { renderWithProviders } from "../../test/render";
import { RegisterRow, isHandEntry } from "./RegisterRow";
import { closeTip, focusTip, hoverTip, openTip as shownTip } from "../../test/tooltip";

type TransactionOut = components["schemas"]["TransactionOut"];
type MatchOut = components["schemas"]["MatchOut"];

const CATEGORIES = [
  accountOut({ id: "c-1", name: "Groceries", path: "expenses.groceries", type: "category_expense", is_virtual: true }),
  accountOut({ id: "c-2", name: "Uncategorized", path: "expenses.uncategorized", type: "category_expense", is_virtual: true }),
];

const row = (over: Partial<TransactionOut> = {}): TransactionOut => ({
  id: "tx-1",
  date: "2026-11-12",
  payee: "Corner Grocer",
  description: "CHECKCARD 1112 CORNER GROCER",
  status: "posted",
  origin: "import",
  amount: "-54.0000",
  balance: "6654.0000",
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
  clearing_marked: false,
  securities_trade: false,
  securities_trade_locked: false,
  balance_adjustment: false,
  value_change: false,
  money_put_in: false,
  starting_balance: false,
  opening_balance: false,
  created_at: "2026-11-12T12:00:00Z",
  ...over,
});

function renderRow(t: TransactionOut, { proposed = [] as MatchOut[], fifth = null as React.ReactNode, showClearing = false } = {}) {
  mockApi({ "GET /categories": ok(CATEGORIES), "GET /accounts": ok([]) });
  return renderWithProviders(
    <table>
      <tbody>
        <RegisterRow t={t} accountPath="assets.checking" proposed={proposed} fifth={fifth} showClearing={showClearing} />
      </tbody>
    </table>,
  );
}

it("marks an estimated amount ≈, a known one plain (#1901)", () => {
  const { unmount } = renderRow(row({ status: "expected", amount_estimated: true, schedule_id: "s-1" }));
  expect(shownText(screen.getByRole("row"))).toContain("≈ −$54.00");
  expect(spokenText(screen.getByRole("row"))).toContain("estimated −$54.00");
  unmount();
  const credit = renderRow(row({ status: "pending", amount: "54.0000", amount_estimated: true }));
  expect(shownText(screen.getByRole("row"))).toContain("≈ +$54.00");
  credit.unmount();
  renderRow(row({ status: "expected", amount_estimated: false, schedule_id: "s-1" }));
  expect(screen.getByRole("row").textContent).not.toContain("≈");
});

it("says where an estimate comes from on a tap, without opening the row (#1901)", async () => {
  const { user } = renderRow(
    row({
      status: "expected",
      amount_estimated: true,
      amount_source: "Average of the last 6 statements",
      schedule_id: "s-1",
    }),
  );
  const before = screen.getAllByRole("row").length;
  const amount = screen.getByText("estimated").closest<HTMLElement>('[tabindex="0"]')!;
  await user.pointer([{ keys: "[TouchA]", target: amount }]);
  expect(shownTip()).toHaveTextContent("Average of the last 6 statements");
  expect(screen.getAllByRole("row")).toHaveLength(before);
});

it.each(["pointing", "focus"] as const)("shows an estimate's words alone, not beside the planned row's, on %s (#1901)", async (how) => {
  renderRow(
    row({
      status: "expected",
      amount_estimated: true,
      amount_source: "Average of the last 6 statements",
      schedule_id: "s-1",
      register_state: "planned",
    }),
  );
  const tips = () => [...document.querySelectorAll("[data-radix-popper-content-wrapper]")].map((tip) => tip.textContent);
  const amount = screen.getByText("estimated").closest<HTMLElement>('[tabindex="0"]')!;
  await (how === "focus" ? focusTip(amount) : hoverTip(amount));
  expect(tips()).toHaveLength(1);
  expect(tips()[0]).toContain("Average of the last 6 statements");
  // The rest of the row still says its own.
  await closeTip();
  expect(await hoverTip(screen.getByRole("row"))).toHaveTextContent("Planned. Not in the balance yet.");
});

const badgesOf = () => within(screen.getByRole("row")).queryAllByText(/./, { selector: "span.rounded-full" });

it.each([false, true])("highlights a live transaction and shows its previous value (reduced motion: %s)", async (reducedMotion) => {
  const live = new FakeLive();
  live.bodies.set("/transactions/tx-1", { version: 1 });
  let current = row();
  function Register() {
    const query = useQuery({
      queryKey: ["register"],
      queryFn: async () => { await live.liveGet("/transactions/tx-1"); return current; },
    });
    return <table><tbody>{query.data && <RegisterRow t={query.data} accountPath="assets.checking" proposed={[]} />}</tbody></table>;
  }
  live.install();
  const bounds = vi.spyOn(HTMLElement.prototype, "getBoundingClientRect")
    .mockReturnValue(new DOMRect(16, 16, 200, 24));
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: query === "(prefers-reduced-motion: reduce)" && reducedMotion,
    addEventListener() {},
    removeEventListener() {},
  }));
  mockApi({ "GET /categories": ok(CATEGORIES), "GET /accounts": ok([]) });
  const client = createMockAgentUi({ state: "connected", customName: "Ledger Helper" });
  const view = renderWithProviders(<AgentProvider client={client} isAdmin live><Register /></AgentProvider>);
  try {
    await waitFor(() => expect(within(screen.getByRole("row")).getByText("Groceries")).toBeInTheDocument());
    await act(async () => live.open());
    await waitFor(() => expect(live.socket.sent).toHaveLength(1));
    const element = screen.getByRole("row");
    current = row({ category_path: "expenses.uncategorized", amount: "-52.95" });
    live.bodies.set("/transactions/tx-1", { version: 2 });
    await act(async () => {
      live.changed({ entities: [{ type: "transaction", id: "tx-1" }], request_ids: ["request"] });
      live.push("/transactions/tx-1");
    });
    await waitFor(() => expect(element.querySelector("del")).toHaveTextContent("Groceries"));
    expect(element).toHaveAttribute("data-agent-live", reducedMotion ? "steady" : "fade");
    expect(within(element).getByText("Ledger Helper")).toBeInTheDocument();
    expect(element.querySelectorAll("del")).toHaveLength(2);

    if (reducedMotion) {
      fireEvent.scroll(window);
      expect(element).not.toHaveAttribute("data-agent-live");
      expect(element.querySelector("del")).toBeNull();
    } else {
      await act(async () => live.changed({ bulk: true }));
      expect(element).toHaveAttribute("data-agent-live", "fade");
      expect(element.querySelectorAll("del")).toHaveLength(2);
    }
  } finally {
    view.unmount();
    bounds.mockRestore();
    vi.unstubAllGlobals();
  }
});

/** Focus a tooltip's trigger (a keyboard opens it at once) and return the
 * open tooltip's card or chip. */
async function openTip(trigger: HTMLElement): Promise<HTMLElement> {
  act(() => {
    // A key press, or Radix takes the focus after a click for a script's.
    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Shift" });
    trigger.focus();
  });
  const tip = await waitFor(() => {
    // The newest popup (a menu is one too).
    const found = [...document.querySelectorAll<HTMLElement>("[data-radix-popper-content-wrapper] > *")].at(-1);
    if (!found || found.getAttribute("role") === "menu") throw new Error("no tooltip open");
    return found;
  });
  return tip;
}

/** An Explainer's lines as the eye sees them (name, body, what to do),
 * without the copy Radix keeps for a screen reader. */
const shown = (tip: HTMLElement) =>
  [...tip.children].filter((c) => c.getAttribute("role") !== "tooltip").map((c) => c.textContent);

describe("RegisterRow history (#981)", () => {
  it("confirms a pending bank transaction’s suggested category only when chosen", async () => {
    const { user } = renderRow(row({ status: "pending", category_source: "rule" }));
    mockApi({ "PATCH /transactions/{tx_id}": ok(row({ category_source: "person" })) });
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    expect(apiMock.PATCH).not.toHaveBeenCalled();
    await user.click(screen.getByRole("menuitem", { name: "Confirm category" }));
    expect(apiMock.PATCH).toHaveBeenCalledWith("/transactions/{tx_id}", {
      params: { path: { tx_id: "tx-1" } },
      body: { category: "expenses.groceries", account: "assets.checking" },
    });
  });

  it.each([
    { status: "posted", category_source: "rule" },
    { status: "pending", category_source: "person" },
    { status: "pending", category_source: "rule", is_transfer: true },
    { status: "pending", category_source: "rule", split_lines: 2 },
  ])("offers no category confirmation on %o", async (over) => {
    const { user } = renderRow(row(over));
    const menu = screen.queryByRole("button", { name: /More actions for/ });
    if (menu) await user.click(menu);
    expect(screen.queryByRole("menuitem", { name: "Confirm category" })).not.toBeInTheDocument();
  });

  it("puts a History button just before More actions on every row, one with no actions too", async () => {
    renderRow(row());
    const buttons = within(screen.getByRole("row")).getAllByRole("button");
    const history = screen.getByRole("button", { name: "History of Corner Grocer, Nov 12, 2026" });
    expect(buttons.indexOf(history)).toBe(
      buttons.indexOf(screen.getByRole("button", { name: "More actions for Corner Grocer" })) - 1,
    );
    // Shown on the row's hover or focus inside it, always on a touch screen.
    expect(history).toHaveClass("opacity-0", "group-hover:opacity-100", "group-focus-within:opacity-100");
    expect(history).toHaveClass("pointer-coarse:h-11", "pointer-coarse:w-11", "pointer-coarse:opacity-100");
    expect(screen.getByRole("row")).toHaveClass("group");
    // Nothing loads until it opens.
    expect(apiMock.GET).not.toHaveBeenCalledWith("/transactions/{transaction_id}/history", expect.anything());
  });

  it("offers History on a voided row, which has no other action", () => {
    renderRow(row({ status: "void" }));
    expect(screen.getByRole("button", { name: "History of Corner Grocer, Nov 12, 2026" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /More actions/ })).not.toBeInTheDocument();
  });
});

describe("RegisterRow badges (#824)", () => {
  it("shows nothing for a posted row, and the payee with its memo, not its bank text, under it", () => {
    const view = renderRow(row());
    expect(screen.getByText("Corner Grocer")).toBeInTheDocument();
    // The bank's text is in the row's History, not on the row (decision 413).
    expect(screen.queryByText("CHECKCARD 1112 CORNER GROCER")).not.toBeInTheDocument();
    expect(badgesOf()).toHaveLength(0);
    expect(screen.queryByText("posted")).not.toBeInTheDocument();
    view.unmount();
    renderRow(row({ memo: "Snacks for the trip" }));
    expect(screen.getByText("Snacks for the trip")).toBeInTheDocument();
  });

  it("gives a void row its badge", () => {
    renderRow(row({ status: "void" }));
    expect(screen.getByText("Void", { selector: "span" })).toBeInTheDocument();
  });

  it("gives a voided row the badge VOID under the payee, a voided pending once (#637)", () => {
    const voidOf = (prior: "posted" | "pending") => ({
      void_id: "v-1",
      original_id: "tx-0",
      note: null,
      amount: "-54.0000",
      prior_status: prior,
      at: "2026-11-13T12:00:00Z",
      by: null,
    });
    for (const t of [
      row({ amount: "0.0000", void: voidOf("posted") }),
      row({ status: "void", void: voidOf("pending") }),
    ]) {
      const view = renderRow(t);
      expect(badgesOf().map((badge) => badge.firstChild?.textContent)).toEqual(["VOID"]);
      expect(screen.getByText("VOID").closest("td")).toHaveTextContent(/^Corner Grocer/);
      expect(screen.getByText("Voided")).toBeInTheDocument();
      expect(screen.getByRole("row")).toHaveClass("opacity-50");
      view.unmount();
    }
  });

  const cleaning = { id: "s-1", name: "Cleaning Service", cadence: "monthly" };

  it.each([
    [
      "an upcoming occurrence",
      { status: "expected" as const, schedule_id: "s-1", schedule: cleaning },
      ["Expected from Cleaning Service (monthly)", "One of the schedule's occurrences.", "Click to open the schedule."],
    ],
    [
      "an occurrence you edited",
      { status: "expected" as const, schedule_id: "s-1", schedule_pinned: true, schedule: cleaning },
      [
        "Expected from Cleaning Service (monthly)",
        "You edited this occurrence: the schedule's changes leave it alone.",
        "Click to open the schedule.",
      ],
    ],
    [
      "the bank transaction that paid one",
      { status: "posted" as const, schedule_id: null, schedule: cleaning },
      ["Paid Cleaning Service (monthly)", "This row paid one of the schedule's occurrences.", "Click to open the schedule."],
    ],
  ])("marks %s with a calendar icon that opens the schedule (#1485)", async (_what, over, words) => {
    renderRow(row(over));
    const icon = screen.getByRole("link", { name: "Scheduled: Cleaning Service" });
    expect(icon).toHaveAttribute("href", "/schedules?edit=s-1");
    // Before the payee, in the payee's line; no "scheduled" link or "pinned" badge.
    expect(icon.closest("span")).toHaveTextContent(/^Corner Grocer$/);
    expect(screen.queryByRole("link", { name: "scheduled" })).not.toBeInTheDocument();
    expect(screen.queryByText("pinned")).not.toBeInTheDocument();
    const tip = await openTip(icon);
    expect(shown(tip)).toEqual(words);
    expect(icon).toHaveAccessibleDescription(`${words[0]}. ${words.slice(1).join(" ")}`);
  });

  it("marks no row with no schedule", () => {
    renderRow(row({ schedule_id: null, schedule: null }));
    expect(screen.queryByRole("link", { name: /^Scheduled:/ })).not.toBeInTheDocument();
  });

  it("gives a row that needs review a badge, its reason an Explainer (#1114) and part of its name", async () => {
    renderRow(row({ needs_review: true, review_reason: "uncategorized", category_path: "expenses.uncategorized" }));
    const badge = screen.getByText(/^Needs review/);
    expect(badge).not.toHaveAttribute("title");
    expect(badge).toHaveTextContent(
      "Needs review: no category. A bank transaction with no category. Give it one and it no longer needs review.",
    );
    expect(badge).toHaveAttribute("tabindex", "0");
    const tip = await openTip(badge);
    expect(shown(tip)).toEqual([
      "Needs review: no category",
      "A bank transaction with no category.",
      "Give it one and it no longer needs review.",
    ]);
    // The badge already says it: the card is not read a second time.
    expect(tip).toHaveAttribute("aria-hidden", "true");
    expect(badge).not.toHaveAttribute("aria-describedby");
    // An uncategorized row keeps a visible outline on its picker.
    expect(screen.getByRole("combobox", { name: "Category for Corner Grocer" })).toHaveClass("border-border");
  });

  it("reads a categorized row's picker as text", () => {
    renderRow(row());
    expect(screen.getByRole("combobox", { name: "Category for Corner Grocer" })).toHaveClass("border-transparent");
  });

  it("labels an opening balance a file import recorded, with its Explainer and no picker", async () => {
    renderRow(
      row({ payee: "Opening Balance", category_path: null, starting_balance: true, opening_balance: true }),
    );
    const label = screen.getByText("Opening balance", { selector: "span" });
    expect(label).not.toHaveAttribute("title");
    const tip = await openTip(label);
    expect(shown(tip)).toEqual([
      "Opening balance",
      "What the account held when the imported file began, as the file states it. It is neither spending nor income.",
      "To correct the account's balance, reconcile it to a statement.",
    ]);
    // Its words are not on the page otherwise: the open card describes the label.
    expect(label).toHaveAccessibleDescription(
      "Opening balance. What the account held when the imported file began, as the file states it. It is neither spending nor income. To correct the account's balance, reconcile it to a statement.",
    );
    expect(screen.queryByText("Starting balance", { selector: "span" })).not.toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "Category for Opening Balance" })).not.toBeInTheDocument();
  });

  it.each(["rule", "ai", "deterministic", "hand_entry", "person", "schedule"])(
    "gives no badge for category source %s: how a category was chosen is in the row's history (#1484)",
    (source) => {
      renderRow(row({ category_source: source }));
      expect(badgesOf()).toHaveLength(0);
      expect(screen.queryByText(/^(by a rule|by AI|automatic|manual|schedule)$/)).not.toBeInTheDocument();
    },
  );

  it("gives no badge to an auto-linked transfer: its history says Purser linked it (#1484)", () => {
    renderRow(
      row({ is_transfer: true, origin: "system", category_path: null, transfer_account_path: "assets.savings" }),
    );
    expect(badgesOf()).toHaveLength(0);
    expect(screen.queryByText("auto-linked")).not.toBeInTheDocument();
  });

  it("marks a manual transaction, with no balance figure and its own menu", async () => {
    const entry = row({
      status: "expected", origin: "human", balance: null,
      clearing_status: "not_cleared", clearing_date: "2026-11-12",
    });
    expect(isHandEntry(entry)).toBe(true);
    const { user } = renderRow(entry, { fifth: null, showClearing: true });
    const mark = screen.getByRole("button", { name: /^Not cleared: in Purser since Nov 12.*Mark it cleared$/ });
    expect(mark).not.toHaveAttribute("title");
    expect(screen.queryByText("Manual transaction")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    expect(screen.getAllByRole("menuitem").map((i) => i.textContent)).toEqual(["Edit", "Mark paid", "Delete"]);
  });

  it("takes an API token's entry for a manual transaction too, with no badge naming an agent (#981)", () => {
    const entry = row({ status: "expected", origin: "agent", balance: null });
    expect(isHandEntry(entry)).toBe(true);
    renderRow(entry);
    expect(badgesOf()).toHaveLength(0);
    expect(screen.getByRole("row")).not.toHaveTextContent(/agent/i);
  });

  it("gives no row of any origin the badge \"by your agent\" (#981)", () => {
    for (const status of ["posted", "pending", "expected"] as const) {
      const view = renderRow(row({ origin: "agent", status }));
      expect(screen.queryByText(/by your agent/)).not.toBeInTheDocument();
      view.unmount();
    }
  });

  it.each([
    ["import", "a manual import's uncleared row"],
    ["system", "an older copy an undone match left"],
  ])("announces a planned row of origin %s (%s)", async (origin) => {
    const t = row({ status: "expected", register_state: "planned", origin, balance: null });
    expect(isHandEntry(t)).toBe(false);
    const { user } = renderRow(t);
    expect(screen.queryByText("Manual transaction")).not.toBeInTheDocument();
    expect(screen.getByText(/Planned. Not in the balance yet/).closest("tr")).toHaveClass("bg-muted/35");
    expect(screen.queryByText("Expected", { selector: "span" })).not.toBeInTheDocument();
    // It waits for a bank row too: Mark paid and Delete, but no Edit.
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    expect(screen.getAllByRole("menuitem").map((i) => i.textContent)).toEqual(["Mark paid", "Delete"]);
  });

  it("does not take a schedule's occurrence for a manual transaction", () => {
    renderRow(row({ status: "expected", register_state: "late", schedule_id: "s-1" }));
    expect(screen.queryByText("Manual transaction")).not.toBeInTheDocument();
    expect(screen.getByText("Late")).toBeInTheDocument();
  });
});

describe("RegisterRow focus (#824)", () => {
  it("returns focus to the row's More actions button when its panel closes", async () => {
    const { user } = renderRow(row({ status: "expected", origin: "human", balance: null }));
    const more = screen.getByRole("button", { name: "More actions for Corner Grocer" });
    await user.click(more);
    await user.click(await screen.findByRole("menuitem", { name: "Edit" }));
    const form = await screen.findByRole("form", { name: "Edit this entry" });
    await user.click(within(form).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("form", { name: "Edit this entry" })).not.toBeInTheDocument();
    await waitFor(() => expect(more).toHaveFocus());
  });
});

describe("RegisterRow decisions in the category cell (#824)", () => {
  const match: MatchOut = {
    id: "m-1",
    expected_id: "e-1",
    posted_id: "tx-1",
    expected_payee: "City Power",
    expected_description: null,
    expected_amount: "-90.0000",
    expected_row_amount: "-90.0000",
    expected_date: "2026-11-10",
    score: 0.7,
    state: "proposed",
    variance: "-6.4000",
    variance_ratio: null,
    schedule_name: "City Power",
    recorded_category: "expenses.utilities",
    recorded_lines: [],
    asks_first: false,
  } as MatchOut;

  it("matches a proposed expected row, or says not this one", async () => {
    const { user } = renderRow(row({ amount: "-96.4000" }), { proposed: [match] });
    mockApi({ "POST /matching/{match_id}/confirm": ok({}), "POST /matching/{match_id}/reject": ok({}) });
    // "Recommended match" (#1486): its preview says what the row becomes.
    const chip = screen.getByText("Recommended match");
    expect(chip).toHaveTextContent(
      "Recommended match. City Power · scheduled Nov 10, 2026. Scheduled −$90.00, This payment −$96.40, Difference −$6.40. Category Utilities",
    );
    expect(screen.queryByText(/Matches the expected/)).not.toBeInTheDocument();
    const tip = await openTip(chip);
    expect(tip).toHaveTextContent("Recommended match");
    expect(tip).toHaveTextContent("City Power · scheduled Nov 10, 2026");
    expect(tip).toHaveTextContent("Category");
    expect(tip).toHaveTextContent("Difference");
    // No footer: the buttons beside it say what they do (#1569).
    expect(tip).not.toHaveTextContent(/settles|Not this one/);
    await user.click(screen.getByRole("button", { name: "Match" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/matching/{match_id}/confirm", { params: { path: { match_id: "m-1" } } });
    await user.click(screen.getByRole("button", { name: "Not this one" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/matching/{match_id}/reject", { params: { path: { match_id: "m-1" } } });
  });

  it("opens the match with Change, and matches with the category chosen (#1836)", async () => {
    const split = {
      ...match,
      recorded_category: null,
      recorded_lines: [
        { target: "expenses.utilities", amount: "-86.4000", difference: "-6.4000", scheduled_amount: "-80.0000" },
        { target: "expenses.fees", amount: "-10.0000" },
      ],
      difference_placement: {
        amount: "-6.4000", more: true, against: "scheduled", goes: "line", target: "expenses.utilities",
        scheduled_amount: "-80.0000", new_amount: "-86.4000", can_change: true, can_keep: false,
      },
    } as MatchOut;
    let answer: (reply: Reply) => void = () => {};
    const { user } = renderRow(row({ amount: "-96.4000" }), { proposed: [split] });
    mockApi({
      "GET /categories": ok([{ path: "expenses.utilities", name: "Utilities" }, { path: "expenses.fees", name: "Fees" }]),
      "GET /accounts": ok([]),
      "GET /matching/{match_id}/preview": () => new Promise<Reply>((resolve) => { answer = resolve; }),
      "POST /matching/{match_id}/confirm": ok({}),
    });
    await user.click(screen.getByRole("button", { name: /^Recommended match/ }));
    const group = screen.getByRole("group", { name: "What the match records" });
    expect(group).toHaveTextContent("$6.40 more than scheduled. Goes to: Utilities");
    await user.click(within(group).getByRole("button", { name: "Change" }));
    // An occurrence of its own has no schedule to keep it for.
    expect(within(group).queryByRole("checkbox")).not.toBeInTheDocument();
    await user.selectOptions(
      await within(group).findByRole("combobox", { name: "Category for the difference" }),
      "expenses.fees",
    );
    // Not before the server has said what that makes of it.
    const confirm = screen.getByRole("button", { name: "Match" });
    expect(confirm).toBeDisabled();
    expect(group).not.toHaveTextContent("Goes to");
    await act(async () => answer(ok(split)));
    await waitFor(() => expect(confirm).toBeEnabled());
    await user.click(confirm);
    expect(apiMock.POST).toHaveBeenCalledWith("/matching/{match_id}/confirm", {
      params: { path: { match_id: "m-1" } },
      body: { difference_category: "expenses.fees" },
    });
  });

  it("sends no category once the match's panel is closed or another one is open (#1836)", async () => {
    const split = {
      ...match,
      recorded_category: null,
      recorded_lines: [{ target: "expenses.utilities", amount: "-96.4000", difference: "-6.4000", scheduled_amount: "-90.0000" }],
      difference_placement: {
        amount: "-6.4000", more: true, against: "scheduled", goes: "line", target: "expenses.utilities",
        scheduled_amount: "-90.0000", new_amount: "-96.4000", can_change: true, can_keep: true,
      },
    } as MatchOut;
    const { user } = renderRow(row({ amount: "-96.4000" }), { proposed: [split] });
    mockApi({
      "GET /categories": ok([{ path: "expenses.utilities", name: "Utilities" }, { path: "expenses.fees", name: "Fees" }]),
      "GET /accounts": ok([]),
      "GET /matching/{match_id}/preview": ok(split),
      "POST /matching/{match_id}/confirm": ok({}),
    });
    await user.click(screen.getByRole("button", { name: /^Recommended match/ }));
    await user.click(screen.getByRole("button", { name: "Change" }));
    await user.selectOptions(await screen.findByRole("combobox", { name: "Category for the difference" }), "expenses.fees");
    await user.click(screen.getByRole("checkbox", { name: "Use this category from now on" }));
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    await user.click(screen.getByRole("menuitem", { name: "Void…" }));
    expect(screen.queryByRole("group", { name: "What the match records" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Match" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/matching/{match_id}/confirm", { params: { path: { match_id: "m-1" } } });
  });

  it.each(["human", "agent"])(
    "treats a pending row a %s entered like any other: Edit, Post and Void… in its menu, no button of its own (#1186)",
    async (origin) => {
      const { user } = renderRow(row({ origin, status: "pending" }));
      mockApi({ "POST /transactions/{tx_id}/post": ok({}), "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }) });
      const inRow = within(screen.getByRole("row"));
      expect(inRow.queryByRole("button", { name: "Post" })).not.toBeInTheDocument();
      expect(inRow.queryByRole("button", { name: "Void" })).not.toBeInTheDocument();
      const more = screen.getByRole("button", { name: "More actions for Corner Grocer" });
      await user.click(more);
      expect(screen.getAllByRole("menuitem").map((i) => i.textContent)).toEqual(["Edit", "Post", "Split…", "Void…"]);
      // Void… asks why, as it does for every row.
      await user.click(screen.getByRole("menuitem", { name: "Void…" }));
      expect(await screen.findByRole("form", { name: "Void this transaction" })).toBeInTheDocument();
      expect(apiMock.POST).not.toHaveBeenCalled();
      await user.click(more);
      await user.click(screen.getByRole("menuitem", { name: "Post" }));
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/post", { params: { path: { tx_id: "tx-1" } } });
    },
  );

  it.each([
    ["human", null, ["Split…", "Edit", "Mark paid", "Delete"]],
    ["agent", null, ["Split…", "Edit", "Mark paid", "Delete"]],
    ["rule", "s-1", ["Edit", "Split…", "Void…", "Mark paid"]],
  ] as const)("offers category and account splits and the expected actions for a waiting %s transaction", async (origin, schedule_id, actions) => {
    const { user } = renderRow(row({ origin, schedule_id, status: "pending", waiting_for_bank: true }));
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual(actions);
    await user.click(screen.getByRole("menuitem", { name: "Split…" }));
    expect(screen.getByRole("combobox", { name: "Line 1 category or account" })).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Takes any difference" })).toBeInTheDocument();
  });

  // An account with no feed: nothing to wait for (#1660).
  it.each([
    ["one-sided", {}, ["Edit", "Post", "Split…", "Void…"]],
    ["split", { split_lines: 2, category_path: null }, ["Edit", "Post"]],
  ] as const)("offers Edit on a pending manual %s transaction that waits for no bank transaction", async (_what, over, actions) => {
    const { user } = renderRow(row({ origin: "human", status: "pending", waiting_for_bank: false, ...over }));
    mockApi({ "PATCH /transactions/{tx_id}": ok({}) });
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual(actions);
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));
    const memo = within(screen.getByRole("form", { name: "Edit this entry" })).getByLabelText("Memo");
    await user.type(memo, "check 12");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/transactions/{tx_id}", {
        params: { path: { tx_id: "tx-1" } },
        body: expect.objectContaining({ memo: expect.stringContaining("check 12") }),
      }),
    );
  });

  it("offers no Post on a bank's pending row: the bank posts it", async () => {
    const { user } = renderRow(row({ origin: "import", status: "pending" }));
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    expect(screen.getAllByRole("menuitem").map((i) => i.textContent)).toEqual(["Find transfer…", "Split…", "Void…"]);
  });
});

describe("RegisterRow: a transfer is named by its account (#1186)", () => {
  const SAVINGS = accountOut({ id: "a-2", name: "Reserve Savings", path: "assets.savings", type: "savings" });
  const transfer = (over: Partial<TransactionOut> = {}) =>
    row({ is_transfer: true, category_path: null, transfer_account_path: "assets.savings", ...over });
  const renderTransfer = (t: TransactionOut) => {
    mockApi({ "GET /categories": ok(CATEGORIES), "GET /accounts": ok([SAVINGS]) });
    return renderWithProviders(
      <table>
        <tbody>
          <RegisterRow t={t} accountPath="assets.checking" proposed={[]} />
        </tbody>
      </table>,
    );
  };
  /** The payee cell's lines: the name, then what is under it. */
  const payeeLines = () =>
    [...screen.getByRole("row").querySelectorAll("td")[1].querySelectorAll(":scope > div > span")].map(
      (line) => line.textContent,
    );

  it("reads Transfer to X on money out, with the payee and memo under it", async () => {
    renderTransfer(transfer({ memo: "Vacation fund" }));
    await screen.findByText("Transfer to Reserve Savings", { selector: "span" });
    expect(payeeLines()).toEqual(["Transfer to Reserve Savings", "Corner Grocer · Vacation fund"]);
    // The category cell is still the transfer picker.
    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Category for Corner Grocer" })).toHaveDisplayValue(
        "Transfer to Reserve Savings",
      ),
    );
  });

  it("reads Transfer from X on money in", async () => {
    renderTransfer(transfer({ amount: "54.0000", payee: null, memo: "Monthly saving" }));
    await screen.findByText("Transfer from Reserve Savings", { selector: "span" });
    expect(payeeLines()).toEqual(["Transfer from Reserve Savings", "Monthly saving"]);
  });

  it.each([
    ["its bank text", { payee: null, description: "Transfer Checking -> Reserve Savings" }],
    ["text that only repeats the name", { payee: null, memo: "transfer to reserve savings" }],
    ["nothing", { payee: null, description: null }],
  ])("shows no second line for %s", async (_what, over) => {
    renderTransfer(transfer(over));
    await screen.findByText("Transfer to Reserve Savings", { selector: "span" });
    expect(payeeLines()).toEqual(["Transfer to Reserve Savings"]);
  });

  it("keeps the schedule icon and the badges around a transfer's name", async () => {
    renderTransfer(
      transfer({
        status: "expected",
        schedule_id: "s-1",
        schedule: { id: "s-1", name: "Monthly saving", cadence: "monthly" },
        payee: null,
        memo: "Monthly saving",
      }),
    );
    await screen.findByText("Transfer to Reserve Savings", { selector: "span" });
    expect(screen.getByRole("link", { name: "Scheduled: Monthly saving" })).toBeInTheDocument();
    expect(payeeLines()).toEqual(["Transfer to Reserve Savings", "Monthly saving"]);
  });

  it("leaves a split that moves money between accounts named by its payee", () => {
    renderTransfer(transfer({ split_lines: 2, split_account_path: "assets.checking" }));
    expect(payeeLines()[0]).toBe("Corner Grocer");
  });
});

describe("RegisterRow hints (#1114)", () => {
  it("shows a decision button's consequence as a Hint, describing the button while open", async () => {
    renderRow(row({ review_reason: "reconciliation_adjustment", needs_review: true }));
    const accept = screen.getByRole("button", { name: "Accept…" });
    expect(accept).not.toHaveAttribute("title");
    const hint = await openTip(accept);
    expect(hint).toHaveClass("bg-foreground", "text-background");
    expect(accept).toHaveAccessibleDescription(
      "The difference is right as it is: accept it, and it no longer needs review. To explain it instead, change its category or split it.",
    );
  });

  it("shows the menu item's Hint beside it", async () => {
    mockApi({ "GET /categories": ok(CATEGORIES), "GET /accounts": ok([]) });
    const { user } = renderWithProviders(
      <table>
        <tbody>
          <RegisterRow t={row()} accountPath="assets.checking" proposed={[]} aiConfigured />
        </tbody>
      </table>,
    );
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    const item = await screen.findByRole("menuitem", { name: "Recategorize with AI" });
    expect(item).not.toHaveAttribute("title");
    const hint = await openTip(item);
    expect(hint).toHaveTextContent(/^Send this transaction to the AI model you set up to choose its category again/);
    expect(hint.closest("[data-radix-popper-content-wrapper]")).not.toBeNull();
    expect(hint).toHaveAttribute("data-side", "left");
  });
});

describe("RegisterRow more actions (#824)", () => {
  it("unlinks a linked transfer from the menu, behind a confirm", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user } = renderRow(
      row({ is_transfer: true, has_linked_originals: true, category_path: null, transfer_account_path: "assets.savings" }),
    );
    mockApi({ "POST /transactions/{tx_id}/unlink-transfer": ok({}) });
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    await user.click(screen.getByRole("menuitem", { name: "Unlink transfer" }));
    expect(confirm).toHaveBeenCalled();
    expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/unlink-transfer", {
      params: { path: { tx_id: "tx-1" } },
    });
    confirm.mockRestore();
  });

  it("offers Enter, Override, Mark paid and Skip on a planned occurrence", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user } = renderRow(row({ status: "expected", schedule_id: "s-1", balance: null }));
    mockApi({ "POST /expected/{transaction_id}/skip": ok({}) });
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    expect(screen.getAllByRole("menuitem").map((i) => i.textContent)).toEqual(["Enter", "Override", "Mark paid", "Skip"]);
    await user.click(screen.getByRole("menuitem", { name: "Skip" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/expected/{transaction_id}/skip", { params: { path: { transaction_id: "tx-1" } } });
    confirm.mockRestore();
  });

  it("shows why Enter leaves a register row planned", async () => {
    const { user } = renderRow(row({ status: "expected", schedule_id: "s-1", balance: null }));
    mockApi({
      "POST /expected/{transaction_id}/enter": ok({ transaction_id: "tx-1", status: "expected", date: "2026-11-12" }),
    });
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    await user.click(screen.getByRole("menuitem", { name: "Enter" }));

    expect(await screen.findByRole("status")).toHaveTextContent("Waiting for review of the proposed match.");
  });

  it("edits a manual transaction, sending only what changed", async () => {
    const { user } = renderRow(row({ status: "expected", origin: "human", balance: null }));
    mockApi({ "PATCH /transactions/{tx_id}": ok({}) });
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));
    const form = screen.getByRole("form", { name: "Edit this entry" });
    const amount = within(form).getByLabelText("Amount (negative is money out)");
    expect(amount).toHaveValue("-54.00");
    await user.clear(amount);
    await user.type(amount, "-58.25");
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/transactions/{tx_id}", {
        params: { path: { tx_id: "tx-1" } },
        body: { amount: "-58.25", account: "assets.checking" },
      }),
    );
    expect(screen.queryByRole("form", { name: "Edit this entry" })).not.toBeInTheDocument();
  });

  it("deletes a manual transaction by voiding it, behind a confirm", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user } = renderRow(row({ status: "expected", origin: "human", balance: null }));
    mockApi({ "POST /transactions/{tx_id}/void": ok({}) });
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    await user.click(screen.getByRole("menuitem", { name: "Delete" }));
    expect(confirm).toHaveBeenCalled();
    expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/void", { params: { path: { tx_id: "tx-1" } } });
    confirm.mockRestore();
  });

  it("marks a manual transaction paid against a posted row", async () => {
    const posted = row({ id: "tx-bank", payee: "CORNER GROCER", description: "POS 4471" });
    const { user } = renderRow(row({ status: "expected", origin: "human", balance: null }));
    mockApi({
      "GET /transactions": ok({ items: [posted], total: 1, limit: 50, offset: 0 }),
      "POST /matching/match": ok({}),
    });
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    await user.click(screen.getByRole("menuitem", { name: "Mark paid" }));
    await user.click(await screen.findByRole("button", { name: /CORNER GROCER/ }));
    expect(apiMock.POST).toHaveBeenCalledWith("/matching/match", {
      body: { expected_id: "tx-1", posted_id: "tx-bank" },
    });
  });

  it("shows the server's refusal when a manual transaction is made a transfer that would lose a side", async () => {
    const refusal =
      "Only Checking has a bank feed, so this can't wait for the bank. When the bank's transaction arrives on Checking, choose “Transfer to Savings” as its category.";
    const savings = accountOut({ id: "a-2", name: "Savings", path: "assets.savings", type: "savings" });
    mockApi({
      "GET /categories": ok(CATEGORIES),
      "GET /accounts": ok([savings]),
      "PATCH /transactions/{tx_id}": fail(422, refusal),
    });
    const { user } = renderWithProviders(
      <table>
        <tbody>
          <RegisterRow
            t={row({ status: "expected", origin: "human", balance: null })}
            accountPath="assets.checking"
            proposed={[]}
            fifth={null}
          />
        </tbody>
      </table>,
    );
    const picker = screen.getByRole("combobox", { name: "Category for Corner Grocer" });
    await screen.findByRole("option", { name: "Transfer to Savings" });
    await user.selectOptions(picker, "[assets.savings]");
    expect(await screen.findByText(refusal)).toBeInTheDocument();
  });

  it("shows no menu on a row with nothing more to do", () => {
    // A bank pending that is a transfer: not split until it posts, and a
    // transfer is unlinked, never voided (#637).
    renderRow(row({ status: "pending", origin: "import", is_transfer: true, transfer_account_path: "assets.savings" }));
    expect(screen.queryByRole("button", { name: /More actions/ })).not.toBeInTheDocument();
  });
});

describe("RegisterRow split entries and merges (#1042)", () => {
  const record = (over: Partial<TransactionOut> = {}) =>
    row({
      id: "row-401k-1",
      payee: null,
      description: "EXAMPLE PLAN CONTRIBUTION",
      amount: "600.0000",
      category_path: "equity.split_clearing",
      category_source: "person",
      merge: {
        merge_id: "m-1",
        automatic: false,
        covers: [
          { transaction_id: "tx-pay-1", line: 1, date: "2026-11-14", payee: "EXAMPLE PAYROLL", amount: "400.0000" },
          { transaction_id: "tx-bonus-1", line: 2, date: "2026-11-14", payee: "EXAMPLE BONUS", amount: "200.0000" },
        ],
      },
      ...over,
    });

  it("shows a merge's record and offers edits that preview the match impact", async () => {
    const { user } = renderRow(record());
    expect(screen.getByText("Matched")).toBeInTheDocument();
    expect(
      screen.getByText("covers: EXAMPLE PAYROLL Nov 14, 2026 $400.00 + EXAMPLE BONUS Nov 14, 2026 $200.00"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
    expect(screen.queryByText(/split_clearing|Split clearing/i)).not.toBeInTheDocument();
    // Its category is the merge: no split or void.
    await user.click(screen.getByRole("button", { name: /More actions/ }));
    expect(screen.getByRole("menuitem", { name: "Edit transaction…" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: /Void|Split/ })).not.toBeInTheDocument();
  });

  it("says when Purser matched the row automatically", () => {
    renderRow(record({ merge: { merge_id: "m-2", automatic: true, covers: [] } }));
    expect(screen.getByText("automatically")).toBeInTheDocument();
  });

  it("unmerges behind a confirm", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    const { user } = renderRow(record());
    mockApi({ "DELETE /merges/{merge_id}": ok({}) });
    const unmerge = screen.getByRole("button", { name: "Undo match EXAMPLE PLAN CONTRIBUTION" });
    await user.click(unmerge);
    expect(apiMock.DELETE).not.toHaveBeenCalled();
    await user.click(unmerge);
    expect(confirm).toHaveBeenCalledTimes(2);
    await waitFor(() =>
      expect(apiMock.DELETE).toHaveBeenCalledWith("/merges/{merge_id}", { params: { path: { merge_id: "m-1" } } }),
    );
    confirm.mockRestore();
  });

  it.each([
    ["waiting", "waiting for its bank transaction"],
    ["kept", "kept"],
    ["covered_by_starting_balance", "covered by the starting balance"],
  ])("labels a split row's entry seen from its destination: %s", (state, label) => {
    renderRow(
      row({
        split_lines: 2,
        split_account_path: "assets.payroll_checking",
        split_entry: state,
        split_unbacked: true,
        category_path: null,
      }),
    );
    expect(badgesOf().map((t) => t.firstChild?.textContent)).toContain(label);
    // The source register's "no bank transaction yet" is not repeated here.
    expect(screen.queryByText("no bank transaction yet")).not.toBeInTheDocument();
  });
});

describe("RegisterRow split rows say what they are (#1080)", () => {
  const PAY_NAMES = [
    accountOut({ id: "c-s", name: "Salary & wages", path: "income.salary", type: "category_income", is_virtual: true }),
    accountOut({ id: "c-t", name: "Taxes", path: "expenses.taxes", type: "category_expense", is_virtual: true }),
  ];
  const paycheck = (over: Partial<TransactionOut> = {}) =>
    row({
      payee: "Example Payroll",
      amount: "2500.0000",
      category_path: null,
      split_lines: 3,
      split_account_path: "assets.checking",
      split_brief: [
        { target: "income.salary", amount: "4000.0000", unbacked: false },
        { target: "expenses.taxes", amount: "-900.0000", unbacked: false },
        { target: "[assets.retirement]", amount: "-600.0000", unbacked: true },
      ],
      ...over,
    });
  const renderPay = (t: TransactionOut, routes: Parameters<typeof mockApi>[0] = {}, accountPath = "assets.checking", registerAccountId?: string) => {
    mockApi({
      "GET /categories": ok(PAY_NAMES),
      "GET /accounts": ok([
        accountOut({ id: "a-1", name: "Checking", path: "assets.checking" }),
        accountOut({ id: "a-2", name: "Example 401(k)", path: "assets.retirement" }),
      ]),
      ...routes,
    });
    return renderWithProviders(
      <table>
        <tbody>
          <RegisterRow t={t} accountPath={accountPath} registerAccountId={registerAccountId} proposed={[]} />
        </tbody>
      </table>,
    );
  };

  const clearedSplit = {
    overdue_count: 0, label: null, summary: "All transfers confirmed",
    sides: [
      { account_id: "a-1", account_name: "Checking", line: null, direction: "in",
        amount: "2500.00", currency: "USD", state: "cleared", cleared_on: "2026-11-12",
        cleared_by: "bank", reason: null, overdue: false, action: null },
      { account_id: "a-2", account_name: "Example 401(k)", line: 3, direction: "in",
        amount: "600.00", currency: "USD", state: "cleared", cleared_on: "2026-11-19",
        cleared_by: "kept", reason: null, overdue: false, action: null },
    ],
  } satisfies components["schemas"]["TransferClearing"];

  it.each([
    ["kept", "kept"],
    ["covered_by_starting_balance", "covered by the starting balance"],
    ["before_feed", "before the bank feed"],
    ["no_feed", "no bank feed"],
    ["follows_balance", "follows the balance"],
    ["imported", "imported"],
  ])("preserves the %s register badge with a null projection or a zero count", (state, label) => {
    for (const projection of [null, clearedSplit]) {
      const view = renderPay(paycheck({ split_entry: state, transfer_clearing: projection }));
      expect(badgesOf().map((badge) => badge.firstChild?.textContent)).toContain(label);
      view.unmount();
    }
  });

  it("replaces only the waiting badge when the new field is present", () => {
    for (const projection of [null, clearedSplit]) {
      const view = renderPay(paycheck({ split_entry: "waiting", transfer_clearing: projection }));
      expect(badgesOf().map((badge) => badge.firstChild?.textContent)).not.toContain("waiting for its bank transaction");
      view.unmount();
    }
  });

  it("keeps the split editor on its button and shows clearing states on hover", async () => {
    const t = paycheck({ transfer_clearing: clearedSplit });
    const { user } = renderPay(t, { "GET /transactions/{tx_id}": ok({ ...t, split: null, postings: [] }) });
    const button = await screen.findByRole("button", { name: /^Salary & wages \+2/ });
    const tooltip = await openTip(button);
    expect(shownText(tooltip)).toContain("Cleared");
    expect(shownText(tooltip)).toContain("Click to edit the lines");
    await user.click(button);
    expect(await screen.findByRole("button", { name: "Review split edit" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Transfer clearing" })).not.toBeInTheDocument();
  });

  it.each([
    ["a-1", "This account"],
    ["a-2", "Account"],
    [undefined, "Account"],
  ])("opens quiet split details from the menu and names the primary account for %s", async (accountId, heading) => {
    const t = paycheck({ transfer_clearing: clearedSplit });
    const { user } = renderPay(t, { "GET /transactions/{tx_id}": ok(t) },
      accountId === "a-2" ? "assets.retirement" : "assets.checking", accountId);
    await user.click(screen.getByRole("button", { name: "More actions for Example Payroll" }));
    await user.click(await screen.findByRole("menuitem", { name: "Transfer details…" }));
    expect(within(screen.getByRole("region", { name: "Transfer clearing" })).getByText(heading, { exact: true })).toBeInTheDocument();
  });

  it("shows the server's overdue label and marks only the waiting account", async () => {
    const own: components["schemas"]["TransferSide"] = {
      account_id: "a-1", account_name: "Checking", line: null, direction: "in",
      amount: "2500.00", currency: "USD", state: "cleared", cleared_on: "2026-11-12",
      cleared_by: "bank", reason: null, overdue: false, action: null,
    };
    const waiting: components["schemas"]["TransferSide"] = {
      ...own, account_id: "a-2", account_name: "Example 401(k)", line: 3,
      amount: "600.00", state: "waiting", cleared_on: null, cleared_by: null,
      overdue: true, action: "mark_cleared",
    };
    const t = paycheck({
      split_unbacked: true, split_entry: "waiting",
      transfer_clearing: {
        overdue_count: 1, label: "Waiting on 1 transfer to clear",
        summary: "Not all transfers confirmed", sides: [own, waiting],
      },
    });
    let detail = t;
    const { user } = renderPay(t, {
      "GET /transactions/{tx_id}": () => ok(detail),
      "PUT /transactions/{tx_id}/cleared": () => {
        detail = { ...t, transfer_clearing: {
          overdue_count: 0, label: null, summary: "All transfers confirmed",
          sides: [own, { ...waiting, state: "cleared", cleared_on: "2026-11-19",
            cleared_by: "marked", overdue: false, action: "undo_mark_cleared" }],
        } };
        return ok(detail);
      },
    }, "assets.retirement");
    await user.click(await screen.findByRole("button", { name: "Waiting on 1 transfer to clear" }));
    const panel = screen.getByRole("region", { name: "Transfer clearing" });
    expect(within(panel).getByText("To Example 401(k)")).toBeInTheDocument();
    await user.click(within(panel).getByRole("button", { name: "Mark cleared" }));
    expect(apiMock.PUT).toHaveBeenCalledWith("/transactions/{tx_id}/cleared", {
      params: { path: { tx_id: "tx-1" } }, body: { account: "a-2", cleared: true },
    });
    expect(await within(panel).findByText("All transfers confirmed")).toBeInTheDocument();
    expect(within(panel).getByRole("button", { name: "Undo" })).toBeInTheDocument();
  });

  it("names a split by its main line and the count of the others; the name lists every line", async () => {
    const { user } = renderPay(paycheck());
    const cell = await screen.findByRole("button", { name: /^Salary & wages \+2/ });
    expect(cell).toHaveAccessibleName(
      "Salary & wages +2. Split: Salary & wages $4,000.00; Taxes -$900.00; To Example 401(k) -$600.00 (waiting for its bank transaction)",
    );
    expect(cell).not.toHaveAttribute("title");
    mockApi({
      "GET /transactions/{tx_id}": ok({ ...paycheck(), split: null, postings: [] }),
    });
    await user.click(cell);
    expect(cell).toHaveAttribute("aria-expanded", "true");
  });

  it("shows the split card on focus, grouped with subtotals and the total the bank amount (#1114)", async () => {
    const { user } = renderPay(paycheck());
    const cell = await screen.findByRole("button", { name: /^Salary & wages \+2/ });
    const card = await openTip(cell);
    expect(card).toHaveAttribute("role", "tooltip");
    // The button's name already lists every line: the card is not read again.
    expect(card).toHaveAttribute("aria-hidden", "true");
    expect(cell).not.toHaveAttribute("aria-describedby");
    const text = (el: Element) => el.textContent;
    expect(within(card).getByText("Split into 3 lines")).toBeInTheDocument();
    // Each group: its heading with its subtotal, then its lines.
    const income = within(card).getByText("Income").parentElement!;
    expect(text(income)).toBe("Income+$4,000.00");
    expect(text(within(card).getByText("Expenses").parentElement!)).toBe("Expenses\u2212$900.00");
    expect(text(within(card).getByText("Transfers").parentElement!)).toBe("Transfers\u2212$600.00");
    expect(within(card).getAllByText("+$4,000.00").at(-1)).toHaveClass("text-success");
    // The account line still waiting for its bank row says so under it.
    const waiting = within(card).getByText("Waiting for its bank transaction");
    expect(waiting.parentElement).toHaveClass("text-warning");
    expect(text(waiting.parentElement!.previousElementSibling!)).toBe("To Example 401(k)\u2212$600.00");
    // The total is the row's bank amount, on the split's own account.
    expect(text(within(card).getByText("Deposited to Checking").parentElement!)).toBe(
      "Deposited to Checking+$2,500.00",
    );
    expect(within(card).getByText("Click to edit the lines")).toBeInTheDocument();
    // Escape closes it.
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByText("Split into 3 lines")).not.toBeInTheDocument());
  });

  it("shows each line's share instead of groups when the lines are all one kind", async () => {
    renderPay(
      row({
        payee: "Warehouse Store",
        amount: "-200.0000",
        category_path: null,
        split_lines: 2,
        split_account_path: "assets.checking",
        split_brief: [
          { target: "expenses.taxes", amount: "-150.0000", unbacked: false },
          { target: "expenses.groceries", amount: "-50.0000", unbacked: false },
        ],
      }),
      { "GET /categories": ok([...PAY_NAMES, CATEGORIES[0]]) },
    );
    const card = await openTip(await screen.findByRole("button", { name: /^Taxes \+1/ }));
    expect(within(card).queryByText("Expenses")).not.toBeInTheDocument();
    expect(within(card).getByText("75%")).toBeInTheDocument();
    expect(within(card).getByText("25%")).toBeInTheDocument();
    expect(within(card).getByText("Paid from Checking").nextElementSibling).toHaveTextContent("\u2212$200.00");
  });

  it("keeps Split from <account> seen from an account one of its lines books to, the card marking its line", async () => {
    renderPay(paycheck({ split_account_path: "assets.checking", amount: "-600.0000" }), {}, "assets.retirement");
    const cell = await screen.findByRole("button", { name: /^Split from Checking/ });
    expect(shownText(cell)).toBe("Split from Checking");
    const card = await openTip(cell);
    expect(within(card).getByText("One line of a split on Checking")).toBeInTheDocument();
    expect(within(card).getByText("Example Payroll · Nov 12, 2026 · 3 lines")).toBeInTheDocument();
    const mine = within(card).getByText("this account");
    expect(mine.parentElement).toHaveTextContent("To Example 401(k)this account");
    expect(mine.closest(".bg-success-soft")).not.toBeNull();
    expect(within(card).getByText("Deposited to Checking")).toBeInTheDocument();
    expect(within(card).getByText("Click to open the split")).toBeInTheDocument();
  });

  it("keeps a plain Hint on a split whose lines did not come with the row", async () => {
    renderPay(paycheck({ split_brief: [] }));
    const cell = await screen.findByRole("button", { name: "Split (3)" });
    const hint = await openTip(cell);
    expect(hint).toHaveTextContent(
      "A split row: one bank amount across categories and accounts. Open to edit its lines.",
    );
    // Its words are not in the button's name: the open hint describes it.
    expect(cell).toHaveAccessibleDescription(
      "A split row: one bank amount across categories and accounts. Open to edit its lines.",
    );
  });

  it("has no axe violations with the split card open", async () => {
    renderPay(paycheck());
    await openTip(await screen.findByRole("button", { name: /^Salary & wages \+2/ }));
    // The row is rendered alone, outside a page's landmarks ("region").
    const result = await axe.run(document.body, {
      rules: { "color-contrast": { enabled: false }, region: { enabled: false } },
    });
    expect(result.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target).join(", ")}`)).toEqual([]);
  });

  it("shows a waiting split card on its row; deciding it there refreshes the row", async () => {
    const card = splitSuggestion({ id: "s-9" });
    const t = row({
      id: "t-pay",
      payee: "Example Payroll",
      amount: "2550.0000",
      split_card_id: "s-9",
      split_card: {
        id: "s-9",
        lines: [
          { target: "income.salary", amount: "3000.0000" },
          { target: "expenses.taxes", amount: "-450.0000" },
        ],
        copied_from_date: "2026-10-14",
        copied_from_amount: "2500.0000",
        payee: "Example Payroll",
        schedule: null,
      },
    });
    const { user } = renderPay(t, {
      "GET /suggestions/{suggestion_id}": ok(card),
      "POST /suggestions/{suggestion_id}/decide": ok({
        suggestion: { ...card, status: "accepted" },
        split_transaction_id: "t-split",
      }),
    });
    expect(apiMock.GET).not.toHaveBeenCalledWith("/suggestions/{suggestion_id}", expect.anything());
    // "Recommended split" in the Category cell (#1486), not under the payee;
    // its preview names the lines, the total and what it copies.
    const chip = screen.getByRole("button", { name: /^Recommended split/ });
    expect(chip.closest("td")).toBe(screen.getByRole("combobox").closest("td"));
    expect(chip).toHaveAccessibleName(
      "Recommended split. Lines: Salary +$3,000.00, Taxes −$450.00. total +$2,550.00. Copied from your Oct 14, 2026 split of Example Payroll ($2,500.00)",
    );
    const tip = await openTip(chip);
    expect(tip).toHaveTextContent("Recommended split");
    expect(tip).toHaveTextContent("Copied from your Oct 14, 2026 split of Example Payroll ($2,500.00)");
    expect(tip).toHaveTextContent("+$2,550.00");
    // The preview ends with the total: no footer (#1569).
    expect(tip).not.toHaveTextContent(/Click to/);
    await user.click(chip);
    expect(apiMock.GET).toHaveBeenCalledWith("/suggestions/{suggestion_id}", {
      params: { path: { suggestion_id: "s-9" } },
    });
    await user.click(await screen.findByRole("button", { name: "Split like this" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
        params: { path: { suggestion_id: "s-9" } },
        body: { decision: "accept", reject_scope: "exact" },
      }),
    );
    // The card closes; the register reloads the row, which is split now.
    await waitFor(() => expect(screen.queryByRole("button", { name: "Split like this" })).not.toBeInTheDocument());
  });

  it("shows no card badge on a row without one", () => {
    renderPay(row());
    expect(screen.queryByRole("button", { name: /^Recommended split/ })).not.toBeInTheDocument();
  });
});

describe("RegisterRow: Transfer to X with rows to link (#798, decision 241)", () => {
  const savings = accountOut({ id: "a-2", name: "Savings", path: "assets.savings", type: "savings" });
  const partner = (over: Partial<components["schemas"]["TransferPartnerOut"]> = {}) => ({
    id: "tx-far",
    date: "2026-11-21",
    amount: "54.0000",
    payee: "Example Bank",
    description: "DEPOSIT",
    days_apart: 9,
    ...over,
  });

  function renderPicker(partners: components["schemas"]["TransferPartnersOut"]) {
    mockApi({
      "GET /categories": ok(CATEGORIES),
      "GET /accounts": ok([savings]),
      "GET /matching/transfer-partners": ok(partners),
      "PATCH /transactions/{tx_id}": ok({}),
      "POST /matching/confirm-transfer": ok({ merged_transaction_id: "t-m" }),
      "POST /matching/link-preview": ok(linkPreview()),
    });
    return renderWithProviders(
      <table>
        <tbody>
          <RegisterRow t={row()} accountPath="assets.checking" proposed={[]} fifth={null} />
        </tbody>
      </table>,
    );
  }

  async function pickSavings(user: ReturnType<typeof renderPicker>["user"]) {
    const picker = screen.getByRole("combobox", { name: "Category for Corner Grocer" });
    await screen.findByRole("option", { name: "Transfer to Savings" });
    await user.selectOptions(picker, "[assets.savings]");
  }

  it("offers the other account's rows, the nearest picked, and links it with its rule's options", async () => {
    const { user } = renderPicker({ window_days: 5, rows: [partner(), partner({ id: "tx-older", days_apart: 40 })] });
    await pickSavings(user);
    expect(apiMock.GET).toHaveBeenCalledWith("/matching/transfer-partners", {
      params: { query: { transaction_id: "tx-1", account: "assets.savings" } },
    });
    expect(await screen.findByText(/Savings has rows of the same amount/)).toBeInTheDocument();
    expect(screen.getByText(/40 days apart/)).toBeInTheDocument();
    expect(screen.getAllByRole("radio")[0]).toBeChecked();
    await screen.findByRole("checkbox", { name: /Link these automatically from now on/ });
    await user.click(screen.getByRole("button", { name: "Link" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/matching/confirm-transfer", {
        body: {
          outgoing_id: "tx-1",
          incoming_id: "tx-far",
          create_rule: false,
          link_earlier: false,
          confirm_links: null,
        },
      }),
    );
    expect(apiMock.PATCH).not.toHaveBeenCalled();
  });

  it("records the transfer as before when the person picks none", async () => {
    const { user } = renderPicker({ window_days: 5, rows: [partner()] });
    await pickSavings(user);
    await user.click(await screen.findByRole("button", { name: "None, record a transfer to Savings" }));
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/transactions/{tx_id}", {
        params: { path: { tx_id: "tx-1" } },
        body: { category: "[assets.savings]", account: "assets.checking" },
      }),
    );
    expect(apiMock.POST).not.toHaveBeenCalledWith("/matching/confirm-transfer", expect.anything());
  });

  it("converts as before when the server cannot list partners for the row", async () => {
    mockApi({
      "GET /categories": ok(CATEGORIES),
      "GET /accounts": ok([savings]),
      "GET /matching/transfer-partners": fail(422, "only a live one-sided bank transaction can be linked"),
      "PATCH /transactions/{tx_id}": ok({}),
    });
    const { user } = renderWithProviders(
      <table>
        <tbody>
          <RegisterRow t={row()} accountPath="assets.checking" proposed={[]} fifth={null} />
        </tbody>
      </table>,
    );
    await pickSavings(user);
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/transactions/{tx_id}", {
        params: { path: { tx_id: "tx-1" } },
        body: { category: "[assets.savings]", account: "assets.checking" },
      }),
    );
  });

  it("offers a row within the window too, and goes straight to the server when there is none", async () => {
    const { user } = renderPicker({ window_days: 5, rows: [partner({ days_apart: 2 })] });
    await pickSavings(user);
    expect(await screen.findByText(/Savings has a row of the same amount/)).toBeInTheDocument();
    expect(apiMock.PATCH).not.toHaveBeenCalled();
  });

  it("goes straight to the server when the account has no such row", async () => {
    const { user } = renderPicker({ window_days: 5, rows: [] });
    await pickSavings(user);
    await waitFor(() => expect(apiMock.PATCH).toHaveBeenCalled());
  });
});

describe("editing posted transactions", () => {
  it("previews a shared match and requires a separate action to remove it and save", async () => {
    const { user } = renderRow(row({ is_transfer: true, has_linked_originals: true, transfer_account_path: "assets.savings" }));
    mockApi({
      "POST /transactions/{tx_id}/edit-preview": ok({
        preview_token: "approved-version",
        affected: [
          { transaction_id: "bank", date: "2026-11-12", description: "Combined contribution", postings: [] },
          { transaction_id: "bonus", date: "2026-11-10", description: "Bonus paycheck", postings: [] },
        ],
        remove_matches: [{ id: "settlement", kind: "merge", transaction_ids: ["bank", "bonus"] }],
        deltas: [{ account: "assets.checking", amount: "4.0001", currency: "USD" }],
      }),
      "POST /transactions/{tx_id}/edit-apply": fail(409, "Preview has changed"),
    });
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit transaction…" }));
    await user.clear(screen.getByLabelText("Amount"));
    await user.type(screen.getByLabelText("Amount"), "-50");
    await user.click(screen.getByRole("button", { name: "Review edit" }));
    expect(await screen.findByText(/Bonus paycheck/)).toBeInTheDocument();
    expect(screen.getByText(/Combined contribution/)).toBeInTheDocument();
    expect(screen.getByText(/4\.0001/)).toBeInTheDocument();
    expect(apiMock.POST).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", { name: "Remove match and save edit" }));
    expect(apiMock.POST).toHaveBeenLastCalledWith("/transactions/{tx_id}/edit-apply", {
      params: { path: { tx_id: "tx-1" } },
      body: { account: "assets.checking", amount: "-50", remove_matches: true, retry_key: expect.stringMatching(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/), preview_token: "approved-version" },
    });
    expect(await screen.findByText("Preview has changed")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Close and reload register" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Back to edit" }));
    expect(screen.getByLabelText("Amount")).toHaveValue("-50");
  });

  it("sends only the edited metadata and saves without removing a match", async () => {
    const { user } = renderRow(row());
    mockApi({
      "POST /transactions/{tx_id}/edit-preview": ok({ preview_token: "v1", affected: [], remove_matches: [], deltas: [] }),
      "POST /transactions/{tx_id}/edit-apply": ok({ edit_id: "edit", transaction_id: "replacement" }),
    });
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit transaction…" }));
    await user.clear(screen.getByLabelText("Payee"));
    await user.type(screen.getByLabelText("Payee"), "Weekly shopping");
    await user.click(screen.getByRole("button", { name: "Review edit" }));
    await user.click(await screen.findByRole("button", { name: "Save edit" }));
    expect(apiMock.POST).toHaveBeenLastCalledWith("/transactions/{tx_id}/edit-apply", {
      params: { path: { tx_id: "tx-1" } },
      body: { account: "assets.checking", payee: "Weekly shopping", remove_matches: false, retry_key: expect.any(String), preview_token: "v1" },
    });
  });

  it("completes the payee of a posted row and leaves its category alone (#1591)", async () => {
    const { user } = renderRow(row());
    mockApi({
      "GET /payees": ok({ items: [{ payee: "Corner Cafe", count: 4, last_used: "2026-11-02", category: "expenses.dining" }] }),
      "POST /transactions/{tx_id}/edit-preview": ok({ preview_token: "v1", affected: [], remove_matches: [], deltas: [] }),
    });
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit transaction…" }));
    await user.clear(screen.getByLabelText("Payee"));
    await user.type(screen.getByLabelText("Payee"), "corner");
    await user.click(await screen.findByRole("option", { name: "Corner Cafe" }));
    expect(apiMock.GET).toHaveBeenCalledWith("/payees", expect.objectContaining({
      params: { query: { q: "corner", limit: 8, account: "assets.checking" } },
    }));
    await user.click(screen.getByRole("button", { name: "Review edit" }));
    expect(apiMock.POST).toHaveBeenLastCalledWith("/transactions/{tx_id}/edit-preview", {
      params: { path: { tx_id: "tx-1" } },
      body: { account: "assets.checking", payee: "Corner Cafe" },
    });
  });

  it("saves a memo with a correction only when the reviewed edit is applied", async () => {
    const { user } = renderRow(row());
    mockApi({
      "POST /transactions/{tx_id}/edit-preview": ok({ preview_token: "v1", affected: [], remove_matches: [], deltas: [] }),
      "POST /transactions/{tx_id}/edit-apply": ok({ edit_id: "edit", transaction_id: "tx-1" }),
      "PUT /transactions/{tx_id}/memo": ok(row({ memo: "Weekly shopping" })),
    });
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit transaction…" }));
    await user.type(screen.getByLabelText("Payee"), " market");
    await user.type(screen.getByLabelText("Memo"), "Weekly shopping");
    await user.click(screen.getByRole("button", { name: "Review edit" }));
    await screen.findByRole("button", { name: "Save edit" });
    expect(apiMock.PUT).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Save edit" }));
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/transactions/{tx_id}/memo", {
        params: { path: { tx_id: "tx-1" } },
        body: { memo: "Weekly shopping" },
      }),
    );
  });

  it("saves a memo alone with no correction and no review (decision 413)", async () => {
    const { user } = renderRow(row());
    mockApi({ "PUT /transactions/{tx_id}/memo": ok(row({ memo: "Weekly shopping" })) });
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit transaction…" }));
    await user.type(screen.getByLabelText("Memo"), "Weekly shopping");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(apiMock.PUT).toHaveBeenLastCalledWith("/transactions/{tx_id}/memo", {
      params: { path: { tx_id: "tx-1" } },
      body: { memo: "Weekly shopping" },
    });
    expect(apiMock.POST).not.toHaveBeenCalledWith("/transactions/{tx_id}/edit-preview", expect.anything());
  });
});

describe("tags (#1728)", () => {
  const MAINE = tagOut("Maine 2026", { description: "The summer trip", count: 24 });
  const GIFT = tagOut("Gift", { color: "pink", count: 6 });
  const WORK = tagOut("Work expense", { color: "blue" });
  const LIST = { "GET /tags": ok([MAINE, GIFT, WORK]) };

  it("shows the row's tags, then its lines', each a link to everything with that tag", async () => {
    mockApi(LIST);
    renderRow(row({ tags: [brief(MAINE)], line_tags: [brief(GIFT)] }));
    const list = screen.getByRole("list", { name: "Tags" });
    expect(within(list).getAllByRole("listitem").map((li) => li.textContent)).toEqual(["Maine 2026", "Gift"]);
    const link = within(list).getByRole("link", { name: "Maine 2026" });
    expect(link).toHaveAttribute("href", "/transactions?tag=id-maine-2026");
    expect(link.querySelector("[data-color]")).toHaveAttribute("data-color", "teal");
    // Its description comes with the tag list.
    const described = () => within(list).getByRole("link", { name: "Maine 2026" });
    await waitFor(() => expect(described()).toHaveAttribute("data-state", "closed"));
    expect(await hoverTip(described())).toHaveTextContent("The summer trip");
  });

  it("shows nothing for a row with no tags, or one from a server that sends none, and asks for no list", () => {
    renderRow(row());
    expect(screen.queryByRole("list", { name: "Tags" })).not.toBeInTheDocument();
    expect(apiMock.GET).not.toHaveBeenCalledWith("/tags");
  });

  it("saves tags alone with no correction and no review (decision 510)", async () => {
    mockApi({ ...LIST, "PUT /transactions/{tx_id}/tags": ok(row()) });
    const { user } = renderRow(row({ tags: [brief(MAINE)] }));
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit transaction…" }));
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Remove Maine 2026" }));
    await user.type(screen.getByRole("combobox", { name: "Tags" }), "wor");
    await user.click(await screen.findByRole("option", { name: "Work expense" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PUT.mock.calls).toEqual([
        ["/transactions/{tx_id}/tags", { params: { path: { tx_id: "tx-1" } }, body: { tags: ["id-work-expense"] } }],
      ]),
    );
    expect(apiMock.POST).not.toHaveBeenCalled();
  });
});

describe("editing a manual transfer no bank transaction backs (#1186, decision 230)", () => {
  const ACCOUNTS = [
    accountOut({ id: "a-1", name: "Checking", path: "assets.checking" }),
    accountOut({ id: "a-2", name: "Savings", path: "assets.savings", type: "savings" }),
  ];
  // A 200.00 transfer from Checking to Savings, as each register lists it.
  const outgoing = (over: Partial<TransactionOut> = {}) =>
    row({
      payee: null,
      description: "Monthly savings",
      origin: "human",
      amount: "-200.0000",
      balance: null,
      category_path: null,
      is_transfer: true,
      transfer_account_path: "assets.savings",
      transfer_editable: true,
      ...over,
    });
  const incoming = (over: Partial<TransactionOut> = {}) =>
    outgoing({ amount: "200.0000", account_path: "assets.savings", transfer_account_path: "assets.checking", ...over });

  function renderFrom(accountPath: string, t: TransactionOut) {
    mockApi({ "GET /categories": ok(CATEGORIES), "GET /accounts": ok(ACCOUNTS) });
    return renderWithProviders(
      <table>
        <tbody>
          <RegisterRow t={t} accountPath={accountPath} proposed={[]} />
        </tbody>
      </table>,
    );
  }
  const items = async (user: ReturnType<typeof renderWithProviders>["user"]) => {
    await user.click(screen.getByRole("button", { name: "More actions for Monthly savings" }));
    return (await screen.findAllByRole("menuitem")).map((i) => i.textContent);
  };

  it("edits an expected one in place from the account the money leaves, sending only what changed", async () => {
    const { user } = renderFrom("assets.checking", outgoing({ status: "expected" }));
    mockApi({ "PATCH /transactions/{tx_id}": ok(outgoing()) });
    // One edit action, not the manual transaction's Edit beside it.
    expect(await items(user)).toEqual(["Edit transaction…", "Mark paid", "Delete"]);
    await user.click(screen.getByRole("menuitem", { name: "Edit transaction…" }));
    const form = screen.getByRole("form", { name: "Edit this entry" });
    const amount = within(form).getByLabelText(/^Amount/);
    expect(amount).toHaveValue("-200.00");
    await user.clear(amount);
    await user.type(amount, "-250.00");
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/transactions/{tx_id}", {
        params: { path: { tx_id: "tx-1" } },
        body: { amount: "-250.00", account: "assets.checking" },
      }),
    );
  });

  it("sends its tags with the edit, only when they changed (#1728)", async () => {
    const { user } = renderFrom("assets.checking", outgoing({ status: "expected" }));
    mockApi({ "GET /tags": ok([tagOut("Maine 2026")]), "PATCH /transactions/{tx_id}": ok(outgoing()) });
    await items(user);
    await user.click(screen.getByRole("menuitem", { name: "Edit transaction…" }));
    const form = screen.getByRole("form", { name: "Edit this entry" });
    await user.click(within(form).getByRole("combobox", { name: "Tags" }));
    await user.click(await screen.findByRole("option", { name: "Maine 2026" }));
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/transactions/{tx_id}", {
        params: { path: { tx_id: "tx-1" } },
        body: expect.objectContaining({ tags: ["id-maine-2026"] }),
      }),
    );
  });

  it("edits a pending one from the account the money arrives in: the amount is that account's side", async () => {
    const { user } = renderFrom("assets.savings", incoming({ status: "pending" }));
    mockApi({ "PATCH /transactions/{tx_id}": ok(incoming()) });
    expect(await items(user)).toContain("Edit transaction…");
    await user.click(screen.getByRole("menuitem", { name: "Edit transaction…" }));
    const form = screen.getByRole("form", { name: "Edit this entry" });
    expect(within(form).getByLabelText(/^Amount/)).toHaveValue("200.00");
    await user.clear(within(form).getByLabelText(/^Amount/));
    await user.type(within(form).getByLabelText(/^Amount/), "250.00");
    await user.clear(within(form).getByLabelText("Date"));
    await user.type(within(form).getByLabelText("Date"), "2026-11-14");
    await user.type(within(form).getByLabelText("Payee"), "Example Bank");
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/transactions/{tx_id}", {
        params: { path: { tx_id: "tx-1" } },
        body: { date: "2026-11-14", payee: "Example Bank", amount: "250.00", account: "assets.savings" },
      }),
    );
  });

  it("completes the payee of a manual entry (#1591)", async () => {
    const { user } = renderFrom("assets.savings", incoming({ status: "pending" }));
    mockApi({
      "GET /payees": ok({ items: [{ payee: "Example Bank", count: 4, last_used: "2026-11-02", category: null }] }),
      "PATCH /transactions/{tx_id}": ok(incoming()),
    });
    await items(user);
    await user.click(screen.getByRole("menuitem", { name: "Edit transaction…" }));
    const form = screen.getByRole("form", { name: "Edit this entry" });
    await user.type(within(form).getByLabelText("Payee"), "exam");
    await screen.findByRole("option", { name: "Example Bank" });
    await user.keyboard("{ArrowDown}{Enter}");
    expect(apiMock.PATCH).not.toHaveBeenCalled();
    await user.keyboard("{Enter}");
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/transactions/{tx_id}", {
        params: { path: { tx_id: "tx-1" } },
        body: { payee: "Example Bank" },
      }),
    );
  });

  it("shows the server's refusal of an amount that would reverse the transfer, and keeps the form", async () => {
    const { user } = renderFrom("assets.savings", incoming({ status: "pending" }));
    mockApi({
      "PATCH /transactions/{tx_id}": fail(422, "the amount would reverse the transfer's direction: void it and enter it the other way"),
    });
    await items(user);
    await user.click(screen.getByRole("menuitem", { name: "Edit transaction…" }));
    const form = screen.getByRole("form", { name: "Edit this entry" });
    await user.clear(within(form).getByLabelText(/^Amount/));
    await user.type(within(form).getByLabelText(/^Amount/), "-200.00");
    await user.click(within(form).getByRole("button", { name: "Save" }));
    expect(await within(form).findByRole("alert")).toHaveTextContent("would reverse the transfer's direction");
    expect(within(form).getByLabelText(/^Amount/)).toHaveValue("-200.00");
  });

  it.each([
    ["assets.checking", outgoing(), "-250.00"],
    ["assets.savings", incoming(), "250.00"],
  ])("corrects a posted one from %s through the reviewed edit, both accounts' changes shown", async (accountPath, t, typed) => {
    const { user } = renderFrom(accountPath, t);
    mockApi({
      "POST /transactions/{tx_id}/edit-preview": ok({
        preview_token: "v1",
        affected: [],
        remove_matches: [],
        deltas: [
          { account: "assets.checking", amount: "-50.0000", currency: "USD" },
          { account: "assets.savings", amount: "50.0000", currency: "USD" },
        ],
      }),
      "POST /transactions/{tx_id}/edit-apply": ok({ edit_id: "edit", transaction_id: "replacement" }),
    });
    expect(await items(user)).toContain("Edit transaction…");
    await user.click(screen.getByRole("menuitem", { name: "Edit transaction…" }));
    await user.clear(screen.getByLabelText("Amount"));
    await user.type(screen.getByLabelText("Amount"), typed);
    await user.click(screen.getByRole("button", { name: "Review edit" }));
    // The amount is this register's side, named by its account.
    expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/edit-preview", {
      params: { path: { tx_id: "tx-1" } },
      body: { account: accountPath, amount: typed },
    });
    const review = await screen.findByRole("region", { name: "Review transaction edit" });
    expect(review).toHaveTextContent("Checking -$50.00");
    expect(review).toHaveTextContent("Savings +$50.00");
    await user.click(within(review).getByRole("button", { name: "Save edit" }));
    expect(apiMock.POST).toHaveBeenLastCalledWith("/transactions/{tx_id}/edit-apply", {
      params: { path: { tx_id: "tx-1" } },
      body: { account: accountPath, amount: typed, remove_matches: false, retry_key: expect.any(String), preview_token: "v1" },
    });
  });

  it("offers no in-place edit on a pending transfer a bank transaction backs", async () => {
    const { user } = renderFrom("assets.checking", outgoing({ status: "pending", origin: "system", transfer_editable: false }));
    const menu = screen.queryByRole("button", { name: "More actions for Monthly savings" });
    if (menu) {
      await user.click(menu);
      expect(screen.queryByRole("menuitem", { name: "Edit transaction…" })).not.toBeInTheDocument();
      expect(screen.queryByRole("menuitem", { name: "Find transfer" })).not.toBeInTheDocument();
    }
  });

  it("finds a posted bank transfer for a pending transfer from the register", async () => {
    const { user } = renderFrom("assets.checking", outgoing({
      status: "pending",
      transfer_editable: true,
    }));
    mockApi({
      "GET /expected/{transaction_id}/candidates": ok(candidatesOut([
        candidateOut(1, { payee: "Bank transfer" }),
      ])),
      "POST /expected/{transaction_id}/link": ok({}),
    });
    await items(user);
    await user.click(screen.getByRole("menuitem", { name: "Find transfer" }));
    await user.click(await screen.findByRole("button", { name: /Bank transfer/ }));
    expect(apiMock.POST).toHaveBeenCalledWith("/expected/{transaction_id}/link", {
      params: { path: { transaction_id: "tx-1" } },
      body: { posted_id: "bank-1" },
    });
  });

  it("uses a clearing mark for a transfer instead of status badges", () => {
    renderRow(outgoing({
      status: "pending", unmatched: "transfer_side",
      clearing_status: "not_cleared", clearing_date: "2026-11-12",
    }), { showClearing: true });
    expect(screen.getByRole("button", { name: /^Not cleared:/ })).toBeInTheDocument();
    expect(screen.queryByText("Pending")).not.toBeInTheDocument();
    expect(screen.queryByText("waiting for its bank transaction")).not.toBeInTheDocument();
  });
});
