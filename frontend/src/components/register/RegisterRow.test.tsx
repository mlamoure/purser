import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { components } from "../../api/schema";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { accountOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { RegisterRow, isHandEntry } from "./RegisterRow";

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
  needs_review: false,
  schedule_id: null,
  schedule_pinned: false,
  split_lines: 0,
  split_unbacked: false,
  securities_trade: false,
  securities_trade_locked: false,
  balance_adjustment: false,
  value_change: false,
  money_put_in: false,
  starting_balance: false,
  opening_balance: false,
  opening_cash: false,
  created_at: "2026-11-12T12:00:00Z",
  ...over,
});

function renderRow(t: TransactionOut, { proposed = [] as MatchOut[], fifth = null as React.ReactNode } = {}) {
  mockApi({ "GET /categories": ok(CATEGORIES), "GET /accounts": ok([]) });
  return renderWithProviders(
    <table>
      <tbody>
        <RegisterRow t={t} accountPath="assets.checking" candidates={[]} proposed={proposed} fifth={fifth} />
      </tbody>
    </table>,
  );
}

const tagsOf = () => within(screen.getByRole("row")).queryAllByText(/./, { selector: "span.rounded-full" });

describe("RegisterRow history (#981)", () => {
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

describe("RegisterRow tags (#824)", () => {
  it("shows nothing for a posted row, and the payee with its description under it", () => {
    renderRow(row());
    expect(screen.getByText("Corner Grocer")).toBeInTheDocument();
    expect(screen.getByText("CHECKCARD 1112 CORNER GROCER")).toBeInTheDocument();
    expect(tagsOf()).toHaveLength(0);
    expect(screen.queryByText("posted")).not.toBeInTheDocument();
  });

  it("tags a pending row, a void row, an auto-linked transfer and a pinned occurrence", () => {
    const views = [
      [row({ status: "pending" }), "Pending"],
      [row({ status: "void" }), "Void"],
      [
        row({ is_transfer: true, origin: "system", category_path: null, transfer_account_path: "assets.savings" }),
        "auto-linked",
      ],
      [row({ status: "expected", schedule_id: "s-1", schedule_pinned: true }), "pinned"],
    ] as const;
    for (const [t, tag] of views) {
      const view = renderRow(t);
      expect(screen.getByText(tag, { selector: "span" })).toBeInTheDocument();
      view.unmount();
    }
  });

  it("tags a voided row VOID under the payee, a voided pending once (#637)", () => {
    const voidOf = (prior: "posted" | "pending") => ({
      void_id: "v-1",
      original_id: "tx-0",
      reason: "information_only" as const,
      duplicate_of: null,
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
      expect(tagsOf().map((tag) => tag.textContent)).toEqual(["VOID"]);
      expect(screen.getByText("VOID").closest("td")).toHaveTextContent(/^Corner Grocer/);
      expect(screen.getByText("Voided: information only")).toBeInTheDocument();
      expect(screen.getByRole("row")).toHaveClass("opacity-50");
      view.unmount();
    }
  });

  it("links a scheduled row to its schedules beside the description", () => {
    renderRow(row({ schedule_id: "s-1" }));
    const link = screen.getByRole("link", { name: "scheduled" });
    expect(link).toHaveAttribute("href", "/schedules");
    expect(link.parentElement).toHaveTextContent("CHECKCARD 1112 CORNER GROCER · scheduled");
  });

  it("tags a row that needs review, its reason the tooltip", () => {
    renderRow(row({ needs_review: true, review_reason: "uncategorized", category_path: "expenses.uncategorized" }));
    const tag = screen.getByText(/^Needs review/);
    expect(tag).toHaveAttribute("title", expect.stringContaining("no category"));
    // An uncategorized row keeps a visible outline on its picker.
    expect(screen.getByRole("combobox", { name: "Category for Corner Grocer" })).toHaveClass("border-border");
  });

  it("reads a categorized row's picker as text", () => {
    renderRow(row());
    expect(screen.getByRole("combobox", { name: "Category for Corner Grocer" })).toHaveClass("border-transparent");
  });

  it("labels an opening balance a file import recorded, with its tooltip and no picker", () => {
    renderRow(
      row({ payee: "Opening Balance", category_path: null, starting_balance: true, opening_balance: true }),
    );
    expect(screen.getByText("Opening balance", { selector: "span" })).toHaveAttribute(
      "title",
      expect.stringMatching(/^What the account held when the imported file began/),
    );
    expect(screen.queryByText("Starting balance", { selector: "span" })).not.toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "Category for Opening Balance" })).not.toBeInTheDocument();
  });

  it("labels a brokerage account's opening cash, with its tooltip and no picker (#688)", () => {
    renderRow(row({ payee: "Example Brokerage", category_path: null, starting_balance: true, opening_cash: true }));
    expect(screen.getByText("Opening cash", { selector: "span" })).toHaveAttribute(
      "title",
      expect.stringMatching(/the broker's balance less its holdings/),
    );
    expect(screen.queryByText("Starting balance", { selector: "span" })).not.toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "Category for Example Brokerage" })).not.toBeInTheDocument();
  });

  it.each([
    ["rule", "by a rule"],
    ["ai", "by AI"],
    ["deterministic", "automatic"],
    ["hand_entry", "manual"],
    ["person", "manual"],
  ])("tags the category's provenance %s quietly beside it", (source, label) => {
    renderRow(row({ category_source: source }));
    const tag = screen.getByText(label);
    expect(tag).not.toHaveClass("bg-warning-soft");
    expect(tag.parentElement).toContainElement(screen.getByRole("combobox"));
    // Its meaning is read out with it, not only shown on hover.
    expect(tag.querySelector(".sr-only")?.textContent).toBe(`: ${tag.getAttribute("title")}`);
  });

  it("tags a hand entry, with no balance figure and its own menu", async () => {
    const entry = row({ status: "expected", origin: "human", balance: null });
    expect(isHandEntry(entry)).toBe(true);
    const { user } = renderRow(entry, { fifth: null });
    const tag = screen.getByText("Manual entry");
    expect(tag).toHaveAttribute("title", "Not in the balance until the bank's row arrives and matches it");
    // A screen reader hears what it means, as with "Needs review".
    expect(tag).toHaveTextContent("Manual entry: Not in the balance until the bank's row arrives and matches it");
    expect(tag.querySelector(".sr-only")).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    expect(screen.getAllByRole("menuitem").map((i) => i.textContent)).toEqual(["Edit", "Mark paid", "Delete"]);
  });

  it("takes an API token's entry for a manual entry too, with no tag naming an agent (#981)", () => {
    const entry = row({ status: "expected", origin: "agent", balance: null });
    expect(isHandEntry(entry)).toBe(true);
    renderRow(entry);
    expect(tagsOf().map((tag) => tag.firstChild?.textContent)).toEqual(["Manual entry"]);
    expect(screen.getByRole("row")).not.toHaveTextContent(/agent/i);
  });

  it("tags no row of any origin \"by your agent\" (#981)", () => {
    for (const status of ["posted", "pending", "expected"] as const) {
      const view = renderRow(row({ origin: "agent", status }));
      expect(screen.queryByText(/by your agent/)).not.toBeInTheDocument();
      view.unmount();
    }
  });

  it("reads both a manual entry's category and one chosen when pending as manual, with one tooltip (#981)", () => {
    const titles = (["hand_entry", "person"] as const).map((source) => {
      const view = renderRow(row({ category_source: source }));
      const title = screen.getByText("manual").getAttribute("title");
      expect(screen.queryByText(/from your entry|chosen when pending/)).not.toBeInTheDocument();
      view.unmount();
      return title;
    });
    expect(titles[0]).toBe(
      "A person or an API token chose this category: on a manual entry this row settled, or on the pending row before it posted.",
    );
    expect(titles[1]).toBe(titles[0]);
  });

  it.each([
    ["import", "a manual import's uncleared row"],
    ["system", "an older copy an undone match left"],
  ])("tags an expected row of origin %s (%s) plain Expected, not Manual entry", async (origin) => {
    const t = row({ status: "expected", origin, balance: null });
    expect(isHandEntry(t)).toBe(false);
    const { user } = renderRow(t);
    expect(screen.queryByText("Manual entry")).not.toBeInTheDocument();
    const tag = screen.getByText("Expected", { selector: "span" });
    expect(tag).toHaveTextContent("Expected: Not in the balance until the bank's row matches it");
    // It waits for a bank row too: Mark paid and Delete, but no Edit.
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    expect(screen.getAllByRole("menuitem").map((i) => i.textContent)).toEqual(["Mark paid", "Delete"]);
  });

  it("does not take a schedule's occurrence for a hand entry", () => {
    renderRow(row({ status: "expected", schedule_id: "s-1" }));
    expect(screen.queryByText("Manual entry")).not.toBeInTheDocument();
    expect(screen.getByText("Expected", { selector: "span" })).toBeInTheDocument();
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
    expected_date: "2026-11-10",
    score: 0.7,
    state: "proposed",
    variance: "-6.4000",
    variance_ratio: null,
  } as MatchOut;

  it("matches a proposed expected row, or says not this one", async () => {
    const { user } = renderRow(row(), { proposed: [match] });
    mockApi({ "POST /matching/{match_id}/confirm": ok({}), "POST /matching/{match_id}/reject": ok({}) });
    expect(screen.getByText(/Matches the expected City Power, -\$90.00 on Nov 10/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Match" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/matching/{match_id}/confirm", { params: { path: { match_id: "m-1" } } });
    await user.click(screen.getByRole("button", { name: "Not this one" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/matching/{match_id}/reject", { params: { path: { match_id: "m-1" } } });
  });

  it("posts or voids an agent's pending row", async () => {
    const { user } = renderRow(row({ origin: "agent", status: "pending" }));
    mockApi({ "POST /transactions/{tx_id}/post": ok({}), "POST /transactions/{tx_id}/void": ok({}) });
    await user.click(screen.getByRole("button", { name: "Post" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/post", { params: { path: { tx_id: "tx-1" } } });
    await user.click(screen.getByRole("button", { name: "Void" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/void", { params: { path: { tx_id: "tx-1" } } });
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

  it("offers Override, Mark paid and Skip on a schedule's occurrence; Skip voids it", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user } = renderRow(row({ status: "expected", schedule_id: "s-1", balance: null }));
    mockApi({ "POST /transactions/{tx_id}/void": ok({}) });
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    expect(screen.getAllByRole("menuitem").map((i) => i.textContent)).toEqual(["Override", "Mark paid", "Skip"]);
    await user.click(screen.getByRole("menuitem", { name: "Skip" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/void", { params: { path: { tx_id: "tx-1" } } });
    confirm.mockRestore();
  });

  it("edits a hand entry, sending only what changed", async () => {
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

  it("deletes a hand entry by voiding it, behind a confirm", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user } = renderRow(row({ status: "expected", origin: "human", balance: null }));
    mockApi({ "POST /transactions/{tx_id}/void": ok({}) });
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    await user.click(screen.getByRole("menuitem", { name: "Delete" }));
    expect(confirm).toHaveBeenCalled();
    expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/void", { params: { path: { tx_id: "tx-1" } } });
    confirm.mockRestore();
  });

  it("marks a hand entry paid against a posted row", async () => {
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

  it("shows the server's refusal when a hand entry is made a transfer that would lose a side", async () => {
    const refusal =
      "Only Checking has a bank feed, so this can't wait for the bank. When the bank's row arrives on Checking, choose “Transfer to Savings” as its category.";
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
            candidates={[]}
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
