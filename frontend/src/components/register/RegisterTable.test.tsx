import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { components } from "../../api/schema";
import { mockApi, ok } from "../../test/api";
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
    expect(screen.getAllByRole("columnheader")[4]).toHaveTextContent("Account");
    expect(await screen.findByRole("link", { name: "Savings" })).toHaveAttribute("href", "/accounts/a-2");
    expect(screen.getByRole("link", { name: "Checking" })).toHaveAttribute("href", "/accounts/a-1");
    // `prepare` shapes a row before it is shown.
    expect(screen.getByText("Interest paid")).toBeInTheDocument();
    expect(screen.queryByText("$6,654.00")).not.toBeInTheDocument();
  });
});
