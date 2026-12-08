import { act, screen, waitFor, within } from "@testing-library/react";
import axe from "axe-core";
import { describe, expect, it, vi } from "vitest";
import type { components } from "../../api/schema";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { accountOut, linkPreview, splitSuggestion } from "../../test/fixtures";
import { shownText } from "../../test/a11y";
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
  transfer_editable: false,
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

/** Focus a tooltip's trigger (a keyboard opens it at once) and return the
 * open tooltip's card or chip. */
async function openTip(trigger: HTMLElement): Promise<HTMLElement> {
  act(() => trigger.focus());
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
  it("confirms a pending bank row’s suggested category only when chosen", async () => {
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
      expect(tagsOf().map((tag) => tag.firstChild?.textContent)).toEqual(["VOID"]);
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

  it("tags a row that needs review, its reason an Explainer (#1114) and part of its name", async () => {
    renderRow(row({ needs_review: true, review_reason: "uncategorized", category_path: "expenses.uncategorized" }));
    const tag = screen.getByText(/^Needs review/);
    expect(tag).not.toHaveAttribute("title");
    expect(tag).toHaveTextContent(
      "Needs review: no category. A bank-sync row with no category. Give it one and it no longer needs review.",
    );
    expect(tag).toHaveAttribute("tabindex", "0");
    const tip = await openTip(tag);
    expect(shown(tip)).toEqual([
      "Needs review: no category",
      "A bank-sync row with no category.",
      "Give it one and it no longer needs review.",
    ]);
    // The tag already says it: the card is not read a second time.
    expect(tip).toHaveAttribute("aria-hidden", "true");
    expect(tag).not.toHaveAttribute("aria-describedby");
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

  it.each([
    ["rule", "by a rule", "Category from a rule"],
    ["ai", "by AI", "Category chosen by AI"],
    ["deterministic", "automatic", "Automatic category"],
    ["hand_entry", "manual", "Manual category"],
    ["person", "manual", "Manual category"],
    ["schedule", "schedule", "Category from a schedule"],
  ])("tags the category's provenance %s quietly beside it", async (source, label, title) => {
    renderRow(row({ category_source: source }));
    const tag = screen.getByText(label);
    expect(tag).not.toHaveClass("bg-warning-soft");
    expect(tag.parentElement).toContainElement(screen.getByRole("combobox"));
    // Its meaning is read out with it, not only shown on hover: the same
    // words the Explainer shows under its name.
    const tip = await openTip(tag);
    const [name, ...words] = shown(tip);
    expect(name).toBe(title);
    expect(tag.querySelector(".sr-only")?.textContent).toBe(`: ${words.join(" ")}`);
  });

  it("tags a hand entry, with no balance figure and its own menu", async () => {
    const entry = row({ status: "expected", origin: "human", balance: null });
    expect(isHandEntry(entry)).toBe(true);
    const { user } = renderRow(entry, { fifth: null });
    const tag = screen.getByText("Manual entry");
    expect(tag).not.toHaveAttribute("title");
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
    const words = (["hand_entry", "person"] as const).map((source) => {
      const view = renderRow(row({ category_source: source }));
      const said = screen.getByText("manual").querySelector(".sr-only")?.textContent;
      expect(screen.queryByText(/from your entry|chosen when pending/)).not.toBeInTheDocument();
      view.unmount();
      return said;
    });
    expect(words[0]).toBe(
      ": A person or an API token chose this category: on a manual entry this row settled, or on the pending row before it posted.",
    );
    expect(words[1]).toBe(words[0]);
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

  it.each(["human", "agent"])(
    "treats a pending row a %s entered like any other: Post and Void… in its menu, no button of its own (#1186)",
    async (origin) => {
      const { user } = renderRow(row({ origin, status: "pending" }));
      mockApi({ "POST /transactions/{tx_id}/post": ok({}), "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }) });
      const inRow = within(screen.getByRole("row"));
      expect(inRow.queryByRole("button", { name: "Post" })).not.toBeInTheDocument();
      expect(inRow.queryByRole("button", { name: "Void" })).not.toBeInTheDocument();
      const more = screen.getByRole("button", { name: "More actions for Corner Grocer" });
      await user.click(more);
      expect(screen.getAllByRole("menuitem").map((i) => i.textContent)).toEqual(["Post", "Split…", "Void…"]);
      // Void… asks why, as it does for every row.
      await user.click(screen.getByRole("menuitem", { name: "Void…" }));
      expect(await screen.findByRole("form", { name: "Void this transaction" })).toBeInTheDocument();
      expect(apiMock.POST).not.toHaveBeenCalled();
      await user.click(more);
      await user.click(screen.getByRole("menuitem", { name: "Post" }));
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/post", { params: { path: { tx_id: "tx-1" } } });
    },
  );

  it("offers no Post on a bank's pending row: the bank posts it", async () => {
    const { user } = renderRow(row({ origin: "import", status: "pending" }));
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    expect(screen.getAllByRole("menuitem").map((i) => i.textContent)).toEqual(["Void…"]);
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
          <RegisterRow t={t} accountPath="assets.checking" candidates={[]} proposed={[]} />
        </tbody>
      </table>,
    );
  };
  /** The payee cell's lines: the name, then what is under it. */
  const payeeLines = () =>
    [...screen.getByRole("row").querySelectorAll("td")[1].querySelectorAll(":scope > div > span")].map(
      (line) => line.textContent,
    );

  it("reads Transfer to X on money out, with the payee and description under it", async () => {
    renderTransfer(transfer());
    await screen.findByText("Transfer to Reserve Savings", { selector: "span" });
    expect(payeeLines()).toEqual(["Transfer to Reserve Savings", "Corner Grocer · CHECKCARD 1112 CORNER GROCER"]);
    // The category cell is still the transfer picker.
    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Category for Corner Grocer" })).toHaveDisplayValue(
        "Transfer to Reserve Savings",
      ),
    );
  });

  it("reads Transfer from X on money in", async () => {
    renderTransfer(transfer({ amount: "54.0000", payee: null, description: "Monthly saving" }));
    await screen.findByText("Transfer from Reserve Savings", { selector: "span" });
    expect(payeeLines()).toEqual(["Transfer from Reserve Savings", "Monthly saving"]);
  });

  it.each([
    ["the description Purser writes for a transfer", { payee: null, description: "Transfer Checking -> Reserve Savings" }],
    ["text that only repeats the name", { payee: null, description: "transfer to reserve savings" }],
    ["nothing", { payee: null, description: null }],
  ])("shows no second line for %s", async (_what, over) => {
    renderTransfer(transfer(over));
    await screen.findByText("Transfer to Reserve Savings", { selector: "span" });
    expect(payeeLines()).toEqual(["Transfer to Reserve Savings"]);
  });

  it("keeps the scheduled link and the tags under a transfer's name", async () => {
    renderTransfer(transfer({ status: "expected", schedule_id: "s-1", payee: null, description: "Monthly saving" }));
    await screen.findByText("Transfer to Reserve Savings", { selector: "span" });
    expect(payeeLines()).toEqual(["Transfer to Reserve Savings", "Monthly saving · scheduled", "Expected: Expected from a scheduled transaction; not in the balance yet"]);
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
          <RegisterRow t={row()} accountPath="assets.checking" candidates={[]} proposed={[]} aiConfigured />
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
    expect(screen.getByText("Merged")).toBeInTheDocument();
    expect(
      screen.getByText("covers: EXAMPLE PAYROLL Nov 14, 2026 $400.00 + EXAMPLE BONUS Nov 14, 2026 $200.00"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
    expect(screen.queryByText(/split_clearing|Split clearing/i)).not.toBeInTheDocument();
    // Its category is the merge: no provenance tag, no split or void.
    expect(screen.queryByText("manual")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /More actions/ }));
    expect(screen.getByRole("menuitem", { name: "Edit transaction…" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: /Void|Split/ })).not.toBeInTheDocument();
  });

  it("says when Purser matched the row automatically", () => {
    renderRow(record({ merge: { merge_id: "m-2", automatic: true, covers: [] } }));
    expect(screen.getByText("matched automatically")).toBeInTheDocument();
  });

  it("unmerges behind a confirm", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    const { user } = renderRow(record());
    mockApi({ "DELETE /merges/{merge_id}": ok({}) });
    const unmerge = screen.getByRole("button", { name: "Unmerge EXAMPLE PLAN CONTRIBUTION" });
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
    ["waiting", "waiting for its bank row"],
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
    expect(tagsOf().map((t) => t.firstChild?.textContent)).toContain(label);
    // The source register's "no matching row yet" is not repeated here.
    expect(screen.queryByText("no matching row yet")).not.toBeInTheDocument();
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
  const renderPay = (t: TransactionOut, routes: Parameters<typeof mockApi>[0] = {}, accountPath = "assets.checking") => {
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
          <RegisterRow t={t} accountPath={accountPath} candidates={[]} proposed={[]} />
        </tbody>
      </table>,
    );
  };

  it("names a split by its main line and the count of the others; the name lists every line", async () => {
    const { user } = renderPay(paycheck());
    const cell = await screen.findByRole("button", { name: /^Salary & wages \+2/ });
    expect(cell).toHaveAccessibleName(
      "Salary & wages +2. Split: Salary & wages $4,000.00; Taxes -$900.00; To Example 401(k) -$600.00 (waiting for its bank row)",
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
    const waiting = within(card).getByText("Waiting for its bank row");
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
    const t = row({ id: "t-pay", payee: "Example Payroll", amount: "2550.0000", split_card_id: "s-9" });
    const { user } = renderPay(t, {
      "GET /suggestions/{suggestion_id}": ok(card),
      "POST /suggestions/{suggestion_id}/decide": ok({
        suggestion: { ...card, status: "accepted" },
        split_transaction_id: "t-split",
      }),
    });
    expect(apiMock.GET).not.toHaveBeenCalledWith("/suggestions/{suggestion_id}", expect.anything());
    await user.click(screen.getByRole("button", { name: "Split like last time?" }));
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

  it("shows no card tag on a row without one", () => {
    renderPay(row());
    expect(screen.queryByRole("button", { name: "Split like last time?" })).not.toBeInTheDocument();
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
          <RegisterRow t={row()} accountPath="assets.checking" candidates={[]} proposed={[]} fifth={null} />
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
      "GET /matching/transfer-partners": fail(422, "only a live one-sided bank row can be linked"),
      "PATCH /transactions/{tx_id}": ok({}),
    });
    const { user } = renderWithProviders(
      <table>
        <tbody>
          <RegisterRow t={row()} accountPath="assets.checking" candidates={[]} proposed={[]} fifth={null} />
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
    await user.clear(screen.getByLabelText("Description"));
    await user.type(screen.getByLabelText("Description"), "Weekly shopping");
    await user.click(screen.getByRole("button", { name: "Review edit" }));
    await user.click(await screen.findByRole("button", { name: "Save edit" }));
    expect(apiMock.POST).toHaveBeenLastCalledWith("/transactions/{tx_id}/edit-apply", {
      params: { path: { tx_id: "tx-1" } },
      body: { account: "assets.checking", description: "Weekly shopping", remove_matches: false, retry_key: expect.any(String), preview_token: "v1" },
    });
  });
});

describe("editing a hand-made transfer no bank row backs (#1186, decision 230)", () => {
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
          <RegisterRow t={t} accountPath={accountPath} candidates={[]} proposed={[]} />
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
    // One edit action, not the hand entry's Edit beside it.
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

  it("offers no in-place edit on a pending transfer a bank row backs", async () => {
    const { user } = renderFrom("assets.checking", outgoing({ status: "pending", origin: "system", transfer_editable: false }));
    const menu = screen.queryByRole("button", { name: "More actions for Monthly savings" });
    if (menu) {
      await user.click(menu);
      expect(screen.queryByRole("menuitem", { name: "Edit transaction…" })).not.toBeInTheDocument();
    }
  });

  it("tags a pending transfer whose side the bank has not shown, with a Hint that the row joins it", async () => {
    renderFrom("assets.checking", outgoing({ status: "pending", unmatched: "transfer_side" }));
    const tag = screen.getByText("waiting for its bank row");
    expect(await openTip(tag)).toHaveTextContent(
      "This transfer counts on both accounts now. The bank's row joins it when it arrives",
    );
  });
});
