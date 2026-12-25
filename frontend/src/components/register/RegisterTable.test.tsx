import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { components } from "../../api/schema";
import { apiMock, mockApi, ok } from "../../test/api";
import { accountOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { RegisterTable } from "./RegisterTable";

type TransactionOut = components["schemas"]["TransactionOut"];

const row = (over: Partial<TransactionOut> = {}): TransactionOut => ({
  id: "tx-1",
  date: "2026-11-12",
  payee: "Corner Grocer",
  description: null,
  status: "posted",
  origin: "import",
  amount: "-54.0000",
  balance: "6654.0000",
  account_path: "assets.checking",
  category_path: null,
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

const routes = () =>
  mockApi({
    "GET /categories": ok([]),
    "GET /accounts": ok([
      accountOut({ id: "a-1", name: "Checking", path: "assets.checking" }),
      accountOut({ id: "a-2", name: "Savings", path: "assets.savings", type: "savings" }),
    ]),
    "GET /matching/transfer-candidates": ok([]),
    "GET /matching/proposed": ok([]),
  });

describe("RegisterTable (#824)", () => {
  it("uses the returned edit receipt to undo a saved transaction edit", async () => {
    routes();
    mockApi({
      "POST /transactions/{tx_id}/edit-preview": ok({ preview_token: "v1", affected: [], remove_matches: [], deltas: [] }),
      "POST /transactions/{tx_id}/edit-apply": ok({ transaction_id: "replacement", edit_id: "edit-1" }),
      "POST /transactions/edits/{edit_id}/undo": ok({ transaction_id: "restored", edit_id: "edit-1" }),
    });
    const { user } = renderWithProviders(<RegisterTable accountPath="assets.checking" items={[row()]} />);
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit transaction…" }));
    await user.type(screen.getByLabelText("Payee"), " weekly");
    await user.click(screen.getByRole("button", { name: "Review edit" }));
    await user.click(await screen.findByRole("button", { name: "Save edit" }));
    await user.click(await screen.findByRole("button", { name: "Undo edit" }));
    expect(apiMock.POST).toHaveBeenLastCalledWith("/transactions/edits/{edit_id}/undo", {
      params: { path: { edit_id: "edit-1" } },
    });
  });

  it("offers the bank text of a match made here, under the bank's row (#1622)", async () => {
    routes();
    mockApi({
      "GET /transactions": ok({ items: [row({ id: "tx-bank", payee: "CRNR GRCR 4471" })], total: 1, limit: 50, offset: 0 }),
      "POST /matching/match": ok({ bank_text: { schedule_id: "s-1", accepted: false, offer: "CRNR GRCR" } }),
    });
    const expected = row({ status: "expected", origin: "human", balance: null });
    const { user } = renderWithProviders(
      <RegisterTable accountPath="assets.checking" items={[expected, row({ id: "tx-bank", payee: "CRNR GRCR 4471" })]} />,
    );
    await user.click(screen.getByRole("button", { name: "More actions for Corner Grocer" }));
    await user.click(screen.getByRole("menuitem", { name: "Mark paid" }));
    const picker = within((await screen.findByText(/Which bank row paid this/)).parentElement!);
    await user.click(await picker.findByRole("button", { name: /CRNR GRCR 4471/ }));
    const offer = await screen.findByLabelText("Also match this bank text next time");
    const under = offer.closest("tr");
    expect(under?.previousElementSibling).toHaveTextContent("CRNR GRCR 4471");
  });

  it("has the register's six columns, the balance fifth; a row with no balance shows none", () => {
    routes();
    renderWithProviders(
      <RegisterTable
        accountPath="assets.checking"
        items={[row(), row({ id: "tx-2", payee: "Book Shop", status: "expected", balance: null })]}
      />,
    );
    expect(screen.getAllByRole("columnheader").map((h) => h.textContent)).toEqual([
      "Date",
      "Payee",
      "Category",
      "Amount",
      "Balance",
      "Actions",
    ]);
    const cells = (name: string) => within(screen.getByText(name).closest("tr")!).getAllByRole("cell");
    expect(cells("Corner Grocer")[4]).toHaveTextContent("$6,654.00");
    expect(cells("Book Shop")[4]).toHaveTextContent(/^$/);
  });

  it("names each row's account instead of a balance in a list across every account (#825)", async () => {
    routes();
    renderWithProviders(
      <RegisterTable
        items={[row(), row({ id: "tx-2", payee: "Interest", amount: "1.2000", account_path: "assets.savings" })]}
        prepare={(t) => (t.payee === "Interest" ? { ...t, payee: "Interest paid" } : t)}
      />,
    );
    expect(screen.getByRole("columnheader", { name: "Account" })).toBeInTheDocument();
    expect(await screen.findByRole("link", { name: "Savings" })).toHaveAttribute("href", "/accounts/a-2");
    expect(screen.getByRole("link", { name: "Checking" })).toHaveAttribute("href", "/accounts/a-1");
    // `prepare` shapes a row before it is shown.
    expect(screen.getByText("Interest paid")).toBeInTheDocument();
    expect(screen.queryByText("$6,654.00")).not.toBeInTheDocument();
  });

  it("marks an expected row paid as entered on each row's own account when that account has no feed (#1186)", async () => {
    routes();
    mockApi({
      "GET /accounts": ok([
        accountOut({ id: "a-1", name: "Checking", path: "assets.checking", connection_id: "conn-1" }),
        accountOut({ id: "a-3", name: "Wallet", path: "assets.wallet", type: "cash" }),
      ]),
      "GET /transactions": ok({ items: [], total: 0, limit: 25, offset: 0 }),
      "POST /transactions/{tx_id}/post": ok({}),
    });
    const { user } = renderWithProviders(
      <RegisterTable
        items={[
          row({ id: "tx-bill", payee: "Example Water Co", status: "expected", schedule_id: "s-1", balance: null }),
          row({ id: "tx-cash", payee: "Example Allowance", status: "expected", schedule_id: "s-2", balance: null, account_path: "assets.wallet" }),
        ]}
      />,
    );
    await screen.findByRole("link", { name: "Wallet" });
    // The fed account still asks which bank row paid.
    await user.click(screen.getByRole("button", { name: "More actions for Example Water Co" }));
    await user.click(await screen.findByRole("menuitem", { name: "Mark paid" }));
    expect(await screen.findByText(/Which bank row paid this/)).toBeInTheDocument();
    // The account with no feed posts the row as entered.
    await user.click(screen.getByRole("button", { name: "More actions for Example Allowance" }));
    await user.click(await screen.findByRole("menuitem", { name: "Mark paid" }));
    await user.click(
      within(screen.getByRole("group", { name: "Mark Example Allowance paid" })).getByRole("button", { name: "Paid" }),
    );
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/post", { params: { path: { tx_id: "tx-cash" } } }),
    );
  });
});

describe("RegisterTable transfer recommendations (#1491)", () => {
  it("reads no candidate list: each row carries its own card", async () => {
    routes();
    renderWithProviders(<RegisterTable accountPath="assets.checking" items={[row()]} />);
    await screen.findByText("Corner Grocer");
    expect(apiMock.GET).not.toHaveBeenCalledWith("/matching/transfer-candidates", expect.anything());
  });
});
