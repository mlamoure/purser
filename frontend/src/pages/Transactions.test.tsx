import { useLocation, useNavigate } from "react-router-dom";
import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { components } from "../api/schema";
import { apiMock, fail, mockApi, ok, type CallInit } from "../test/api";
import { accountOut, brief, tagOut } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import Transactions from "./Transactions";

type TransactionOut = components["schemas"]["TransactionOut"];

const row = (over: Partial<TransactionOut> = {}): TransactionOut => ({
  id: "tx-1",
  date: "2026-11-12",
  payee: "Blue Cup",
  description: "POS PURCHASE BLUE CUP",
  status: "posted",
  origin: "import",
  amount: "-4.5000",
  account_path: "assets.checking",
  category_path: "expenses.dining.coffee",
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

const page = (items: TransactionOut[], extra: Record<string, unknown> = {}) =>
  ok({ items, total: items.length, limit: 50, offset: 0, ...extra });

const CHECKING = accountOut({ id: "a-1", name: "Everyday Checking", path: "assets.checking", connection_id: "c-1", feed_provider: "simplefin" });
const SAVINGS = accountOut({ id: "a-2", name: "Reserve Savings", path: "assets.savings", type: "savings" });
const CASH = accountOut({ id: "a-3", name: "Wallet Cash", path: "assets.cash", type: "cash" });

function lists(transactions: (init: CallInit) => ReturnType<typeof page> = () => page([row()])) {
  mockApi({
    "GET /accounts": ok([CHECKING, SAVINGS, CASH]),
    "GET /categories": ok([
      accountOut({ id: "c-1", name: "Dining", path: "expenses.dining", type: "category_expense", is_virtual: true }),
      accountOut({ id: "c-2", name: "Coffee", path: "expenses.dining.coffee", type: "category_expense", is_virtual: true }),
      accountOut({ id: "c-3", name: "Groceries", path: "expenses.groceries", type: "category_expense", is_virtual: true }),
    ]),
    "GET /matching/transfer-candidates": ok([]),
    "GET /matching/proposed": ok([]),
    "GET /categorize/status": ok({ configured: false }),
    "GET /transactions": (init) =>
      init.params?.query?.limit === 1 ? ok({ items: [], total: 3, limit: 1, offset: 0 }) : transactions(init),
  });
}

/** The page's list queries, not the "Needs review" count (limit 1). */
const listQueries = () =>
  apiMock.GET.mock.calls
    .filter(([path, init]) => path === "/transactions" && (init as CallInit).params?.query?.limit !== 1)
    .map(([, init]) => (init as CallInit).params?.query as Record<string, unknown>);

function Where() {
  const { pathname, search } = useLocation();
  return <output data-testid="where">{pathname + search}</output>;
}

const render = (route = "/transactions") =>
  renderWithProviders(
    <>
      <Transactions />
      <Where />
    </>,
    { route },
  );

const where = () => screen.getByTestId("where").textContent ?? "";

describe("Transactions across every account (#825)", () => {
  it("lists the latest rows with no filter, the register's way, each under its account", async () => {
    lists();
    render();
    expect(screen.getByRole("heading", { name: "Transactions" })).toBeInTheDocument();
    expect(await screen.findByRole("link", { name: "Everyday Checking" })).toHaveAttribute("href", "/accounts/a-1");
    expect(screen.getAllByRole("columnheader").map((h) => h.textContent)).toEqual([
      "Cleared",
      "Date",
      "Payee",
      "Category",
      "Amount",
      "Account",
      "Actions",
    ]);
    expect(listQueries()[0]).toEqual({
      status: ["pending", "posted", "unmatched"],
      register_view: "annotated",
      limit: 50,
      offset: 0,
    });
    expect(screen.getByText("Showing 1 to 1 of 1 transaction")).toBeInTheDocument();
    // The toggle carries the count of rows that need review.
    expect(await screen.findByRole("button", { name: /Needs review\s*3\s*rows/ })).toBeInTheDocument();
  });

  it("sends every filter to the API and keeps it in the address", async () => {
    lists();
    const { user } = render();
    await screen.findByRole("link", { name: "Everyday Checking" });

    await user.type(screen.getByLabelText("Search transactions"), "blue cup");
    await waitFor(() => expect(where()).toBe("/transactions?q=blue+cup"));
    await user.selectOptions(screen.getByLabelText("Account"), "a-2");
    await user.selectOptions(screen.getByLabelText("Category"), "expenses.dining");
    await user.selectOptions(screen.getByLabelText("Transaction status"), "Not cleared");
    await user.type(screen.getByLabelText("Start date"), "2026-11-01");
    await user.type(screen.getByLabelText("End date"), "2026-11-30");
    await user.click(screen.getByRole("button", { name: /Needs review/ }));

    const wanted = {
      q: "blue cup",
      account: "a-2",
      category: "expenses.dining",
      status: "unmatched",
      start: "2026-11-01",
      end: "2026-11-30",
      needs_review: "true",
    };
    await waitFor(() => expect(Object.fromEntries(new URLSearchParams(where().split("?")[1]))).toEqual(wanted));
    await waitFor(() =>
      expect(listQueries().at(-1)).toEqual({
        q: "blue cup",
        account: "a-2",
        category: "expenses.dining",
        status: ["unmatched"],
        register_view: "annotated",
        start: "2026-11-01",
        end: "2026-11-30",
        needs_review: true,
        limit: 50,
        offset: 0,
      }),
    );
    expect(screen.getByRole("button", { name: /Needs review/ })).toHaveAttribute("aria-pressed", "true");

    // Clearing a filter takes it out of the address.
    await user.selectOptions(screen.getByLabelText("Account"), "");
    await waitFor(() => expect(where()).not.toContain("account="));
  });

  it("offers the register's views as one status select, and reads links made before them (#1186)", async () => {
    lists();
    const { user } = render("/transactions?status=expected");
    await screen.findByRole("link", { name: "Everyday Checking" });
    const status = screen.getByLabelText("Transaction status");
    expect(within(status).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "All activity",
      "Posted only",
      "Pending only",
      "Not cleared",
      "Upcoming",
    ]);
    // `expected` opens Upcoming.
    expect(status).toHaveDisplayValue("Upcoming");
    expect(listQueries()[0]).toMatchObject({ status: ["upcoming"] });

    await user.selectOptions(status, "Pending only");
    await waitFor(() => expect(where()).toBe("/transactions?status=pending"));
    await waitFor(() => expect(listQueries().at(-1)).toMatchObject({ status: ["pending"] }));
    await user.selectOptions(status, "Upcoming");
    await waitFor(() => expect(where()).toBe("/transactions?status=upcoming"));
    await user.selectOptions(status, "All activity");
    await waitFor(() => expect(where()).toBe("/transactions"));
  });

  it("opens a link to the hand entries made before the views on Not cleared", async () => {
    lists();
    render("/transactions?status=hand_entered");
    await screen.findByRole("link", { name: "Everyday Checking" });
    expect(screen.getByLabelText("Transaction status")).toHaveDisplayValue("Not cleared");
    expect(listQueries()[0]).toMatchObject({ status: ["unmatched"] });
  });

  it("opens a Spending link: a category with its dates, and a payee", async () => {
    lists();
    render("/transactions?category=expenses.dining&start=2026-10-01&end=2026-10-31");
    await screen.findByRole("link", { name: "Everyday Checking" });
    expect(listQueries()[0]).toMatchObject({ category: "expenses.dining", start: "2026-10-01", end: "2026-10-31" });
    expect(screen.getByLabelText("Category")).toHaveValue("expenses.dining");
    expect(screen.getByLabelText("Start date")).toHaveValue("2026-10-01");
    expect(screen.getByLabelText("End date")).toHaveValue("2026-10-31");
  });

  it("keeps a top-level category the list lacks, and shows a payee filter that clears", async () => {
    lists();
    const { user } = render("/transactions?category=expenses&payee=Blue+Cup&start=2026-10-01&end=2026-10-31");
    await screen.findByRole("link", { name: "Everyday Checking" });
    expect(listQueries()[0]).toMatchObject({ category: "expenses", payee: "Blue Cup" });
    expect(screen.getByLabelText("Category")).toHaveValue("expenses");

    await user.click(screen.getByRole("button", { name: "Clear the payee filter Blue Cup" }));
    await waitFor(() => expect(where()).toBe("/transactions?category=expenses&start=2026-10-01&end=2026-10-31"));
    await waitFor(() => expect(listQueries().at(-1)).not.toHaveProperty("payee"));
  });

  it("recategorizes a row from this page, seen from its own account", async () => {
    lists();
    mockApi({ "PATCH /transactions/{tx_id}": ok({ id: "tx-9" }) });
    const { user } = render();
    const select = await screen.findByRole("combobox", { name: "Category for Blue Cup" });
    await user.selectOptions(select, "expenses.groceries");
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/transactions/{tx_id}", {
        params: { path: { tx_id: "tx-1" } },
        body: { category: "expenses.groceries", account: "assets.checking" },
      }),
    );
  });

  it("shows a transfer under its outgoing account as money out, to the other account", async () => {
    lists(() =>
      page([
        row({
          id: "tx-t",
          payee: null,
          memo: "Monthly saving",
          amount: "200.0000",
          category_path: null,
          is_transfer: true,
          transfer_account_path: "assets.savings",
        }),
      ]),
    );
    render();
    const cells = within((await screen.findByText("Monthly saving")).closest("tr")!).getAllByRole("cell");
    expect(cells[4]).toHaveTextContent(/^-\$200\.00$/);
    await waitFor(() =>
      expect(within(cells[3]).getByRole("combobox")).toHaveDisplayValue("Transfer to Reserve Savings"),
    );
    expect(within(cells[5]).getByRole("link", { name: "Everyday Checking" })).toBeInTheDocument();
  });

  it("with an account chosen, shows rows as that account's register does", async () => {
    lists(() =>
      page([
        row({
          id: "tx-t",
          payee: null,
          memo: "Monthly saving",
          amount: "200.0000",
          account_path: "assets.savings",
          category_path: null,
          is_transfer: true,
          transfer_account_path: "assets.checking",
        }),
      ]),
    );
    render("/transactions?account=a-2");
    const cells = within((await screen.findByText("Monthly saving")).closest("tr")!).getAllByRole("cell");
    expect(cells[4]).toHaveTextContent("$200.00");
    expect(cells[4]).not.toHaveTextContent("-");
    await waitFor(() =>
      expect(within(cells[3]).getByRole("combobox")).toHaveDisplayValue("Transfer from Everyday Checking"),
    );
  });

  it("adds a transaction to the account picked: booked from its date", async () => {
    lists();
    mockApi({ "POST /transactions": ok({}) });
    const { user } = render();
    await screen.findByRole("link", { name: "Everyday Checking" });
    await user.click(screen.getByRole("button", { name: "Add transaction" }));
    expect(screen.getByText("Choose the account the transaction belongs to.")).toBeInTheDocument();

    const fill = async () => {
      const form = screen.getByRole("form", { name: "Add transaction" });
      await user.type(within(form).getByLabelText(/^Payee/), "Farm Stand");
      await user.selectOptions(within(form).getByLabelText("Category or account"), "expenses.groceries");
      await user.type(within(form).getByLabelText("Amount"), "12.50");
      await user.click(within(form).getByRole("button", { name: "Save" }));
    };

    await user.selectOptions(screen.getByLabelText("Add to account"), "a-1");
    await fill();
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions", {
        body: expect.objectContaining({ account: "assets.checking", amount: "-12.50", status: "pending" }),
      }),
    );
    expect(await screen.findByText(/counts from its date/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Add transaction" }));
    await user.selectOptions(screen.getByLabelText("Add to account"), "a-3");
    await fill();
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenLastCalledWith("/transactions", {
        body: expect.objectContaining({ account: "assets.cash", status: "pending" }),
      }),
    );
  });

  it("pages through the rows in the address", async () => {
    lists((init) =>
      ok({ items: [row({ id: `tx-${String(init.params?.query?.offset)}` })], total: 120, limit: 50, offset: init.params?.query?.offset }),
    );
    const { user } = render();
    expect(await screen.findByText("Showing 1 to 1 of 120 transactions")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(() => expect(where()).toBe("/transactions?offset=50"));
    expect(await screen.findByText("Showing 51 to 51 of 120 transactions")).toBeInTheDocument();
    expect(listQueries().at(-1)).toMatchObject({ offset: 50 });
  });

  it("offers did_you_mean for a search with no results", async () => {
    lists((init) =>
      init.params?.query?.q === "starbuks"
        ? page([], { did_you_mean: "starbucks" })
        : page([row({ id: "tx-2", memo: "STARBUCKS #12" })]),
    );
    const { user } = render("/transactions?q=starbuks");
    expect(await screen.findByText(/No transactions match/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "starbucks" }));
    expect(await screen.findByText("STARBUCKS #12")).toBeInTheDocument();
    expect(screen.getByLabelText("Search transactions")).toHaveValue("starbucks");
    expect(where()).toBe("/transactions?q=starbucks");
  });

  it("shows a malformed query's message", async () => {
    lists();
    mockApi({ "GET /transactions": fail(422, 'unknown field "paye:" (did you mean payee:?)') });
    render("/transactions?q=paye:x");
    expect(await screen.findByText(/Could not load transactions: unknown field "paye:"/)).toBeInTheDocument();
  });

  it("takes a query the address brings while the page is open (the sidebar's search, #818)", async () => {
    lists((init) =>
      page([row({ id: `tx-${String(init.params?.query?.q)}`, memo: `ROW FOR ${String(init.params?.query?.q).toUpperCase()}` })]),
    );
    function SidebarSearch() {
      const navigate = useNavigate();
      return (
        <button type="button" onClick={() => navigate("/transactions?q=rent")}>
          search rent
        </button>
      );
    }
    const { user } = renderWithProviders(
      <>
        <SidebarSearch />
        <Transactions />
      </>,
      { route: "/transactions?q=coffee" },
    );
    expect(await screen.findByText("ROW FOR COFFEE")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "search rent" }));
    expect(await screen.findByText("ROW FOR RENT")).toBeInTheDocument();
    expect(screen.getByLabelText("Search transactions")).toHaveValue("rent");
  });
});

describe("the tag filter (#1728)", () => {
  const MAINE = tagOut("Maine 2026", { count: 24 });
  const asked = () =>
    apiMock.GET.mock.calls.filter(([path]) => path === "/transactions").map(([, init]) => (init as CallInit).params?.query?.tag);
  const select = () => screen.getByRole("combobox", { name: "Tag" });

  it("lists the transactions of the tag chosen, and of one clicked on a row", async () => {
    lists(() => page([row({ tags: [brief(MAINE)] })]));
    mockApi({ "GET /tags": ok([MAINE, tagOut("Gift")]) });
    const { user } = renderWithProviders(<Transactions />, { route: "/transactions" });
    await within(select()).findByRole("option", { name: "Gift" });
    expect(select()).toHaveDisplayValue("All tags");
    await user.click(await screen.findByRole("link", { name: "Maine 2026" }));
    expect(select()).toHaveDisplayValue("Maine 2026");
    await waitFor(() => expect(asked().at(-1)).toBe(MAINE.id));
    await user.selectOptions(select(), "Gift");
    await waitFor(() => expect(asked().at(-1)).toBe("id-gift"));
    await user.selectOptions(select(), "All tags");
    await waitFor(() => expect(asked().at(-1)).toBeUndefined());
  });

  it("lists what no tag covers, chosen here or from Spending's No tag", async () => {
    lists();
    mockApi({ "GET /tags": ok([MAINE]) });
    const { user } = renderWithProviders(<Transactions />, { route: "/transactions?untagged=true&category=expenses" });
    const last = () =>
      apiMock.GET.mock.calls
        .filter(([path]) => path === "/transactions")
        .map(([, init]) => (init as CallInit).params?.query)
        .filter((query) => query?.register_view)
        .at(-1);
    await within(select()).findByRole("option", { name: "Maine 2026" });
    expect(select()).toHaveDisplayValue("No tag");
    await waitFor(() => expect(last()).toMatchObject({ untagged: true, category: "expenses" }));
    await user.selectOptions(select(), "Maine 2026");
    await waitFor(() => expect(last()).toMatchObject({ tag: MAINE.id }));
    expect(last()).not.toHaveProperty("untagged");
    await user.selectOptions(select(), "No tag");
    await waitFor(() => expect(last()).toMatchObject({ untagged: true }));
    expect(last()).not.toHaveProperty("tag");
  });

  it("takes a tag's name from a link, whatever its case", async () => {
    lists();
    mockApi({ "GET /tags": ok([MAINE]) });
    renderWithProviders(<Transactions />, { route: "/transactions?tag=maine+2026" });
    await waitFor(() => expect(select()).toHaveDisplayValue("Maine 2026"));
  });
});
