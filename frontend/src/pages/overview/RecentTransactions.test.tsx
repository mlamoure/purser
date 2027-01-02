import { act, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { apiMock, fail } from "../../test/api";
import { shownText } from "../../test/a11y";
import { accountOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { routeOverview, txRow } from "../../test/overview";
import { RecentTransactions } from "./RecentTransactions";
import { closeTip, focusTip } from "../../test/tooltip";

const accounts = [
  accountOut({ id: "a-chk", name: "Checking", path: "assets.checking", type: "checking" }),
  accountOut({ id: "a-cc", name: "Example Card", path: "liabilities.card", type: "credit_card" }),
];
const categories = [accountOut({ id: "c-g", name: "Groceries", path: "expenses.groceries", type: "category_expense" })];

describe("RecentTransactions", () => {
  it("marks an entered payment whose amount is still an estimate ≈ (#1901)", async () => {
    routeOverview({
      accounts,
      categories,
      recent: [
        txRow({ id: "t2", payee: "Example Water", status: "pending", amount: "-38.5000", amount_estimated: true, amount_source: "Average of the last 2 payments" }),
        txRow({ id: "t1", payee: "Example Rent", status: "pending", amount: "-450.0000", amount_estimated: false }),
      ],
    });
    renderWithProviders(<RecentTransactions />);
    const row = async (name: string) => (await screen.findByRole("link", { name })).closest("tr")!;
    expect(shownText(await row("Example Water"))).toContain("≈ −$38.50");
    expect(shownText(await row("Example Rent"))).not.toContain("≈");
    const amount = (await row("Example Water")).querySelector<HTMLElement>('span[tabindex="0"]')!;
    expect(await focusTip(amount)).toHaveTextContent("Average of the last 2 payments");
    await closeTip();
  });

  it("lists the newest rows with names, each linking to its register at that row", async () => {
    routeOverview({
      accounts,
      categories,
      recent: [
        txRow({ id: "t3", date: "2026-11-17", payee: "Balance reconciliation", category_path: null, needs_review: true, amount: "-4.1700" }),
        txRow({ id: "t2", date: "2026-11-16", account_path: "liabilities.card", status: "pending" }),
        txRow({ id: "t1", date: "2026-11-15", payee: "Northwind Payroll", category_path: null, amount: "2400.0000" }),
      ],
    });
    renderWithProviders(<RecentTransactions />);

    const card = await screen.findByRole("region", { name: "Recent transactions" });
    expect((await within(card).findAllByRole("columnheader")).map((h) => h.textContent)).toEqual([
      "Date", "Payee", "Category", "Account", "Amount",
    ]);
    const review = (await within(card).findByRole("link", { name: "Balance reconciliation" })).closest("tr")!;
    expect(within(review).getByRole("link")).toHaveAttribute("href", "/accounts/a-chk?transaction=t3");
    expect(within(review).getByText("Needs review")).toBeInTheDocument();
    expect(within(review).getByText("-$4.17")).toBeInTheDocument();

    const grocer = within(card).getByRole("link", { name: "Corner Grocer" }).closest("tr")!;
    expect(within(grocer).getByRole("link")).toHaveAttribute("href", "/accounts/a-cc?transaction=t2");
    expect(await within(grocer).findByText("Groceries")).toBeInTheDocument();
    expect(within(grocer).getByText("Example Card")).toBeInTheDocument();
    expect(within(grocer).getByText("Pending")).toBeInTheDocument();
    expect(within(grocer).queryByText("Needs review")).not.toBeInTheDocument();

    const pay = within(card).getByRole("link", { name: "Northwind Payroll" }).closest("tr")!;
    expect(within(pay).getByText("+$2,400.00")).toHaveClass("text-success");

    expect(within(card).getByRole("link", { name: "All transactions" })).toHaveAttribute("href", "/transactions");
    expect(apiMock.GET).toHaveBeenCalledWith("/transactions", {
      params: { query: { status: ["pending", "posted"], limit: 8 } },
    });
  });

  it("lists a transfer between two accounts under its outgoing account, as money out", async () => {
    routeOverview({
      accounts: [...accounts, accountOut({ id: "a-sav", name: "Savings", path: "assets.savings", type: "savings" })],
      categories,
      // Read without an account: the outgoing account's row, the size positive.
      recent: [
        txRow({ id: "t2", payee: "Online payment", category_path: null, is_transfer: true, account_path: "assets.checking", transfer_account_path: "liabilities.card", amount: "350.0000" }),
        txRow({ id: "t1", payee: null, memo: "TRANSFER", category_path: null, is_transfer: true, account_path: "assets.checking", transfer_account_path: "assets.savings", amount: "200.0000" }),
      ],
    });
    renderWithProviders(<RecentTransactions />);

    const card = await screen.findByRole("region", { name: "Recent transactions" });
    // Named by its account, its payee under the name (#1186).
    const payment = (await within(card).findByRole("link", { name: "Transfer to Example Card" })).closest("tr")!;
    const cellsOf = (tr: HTMLElement) => within(tr).getAllByRole("cell").map((td) => td.textContent);
    expect(cellsOf(payment).slice(1, 4)).toEqual(["Transfer to Example CardOnline payment", "Transfer", "Checking"]);
    expect(within(payment).getByText("-$350.00")).not.toHaveClass("text-success");

    const saving = within(card).getByRole("link", { name: "Transfer to Savings" }).closest("tr")!;
    expect(within(saving).getByRole("link")).toHaveAttribute("href", "/accounts/a-chk?transaction=t1");
    expect(cellsOf(saving).slice(1, 4)).toEqual(["Transfer to SavingsTRANSFER", "Transfer", "Checking"]);
    expect(within(saving).getByText("-$200.00")).not.toHaveClass("text-success");
    expect(within(card).queryByText(/Transfer from/)).not.toBeInTheDocument();
  });

  it("names a split row by its main line and the count of the others, every line in its card (#1080, #1114)", async () => {
    routeOverview({
      accounts,
      categories: [
        ...categories,
        accountOut({ id: "c-h", name: "Household", path: "expenses.household", type: "category_expense" }),
      ],
      recent: [
        txRow({
          id: "t1",
          payee: "Warehouse Store",
          category_path: null,
          amount: "-180.0000",
          split_lines: 2,
          split_account_path: "assets.checking",
          split_brief: [
            { target: "expenses.groceries", amount: "-120.0000", unbacked: false },
            { target: "expenses.household", amount: "-60.0000", unbacked: false },
          ],
        }),
      ],
    });
    const { user } = renderWithProviders(<RecentTransactions />);

    const card = await screen.findByRole("region", { name: "Recent transactions" });
    const store = (await within(card).findByRole("link", { name: "Warehouse Store" })).closest("tr")!;
    const label = await within(store).findByText("Groceries +1");
    expect(label).not.toHaveAttribute("title");
    // A screen reader hears every line in the text; the card is not read again.
    expect(label).toHaveTextContent("Groceries +1. Split: Groceries -$120.00; Household -$60.00");
    // Not a control here, so Tab reaches it, and focus opens the card.
    expect(label).toHaveAttribute("tabindex", "0");
    act(() => label.focus());
    const tip = await screen.findByRole("tooltip", { hidden: true });
    expect(tip).toHaveAttribute("aria-hidden", "true");
    expect(label).not.toHaveAttribute("aria-describedby");
    expect(within(tip).getByText("Split into 2 lines")).toBeInTheDocument();
    // One kind of line: no group heading, each line's share.
    expect(within(tip).queryByText("Expenses")).not.toBeInTheDocument();
    expect(within(tip).getByText("67%")).toBeInTheDocument();
    expect(within(tip).getByText("33%")).toBeInTheDocument();
    expect(within(tip).getByText("Paid from Checking").nextElementSibling).toHaveTextContent("\u2212$180.00");
    // The text opens nothing, so the card says nothing about a click.
    expect(within(tip).queryByText(/^Click/)).not.toBeInTheDocument();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByText("Split into 2 lines")).not.toBeInTheDocument());
  });

  it("marks a row a schedule's occurrence settled with the schedule icon (#1485)", async () => {
    routeOverview({
      accounts,
      categories,
      recent: [
        txRow({
          id: "t1",
          date: "2026-11-15",
          payee: "Landlord",
          schedule: { id: "s-1", name: "Rent", cadence: "monthly" },
        }),
      ],
    });
    renderWithProviders(<RecentTransactions />);
    const icon = await screen.findByRole("link", { name: "Scheduled: Rent" });
    expect(icon).toHaveAttribute("href", "/schedules?edit=s-1");
    expect(icon.closest("tr")).toHaveTextContent("Landlord");
  });

  it("says there are no transactions yet on an empty instance", async () => {
    routeOverview();
    renderWithProviders(<RecentTransactions />);
    expect(await screen.findByText(/No transactions yet/)).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("shows a failed read as an error", async () => {
    routeOverview({ over: { "GET /transactions": fail(500, "database unavailable") } });
    renderWithProviders(<RecentTransactions />);
    expect(await screen.findByText("Could not load recent transactions: database unavailable")).toBeInTheDocument();
  });
});
