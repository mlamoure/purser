import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { Route, Routes, useLocation } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import type { components } from "../api/schema";
import { apiMock, fail, mockApi, ok } from "../test/api";
import { meQuery } from "../lib/me";
import { accountOut, transferCandidate, balanceHistoryOut, holdingsSummaryOut, mergeOut, splitEntriesOut } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import AccountRegister, { RegisterRow } from "./AccountRegister";
import { forecastOut } from "../test/overview";

/** A checking account's Balance card reads its forecast too (#1144): flat, nothing scheduled. */
const flatForecast = forecastOut("a-1", "200.0000", [
  ["2026-11-03", "200.0000"],
  ["2026-11-04", "200.0000"],
]);

type TransactionOut = components["schemas"]["TransactionOut"];

// A card-payment instance seen from the checking register: its amount is
// the checking leg.
const instanceRow = (over: Partial<TransactionOut> = {}): TransactionOut => ({
  id: "tx-1",
  date: "2026-11-05",
  payee: null,
  description: "Card payment",
  status: "expected",
  origin: "rule",
  amount: "-340.0000",
  account_path: "assets.checking",
  category_path: null,
  transfer_account_path: "liabilities.card",
  is_transfer: true,
  has_linked_originals: false,
  needs_review: false,
  schedule_id: "s-1",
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
  created_at: "2026-10-05T12:00:00Z",
  ...over,
});

type User = ReturnType<typeof renderWithProviders>["user"];

/** Choose an item of a row's "more actions" menu (#824). */
async function chooseRowAction(user: User, rowName: string, item: string) {
  await user.click(screen.getByRole("button", { name: `More actions for ${rowName}` }));
  await user.click(await screen.findByRole("menuitem", { name: item }));
}

/** Choose an item of the header's "Account options" menu (#824). */
async function chooseAccountOption(user: User, item: string) {
  await user.click(await screen.findByRole("button", { name: "Account options" }));
  await user.click(await screen.findByRole("menuitem", { name: item }));
}

/** The register's page query, not the "Needs review" count (limit 1). */
const pageQueries = () =>
  apiMock.GET.mock.calls
    .filter(([path, init]) => path === "/transactions" && (init as { params: { query: { limit?: number } } }).params.query.limit !== 1)
    .map(([, init]) => (init as { params: { query: Record<string, unknown> } }).params.query);

async function openOverride() {
  mockApi({
    "GET /categories": ok([]),
    "GET /accounts": ok([]),
    "PATCH /transactions/{tx_id}": ok({}),
  });
  const view = renderWithProviders(
    <table>
      <tbody>
        <RegisterRow t={instanceRow()} accountPath="assets.checking" candidates={[]} proposed={[]} />
      </tbody>
    </table>,
  );
  await chooseRowAction(view.user, "Card payment", "Override");
  return view;
}

describe("RegisterRow instance override (#350)", () => {
  it("sends the amount with the register's account, and nothing unchanged", async () => {
    const { user } = await openOverride();
    const amountInput = screen.getByRole("textbox", { name: "Amount" });
    await user.clear(amountInput);
    await user.type(amountInput, "-8347.00");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(apiMock.PATCH).toHaveBeenCalledWith("/transactions/{tx_id}", {
      params: { path: { tx_id: "tx-1" } },
      body: { amount: "-8347.00", account: "assets.checking" },
    });
  });

  it("sends a date-only override as the date alone", async () => {
    const { user } = await openOverride();
    const dateInput = screen.getByLabelText("Date");
    await user.clear(dateInput);
    await user.type(dateInput, "2026-11-03");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(apiMock.PATCH).toHaveBeenCalledWith("/transactions/{tx_id}", {
      params: { path: { tx_id: "tx-1" } },
      body: { date: "2026-11-03" },
    });
  });
});

describe("RegisterRow accessible names (#538)", () => {
  const renderRow = (t: TransactionOut) => {
    mockApi({ "GET /categories": ok([]), "GET /accounts": ok([]) });
    renderWithProviders(
      <table>
        <tbody>
          <RegisterRow t={t} accountPath="assets.checking" candidates={[]} proposed={[]} />
        </tbody>
      </table>,
    );
  };

  it("names the category select after the payee", () => {
    renderRow(instanceRow({ payee: "Acme Gym" }));
    expect(screen.getByRole("combobox", { name: "Category for Acme Gym" })).toBeInTheDocument();
  });

  it("falls back to the description when there is no payee", () => {
    renderRow(instanceRow({ payee: null }));
    expect(screen.getByRole("combobox", { name: "Category for Card payment" })).toBeInTheDocument();
  });
});

describe("RegisterRow split rows (#274, #590)", () => {
  const names = () =>
    mockApi({
      "GET /categories": ok([
        accountOut({ id: "c-1", name: "Groceries", path: "expenses.groceries", type: "category_expense", is_virtual: true }),
        accountOut({ id: "c-2", name: "Household", path: "expenses.household", type: "category_expense", is_virtual: true }),
      ]),
      "GET /accounts": ok([accountOut({ id: "a-2", name: "Reserve", path: "assets.savings" })]),
    });
  const renderRow = (t: TransactionOut, accountPath = "assets.checking") =>
    renderWithProviders(
      <table>
        <tbody>
          <RegisterRow t={t} accountPath={accountPath} candidates={[]} proposed={[]} />
        </tbody>
      </table>,
    );
  const splitRow = (over: Partial<TransactionOut> = {}) =>
    instanceRow({
      id: "tx-split",
      status: "posted",
      origin: "import",
      schedule_id: null,
      amount: "-120.0000",
      transfer_account_path: null,
      is_transfer: false,
      split_lines: 2,
      split_account_path: "assets.checking",
      ...over,
    });

  it("Split (n) opens the editor with the split's lines", async () => {
    names();
    mockApi({
      "GET /transactions/{tx_id}": ok({
        id: "tx-split",
        amount: "-120.0000",
        split: {
          account_path: "assets.checking",
          lines: [
            { target: "expenses.groceries", kind: "category", amount: "-80.0000", memo: null, backing_ids: [] },
            { target: "expenses.household", kind: "category", amount: "-40.0000", memo: "soap", backing_ids: [] },
          ],
        },
      }),
    });
    const { user } = renderRow(splitRow());
    // No category picker on the row itself.
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Split (2)" }));
    expect(await screen.findByDisplayValue("soap")).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Line 1 amount" })).toHaveValue("-80.00");
    expect(screen.getByRole("button", { name: "Remove split" })).toBeInTheDocument();
    expect(apiMock.GET).toHaveBeenCalledWith("/transactions/{tx_id}", {
      params: { path: { tx_id: "tx-split" } },
    });
  });

  it("reads 'Split from' in the register of an account a line books to", () => {
    names();
    renderRow(splitRow({ amount: "600.0000", split_lines: 3 }), "assets.savings");
    expect(screen.getByRole("button", { name: "Split from Checking" })).toBeInTheDocument();
  });

  it("badges a split whose account line still has no bank row (#627)", () => {
    names();
    renderRow(splitRow({ split_lines: 3, split_unbacked: true }));
    expect(screen.getByText("no matching row yet")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Split (3)" })).toBeInTheDocument();
  });

  it("does not badge a split whose lines are all backed", () => {
    names();
    renderRow(splitRow({ split_lines: 3 }));
    expect(screen.queryByText("no matching row yet")).not.toBeInTheDocument();
  });

  it("offers Split… on a posted flat row and opens the editor from its category", async () => {
    names();
    const flat = splitRow({
      id: "tx-flat",
      split_lines: 0,
      split_account_path: null,
      category_path: "expenses.groceries",
    });
    const { user } = renderRow(flat);
    await chooseRowAction(user, "Card payment", "Split…");
    expect(screen.getByRole("textbox", { name: "Line 1 amount" })).toHaveValue("-120.00");
    expect(screen.getByRole("combobox", { name: "Line 1 category or account" })).toHaveValue(
      "expenses.groceries",
    );
    // While the editor is open the menu no longer offers Split… (Void… stays, #637).
    await user.click(screen.getByRole("button", { name: "More actions for Card payment" }));
    expect(await screen.findByRole("menuitem", { name: "Void…" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Split…" })).not.toBeInTheDocument();
  });

  it("hides Split… on rows the server would refuse", async () => {
    names();
    for (const row of [
      splitRow({ id: "a", split_lines: 0, status: "pending", origin: "import" }),
      splitRow({ id: "b", split_lines: 0, is_transfer: true, has_linked_originals: true }),
      splitRow({ id: "c", split_lines: 0, status: "expected" }),
      splitRow({ id: "d", split_lines: 0, securities_trade: true }),
    ]) {
      const view = renderRow(row);
      const menu = screen.queryByRole("button", { name: "More actions for Card payment" });
      if (menu) {
        await view.user.click(menu);
        expect(await screen.findAllByRole("menuitem")).not.toHaveLength(0);
        expect(screen.queryByRole("menuitem", { name: "Split…" })).not.toBeInTheDocument();
        await view.user.keyboard("{Escape}");
      }
      view.unmount();
    }
  });
});

describe("AccountRegister search (#141)", () => {
  it("sends one search for a burst of keystrokes, after typing pauses", async () => {
    mockApi({
      "GET /accounts/{account_id}": ok(accountOut({ id: "acct-1" })),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
    });
    const { user } = renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/acct-1" },
    );
    await waitFor(() => expect(pageQueries()).toHaveLength(1)); // the initial load
    expect(pageQueries()[0]).not.toHaveProperty("q");

    await user.type(screen.getByPlaceholderText("Search payee, description, memo…"), "starbucks");

    await waitFor(() => expect(pageQueries()).toHaveLength(2));
    expect(pageQueries()[1]).toMatchObject({ account: "acct-1", q: "starbucks" });
    await new Promise((resolve) => setTimeout(resolve, 400));
    expect(pageQueries()).toHaveLength(2);
  });
});

describe("AccountRegister balance chart (#594)", () => {
  it("opens a day picked on the chart in the register", async () => {
    mockApi({
      "GET /accounts/{account_id}": ok(accountOut({ id: "acct-1" })),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
    });
    renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/acct-1" },
    );

    // A past day (or today) opens that day as the register shows it now.
    const chart = await screen.findByRole("img", { name: /^Balance past 3 months/ });
    fireEvent.keyDown(chart, { key: "Home" });
    fireEvent.keyDown(chart, { key: "ArrowRight" });
    fireEvent.keyDown(chart, { key: "Enter" });

    expect(screen.getByLabelText("Start date")).toHaveValue("2026-11-02");
    expect(screen.getByLabelText("End date")).toHaveValue("2026-11-02");
    expect(screen.getByLabelText("Transaction status")).toHaveValue("live");
    const reads = () =>
      apiMock.GET.mock.calls
        .filter(([path]) => path === "/transactions")
        .map(([, init]) => (init as { params: { query: Record<string, unknown> } }).params.query);
    await waitFor(() => expect(reads().some((q) => q.start === "2026-11-02")).toBe(true));

    // A day ahead opens its expected rows, as the late-bill link does (#1144).
    fireEvent.keyDown(chart, { key: "End" });
    fireEvent.keyDown(chart, { key: "Enter" });
    expect(screen.getByLabelText("Transaction status")).toHaveValue("expected");
    expect(screen.getByLabelText("Start date")).toHaveValue("2026-11-04");
    expect(screen.getByLabelText("End date")).toHaveValue("2026-11-04");
    await waitFor(() =>
      expect(reads().some((q) => q.start === "2026-11-04" && q.end === "2026-11-04" && String(q.status) === "expected")).toBe(
        true,
      ),
    );

    // Back to a past day: the register leaves the expected rows.
    fireEvent.keyDown(chart, { key: "Home" });
    fireEvent.keyDown(chart, { key: "Enter" });
    expect(screen.getByLabelText("Transaction status")).toHaveValue("live");
    expect(screen.getByLabelText("Start date")).toHaveValue("2026-11-01");
  });
});

/** Where the page's address is now: its query string. */
function SearchProbe() {
  return <output data-testid="search">{useLocation().search}</output>;
}

describe("AccountRegister Balance card ranges in the address (#1144)", () => {
  const routes = (account = accountOut({ id: "acct-1" })) =>
    mockApi({
      "GET /accounts/{account_id}": ok(account),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
    });
  const open = (route: string) =>
    renderWithProviders(
      <Routes>
        <Route
          path="/accounts/:accountId"
          element={
            <>
              <AccountRegister />
              <SearchProbe />
            </>
          }
        />
      </Routes>,
      { route },
    );
  const lastQuery = (path: string) =>
    (apiMock.GET.mock.calls.filter(([p]) => p === path).at(-1)?.[1] as { params: { query: Record<string, unknown> } })
      .params.query;

  it("reads both ranges from the address beside the register's own parameters, and writes them back", async () => {
    routes();
    const { user } = open("/accounts/acct-1?status=expected&history=6m&forecast=90");
    await screen.findByRole("img", { name: /^Balance past 6 months/ });
    expect(lastQuery("/accounts/{account_id}/balance/history")).toEqual({ range: "6m" });
    expect(lastQuery("/forecast")).toEqual({ account: "acct-1", days: 90 });
    expect(screen.getByLabelText("Transaction status")).toHaveValue("expected");

    await user.click(within(screen.getByRole("group", { name: "Forecast" })).getByRole("button", { name: "1Y" }));
    expect(screen.getByTestId("search")).toHaveTextContent("?status=expected&history=6m&forecast=365");
    await waitFor(() => expect(lastQuery("/forecast")).toEqual({ account: "acct-1", days: 365 }));

    // Back at the type's defaults, the parameters leave the address.
    await user.click(within(screen.getByRole("group", { name: "History" })).getByRole("button", { name: "3M" }));
    await user.click(within(screen.getByRole("group", { name: "Forecast" })).getByRole("button", { name: "30d" }));
    expect(screen.getByTestId("search")).toHaveTextContent(/^\?status=expected$/);
  });

  it("opens a non-cash account's forecast from a link, though off by default", async () => {
    routes(accountOut({ id: "acct-1", type: "brokerage" }));
    open("/accounts/acct-1?forecast=30");
    await screen.findByRole("img", { name: /^Balance past year/ });
    expect(lastQuery("/forecast")).toEqual({ account: "acct-1", days: 30 });
    expect(within(screen.getByRole("group", { name: "Forecast" })).getByRole("button", { name: "30d" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });
});

describe("AccountRegister manual holdings (#390)", () => {
  const registerRoutes = (account: ReturnType<typeof accountOut>) =>
    mockApi({
      "GET /accounts/{account_id}": ok(account),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "GET /accounts/{account_id}/positions": ok([]),
      "PATCH /accounts/{account_id}": ok(account),
    });

  const render = (admin: boolean) => {
    const view = renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/acct-b" },
    );
    const session: Record<string, unknown> = { scopes: admin ? ["admin"] : ["read"] };
    view.queryClient.setQueryData(meQuery.queryKey, session);
    return view;
  };

  it("shows a Positions tab only for a brokerage account whose holdings are entered in Purser", async () => {
    registerRoutes(
      accountOut({ id: "acct-b", type: "brokerage", path: "assets.broker", holdings_source: "manual" }),
    );
    const { user } = render(false);
    const tab = await screen.findByRole("tab", { name: "Positions" });
    await user.click(tab);
    expect(await screen.findByText(/No positions yet/)).toBeInTheDocument();
    expect(screen.queryByPlaceholderText("Search payee, description, memo…")).not.toBeInTheDocument();
  });

  it("offers Rename in the account options and names the browser tab after the account", async () => {
    registerRoutes(accountOut({ id: "acct-b", name: "Brokerage", type: "brokerage", path: "assets.broker" }));
    const { user } = render(false);
    await chooseAccountOption(user, "Rename…");
    expect(screen.getByRole("textbox", { name: "Account name" })).toHaveValue("Brokerage");
    await waitFor(() => expect(document.title).toBe("Brokerage · Purser"));
  });

  it("has no Positions tab on a feed-sourced account", async () => {
    registerRoutes(accountOut({ id: "acct-b", type: "brokerage", path: "assets.broker" }));
    render(false);
    expect(await screen.findByPlaceholderText("Search payee, description, memo…")).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: "Positions" })).not.toBeInTheDocument();
  });

  it("offers the holdings-source switch to an admin only, behind a confirm", async () => {
    registerRoutes(accountOut({ id: "acct-b", type: "brokerage", path: "assets.broker" }));
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user } = render(true);
    await chooseAccountOption(user, "Holdings…");
    await user.selectOptions(await screen.findByLabelText("Holdings source"), "manual");
    expect(confirm).toHaveBeenCalled();
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
        params: { path: { account_id: "acct-b" } },
        body: { holdings_source: "manual" },
      }),
    );
    confirm.mockRestore();
  });

  it("hides the switch from a non-admin session", async () => {
    registerRoutes(accountOut({ id: "acct-b", type: "brokerage", path: "assets.broker" }));
    render(false);
    expect(await screen.findByPlaceholderText("Search payee, description, memo…")).toBeInTheDocument();
    expect(screen.queryByLabelText("Holdings source")).not.toBeInTheDocument();
  });
});

describe("AccountRegister statement closing day (#674)", () => {
  const card = accountOut({ type: "credit_card", path: "liabilities.card" });
  const routes = () =>
    mockApi({
      "GET /accounts/{account_id}": ok(card),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /accounts/{account_id}/statement-cycle": ok({
        account: "liabilities.card",
        statement_close_day: null,
        suggested_close_day: 19,
        suggestion_source: "history",
        suggestion_detail: "the balance on day 19 equals 5 of 6 payments",
        statements: [],
      }),
      "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "PATCH /accounts/{account_id}": ok(card),
    });

  it("offers the suggested day and saves the one chosen", async () => {
    routes();
    const { user } = renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/a-1" },
    );
    await chooseAccountOption(user, "Statement closing day…");
    expect(await screen.findByText("No closing day set.")).toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "Use suggested day 19" }));
    expect(screen.getByLabelText("Statement closing day")).toHaveValue("19");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
        params: { path: { account_id: "a-1" } },
        body: { statement_close_day: 19 },
      }),
    );
  });
});

describe("AccountRegister minimum balance (#466)", () => {
  const registerRoutes = (account: ReturnType<typeof accountOut>, patch = ok(account)) =>
    mockApi({
      "GET /accounts/{account_id}": ok(account),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "PATCH /accounts/{account_id}": patch,
    });

  const render = () =>
    renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/a-1" },
    );

  it("sets a floor on an account without one, as a decimal string", async () => {
    registerRoutes(accountOut());
    const { user } = render();
    expect(await screen.findByText(/no minimum balance set/)).toBeInTheDocument();
    await chooseAccountOption(user, "Set minimum balance…");
    await user.type(screen.getByLabelText("Minimum balance"), "500.00");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
        params: { path: { account_id: "a-1" } },
        body: { min_balance: "500.00" },
      }),
    );
  });

  it("prefills the stored floor and clears it with an explicit null", async () => {
    registerRoutes(accountOut({ min_balance: "500.0000" }));
    const { user } = render();
    expect(await screen.findByText(/minimum balance \$500\.00/)).toBeInTheDocument();
    await chooseAccountOption(user, "Change minimum balance…");
    expect(screen.getByLabelText("Minimum balance")).toHaveValue("500.00");
    await user.click(screen.getByRole("button", { name: "Clear" }));
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
        params: { path: { account_id: "a-1" } },
        body: { min_balance: null },
      }),
    );
  });

  it("keeps Save disabled for a value that is not an amount", async () => {
    registerRoutes(accountOut({ type: "credit_card", path: "liabilities.card" }));
    const { user } = render();
    await chooseAccountOption(user, "Set minimum balance…");
    const input = screen.getByLabelText("Minimum balance");
    await user.type(input, "five hundred");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(screen.getByText(/Enter an amount such as 500.00/)).toBeInTheDocument();
    expect(screen.getByText(/A card is negative when owed/)).toBeInTheDocument();
    await user.clear(input);
    await user.type(input, "-4500.12345");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(apiMock.PATCH).not.toHaveBeenCalled();
  });

  it("offers no floor on an account type it does not apply to", async () => {
    registerRoutes(accountOut({ type: "loan", path: "liabilities.mortgage" }));
    const { user } = render();
    expect(await screen.findByPlaceholderText("Search payee, description, memo…")).toBeInTheDocument();
    expect(screen.queryByText(/minimum balance/)).not.toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "Account options" }));
    expect(await screen.findByRole("menuitem", { name: "Rename…" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: /minimum balance/ })).not.toBeInTheDocument();
  });

  it("shows the server's refusal", async () => {
    registerRoutes(accountOut(), fail(422, "min_balance is too large"));
    const { user } = render();
    await chooseAccountOption(user, "Set minimum balance…");
    await user.type(screen.getByLabelText("Minimum balance"), "500");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("min_balance is too large")).toBeInTheDocument();
  });
});

describe("RegisterRow transfer candidates (#386)", () => {
  // The bank row the candidate pairs: 250.00 leaving checking.
  const bankRow = () =>
    instanceRow({
      id: "t-out",
      status: "posted",
      origin: "import",
      schedule_id: null,
      amount: "-250.0000",
      description: "EXAMPLE BANK WEB DEBIT",
      transfer_account_path: null,
      is_transfer: false,
    });

  function renderRow(candidate: ReturnType<typeof transferCandidate>) {
    return renderWithProviders(
      <table>
        <tbody>
          <RegisterRow t={bankRow()} accountPath="assets.checking" candidates={[candidate]} proposed={[]} />
        </tbody>
      </table>,
    );
  }

  it("says 'not a transfer' through the pair's inbox card when it has one", async () => {
    mockApi({
      "GET /categories": ok([]),
      "GET /accounts": ok([]),
      "POST /suggestions/{suggestion_id}/decide": ok({}),
    });
    const { user } = renderRow(transferCandidate({ suggestion_id: "s-4" }));

    expect(screen.getByRole("button", { name: "Link transfer" })).toBeInTheDocument();
    expect(screen.getByText("Looks like a transfer: THANK YOU FOR YOUR REMITTANCE")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Not a transfer" }));

    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "s-4" } },
      body: { decision: "reject", reject_scope: "exact" },
    });
    expect(apiMock.POST).toHaveBeenCalledTimes(1);
  });

  it("says 'not a transfer' through the candidate endpoint when the pair has no card", async () => {
    mockApi({
      "GET /categories": ok([]),
      "GET /accounts": ok([]),
      "POST /matching/transfer-candidates/reject": ok({
        suggestion_id: "s-9",
        status: "rejected",
        already_rejected: false,
      }),
    });
    const { user } = renderRow(transferCandidate());

    await user.click(screen.getByRole("button", { name: "Not a transfer" }));

    expect(apiMock.POST).toHaveBeenCalledWith("/matching/transfer-candidates/reject", {
      body: { outgoing_id: "t-out", incoming_id: "t-in" },
    });
    expect(apiMock.POST).toHaveBeenCalledTimes(1);
  });
});

describe("AccountRegister securities trades (#390 phase 1b)", () => {
  it("shows a trade's cash as a read-only Securities trade, with no category picker", async () => {
    mockApi({ "GET /categories": ok([]), "GET /accounts": ok([]) });
    const tradeRow = instanceRow({
      id: "tx-trade",
      status: "posted",
      origin: "system",
      schedule_id: null,
      amount: "995.0000",
      category_path: "equity.securities",
      transfer_account_path: null,
      is_transfer: false,
      securities_trade: true,
      securities_trade_locked: true,
    });
    renderWithProviders(
      <table>
        <tbody>
          <RegisterRow t={tradeRow} accountPath="assets.plan" candidates={[]} proposed={[]} />
        </tbody>
      </table>,
    );
    expect(screen.getByText("Securities trade")).toBeInTheDocument();
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
  });

  it("shows an asset's value change as a read-only Value change", async () => {
    mockApi({ "GET /categories": ok([]), "GET /accounts": ok([]) });
    const change = instanceRow({
      id: "tx-change",
      status: "posted",
      origin: "human",
      schedule_id: null,
      amount: "25000.0000",
      category_path: "equity.revaluation",
      transfer_account_path: null,
      is_transfer: false,
      value_change: true,
    });
    renderWithProviders(
      <table>
        <tbody>
          <RegisterRow t={change} accountPath="assets.house" candidates={[]} proposed={[]} />
        </tbody>
      </table>,
    );
    expect(screen.getByText("Value change")).toBeInTheDocument();
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
  });

  it("undoes a value change through its reversal, and labels money put in", async () => {
    mockApi({
      "GET /categories": ok([]),
      "GET /accounts": ok([]),
      "POST /value-changes/{transaction_id}/reverse": ok({ reversed: true }),
    });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const putIn = instanceRow({
      id: "tx-put-in",
      status: "posted",
      origin: "human",
      schedule_id: null,
      amount: "450000.0000",
      category_path: "equity.capital",
      transfer_account_path: null,
      is_transfer: false,
      value_change: true,
      money_put_in: true,
    });
    const { user } = renderWithProviders(
      <table>
        <tbody>
          <RegisterRow t={putIn} accountPath="assets.house" candidates={[]} proposed={[]} />
        </tbody>
      </table>,
    );
    expect(screen.getByText("Money put in")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Undo the .* money put in/ }));
    expect(confirm).toHaveBeenCalled();
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/value-changes/{transaction_id}/reverse", {
        params: { path: { transaction_id: "tx-put-in" } },
      }),
    );
    confirm.mockRestore();
  });

  it("never offers a trade's cash as the row that paid a bill", async () => {
    const bankRow = instanceRow({
      id: "tx-bank",
      status: "posted",
      origin: "import",
      schedule_id: null,
      description: "ACH DEPOSIT",
      amount: "100.0000",
      transfer_account_path: null,
      is_transfer: false,
    });
    const tradeCash = { ...bankRow, id: "tx-cash", description: "Sale of 1 XYZ", securities_trade: true };
    mockApi({
      "GET /categories": ok([]),
      "GET /accounts": ok([]),
      "GET /transactions": ok({ items: [bankRow, tradeCash], next_cursor: null }),
    });
    const view = renderWithProviders(
      <table>
        <tbody>
          <RegisterRow
            t={instanceRow({ amount: "100.0000", transfer_account_path: null, is_transfer: false })}
            accountPath="assets.plan"
            candidates={[]}
            proposed={[]}
          />
        </tbody>
      </table>,
    );
    await chooseRowAction(view.user, "Card payment", "Mark paid");
    expect(await screen.findByText("ACH DEPOSIT")).toBeInTheDocument();
    expect(screen.queryByText("Sale of 1 XYZ")).not.toBeInTheDocument();
  });

  it("lets an admin say the feed balance of an account with holdings entered in Purser is its cash", async () => {
    const account = accountOut({
      id: "acct-b",
      type: "brokerage",
      path: "assets.broker",
      holdings_source: "manual",
    });
    mockApi({
      "GET /accounts/{account_id}": ok(account),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "PATCH /accounts/{account_id}": ok({ ...account, feed_balance_is_cash: true }),
    });
    const view = renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/acct-b" },
    );
    const session: Record<string, unknown> = { scopes: ["admin"] };
    view.queryClient.setQueryData(meQuery.queryKey, session);
    await chooseAccountOption(view.user, "Holdings…");
    await view.user.click(await screen.findByLabelText("Feed balance is cash"));
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
        params: { path: { account_id: "acct-b" } },
        body: { feed_balance_is_cash: true },
      }),
    );
  });

  it("lets an admin flip a synced account's feed sign, from a sign change's link (#638)", async () => {
    const account = accountOut({
      id: "acct-c",
      type: "checking",
      path: "assets.checking",
      connection_id: "conn-1",
      feed_invert: false,
    });
    mockApi({
      "GET /accounts/{account_id}": ok(account),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /connections": ok([
        { id: "conn-1", provider: "simplefin", status: "active", created_at: "2026-01-05T12:00:00Z", last_fetch_at: null },
      ]),
      "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "PATCH /accounts/{account_id}": ok({ ...account, feed_invert: true }),
      "GET /merges": ok([]),
    });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const scrolled = vi.fn();
    Element.prototype.scrollIntoView = scrolled;
    const view = renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/acct-c?feed_settings=1" },
    );
    const session: Record<string, unknown> = { scopes: ["admin"] };
    view.queryClient.setQueryData(meQuery.queryKey, session);
    // The link opens the feed settings, marks them and scrolls to them once
    // they are on the page.
    const toggle = await screen.findByLabelText("The bank sends amounts with the opposite sign");
    expect(toggle.closest("label")).toHaveClass("ring-2");
    // What the switch does is visible help text under it (#1114).
    expect(toggle).toHaveAccessibleDescription(
      "Turn on when the bank sends this account's money in as negative and money out as positive. Purser flips the sign of every transaction it imports from now on; transactions already in the register keep theirs, so correct any that landed backwards.",
    );
    expect(screen.getByText(/^Turn on when the bank sends this account's money in as negative/)).toBeVisible();
    await waitFor(() => expect(scrolled).toHaveBeenCalledTimes(1));
    expect(scrolled.mock.contexts[0]).toBe(toggle.closest("label"));
    delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    // Focus moved into the panel.
    expect(toggle).toHaveFocus();
    expect(screen.getByText(/Checking account · from your bank feed/)).toBeInTheDocument();
    await view.user.click(toggle);
    expect(confirm).toHaveBeenCalled();
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
        params: { path: { account_id: "acct-c" } },
        body: { feed_invert: true },
      }),
    );
    confirm.mockRestore();
  });

  it("shows no feed sign setting on an account with no feed", async () => {
    const account = accountOut({ id: "acct-d", type: "checking", connection_id: null });
    mockApi({
      "GET /accounts/{account_id}": ok(account),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
    });
    const view = renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/acct-d" },
    );
    const session: Record<string, unknown> = { scopes: ["admin"] };
    view.queryClient.setQueryData(meQuery.queryKey, session);
    expect(await screen.findByText("Balance", { selector: "p" })).toBeInTheDocument();
    expect(
      screen.queryByLabelText("The bank sends amounts with the opposite sign"),
    ).not.toBeInTheDocument();
  });
});


describe("Account register: transactions that need review (#694)", () => {
  const bankRow = (over: Partial<TransactionOut> = {}) =>
    instanceRow({
      status: "posted",
      origin: "import",
      schedule_id: null,
      transfer_account_path: null,
      is_transfer: false,
      ...over,
    });
  const uncategorized = bankRow({
    id: "tx-unc",
    payee: "Example shop",
    category_path: "expenses.uncategorized",
    needs_review: true,
    review_reason: "uncategorized",
  });
  const adjustment = bankRow({
    id: "tx-adj",
    origin: "system",
    description: "Reconciliation adjustment",
    amount: "-12.3400",
    category_path: "expenses.reconciliation_adjustments",
    needs_review: true,
    review_reason: "reconciliation_adjustment",
  });

  function registerAt(route: string, rows: () => TransactionOut[], extra: Parameters<typeof mockApi>[0] = {}) {
    mockApi({
      "GET /categories": ok([]),
      "GET /accounts": ok([]),
      "GET /accounts/{account_id}": ok(accountOut()),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /transactions": () => ok({ items: rows(), total: rows().length, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      ...extra,
    });
    return renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route },
    );
  }

  it("opens a Dashboard link on the rows that need review, and lets the filter go", async () => {
    const { user } = registerAt("/accounts/a1?needs_review=true", () => [uncategorized]);
    await screen.findByText("Example shop");
    expect(pageQueries()[0]).toMatchObject({
      account: "a1",
      needs_review: true,
      status: ["pending", "posted", "hand_entered"],
    });
    // The toggle carries the count, by the same predicate, in its name.
    const only = screen.getByRole("button", { name: "Needs review, 1 row" });
    expect(only).toHaveAttribute("aria-pressed", "true");
    expect(only).toHaveTextContent("Needs review1");

    await user.click(only);
    await waitFor(() => expect(pageQueries().at(-1)).not.toHaveProperty("needs_review"));
    expect(only).toHaveAttribute("aria-pressed", "false");
  });

  it("says why each row needs review, with nothing to select or mark", async () => {
    registerAt("/accounts/a1", () => [uncategorized, adjustment, bankRow({ id: "tx-ok", payee: "Filed shop" })]);
    await screen.findByText("Example shop");

    const table = within(screen.getByRole("table"));
    // A tag under the payee; its reason is the tooltip (an Explainer, #1114)
    // and, for a screen reader, part of its name (#824). Status is no longer
    // a column.
    const tags = table.getAllByText(/^Needs review/);
    expect(tags).toHaveLength(2);
    expect(tags[0]).toHaveTextContent("Needs review: no category");
    expect(tags[1]).toHaveTextContent(/^Needs review: reconciliation adjustment\. The difference a reconcile posted\./);
    expect(table.queryByRole("columnheader", { name: "Status" })).not.toBeInTheDocument();
    expect(within(screen.getByText("Filed shop").closest("tr")!).queryByText(/Needs review/)).not.toBeInTheDocument();
    // Review marks, escalation and the bulk review are gone.
    expect(screen.queryByText("flagged")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Review selected/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: /Select/ })).not.toBeInTheDocument();
    // Only the adjustment can be accepted.
    expect(screen.getAllByRole("button", { name: "Accept…" })).toHaveLength(1);
    const row = screen.getByText("Reconciliation adjustment").closest("tr")!;
    expect(within(row).getByRole("button", { name: "Accept…" })).toBeInTheDocument();
  });

  it("accepts a reconciliation adjustment with a note, and the flag clears", async () => {
    let accepted = false;
    const { user } = registerAt(
      "/accounts/a1",
      () => [accepted ? { ...adjustment, needs_review: false, review_reason: null } : adjustment],
      {
        "POST /transactions/{tx_id}/accept-adjustment": () => {
          accepted = true;
          return ok({
            reconciliation_id: "rec-1",
            account_id: "a1",
            adjustment_tx_id: "tx-adj",
            accepted_at: "2026-11-20T12:00:00Z",
            accepted_by: "tok-1",
            created: true,
          });
        },
      },
    );
    await user.click(await screen.findByRole("button", { name: "Accept…" }));
    const form = screen.getByRole("form", { name: "Accept the reconciliation adjustment" });
    expect(form).toHaveTextContent("Accept this adjustment of");
    await user.type(within(form).getByLabelText("Why the adjustment is right (optional)"), "bank fee, statement p.2");
    expect(apiMock.POST).not.toHaveBeenCalled();
    await user.click(within(form).getByRole("button", { name: "Accept adjustment" }));

    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/accept-adjustment", {
        params: { path: { tx_id: "tx-adj" } },
        body: { note: "bank fee, statement p.2" },
      }),
    );
    await waitFor(() =>
      expect(within(screen.getByRole("table")).queryByText(/Needs review/)).not.toBeInTheDocument(),
    );
    expect(screen.queryByRole("form", { name: "Accept the reconciliation adjustment" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Accept…" })).not.toBeInTheDocument();
  });

  it("accepts without a note, and shows a refusal without closing the form", async () => {
    mockApi({
      "GET /categories": ok([]),
      "GET /accounts": ok([]),
      "POST /transactions/{tx_id}/accept-adjustment": fail(422, "not a reconciliation adjustment"),
    });
    const { user } = renderWithProviders(
      <table>
        <tbody>
          <RegisterRow t={adjustment} accountPath="assets.checking" candidates={[]} proposed={[]} />
        </tbody>
      </table>,
    );
    await user.click(screen.getByRole("button", { name: "Accept…" }));
    await user.click(screen.getByRole("button", { name: "Accept adjustment" }));

    expect(await screen.findByText("not a reconciliation adjustment")).toBeInTheDocument();
    expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/accept-adjustment", {
      params: { path: { tx_id: "tx-adj" } },
    });
    expect(screen.getByRole("form", { name: "Accept the reconciliation adjustment" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByText("not a reconciliation adjustment")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Accept…" })).toBeInTheDocument();
  });
});

describe("Account register: correcting a posted row (#541)", () => {
  const CATEGORIES = [
    accountOut({ id: "c-1", name: "Groceries", path: "expenses.groceries", type: "category_expense", is_virtual: true }),
    accountOut({ id: "c-2", name: "Dining out", path: "expenses.dining", type: "category_expense", is_virtual: true }),
  ];
  const posted = (over: Partial<TransactionOut> = {}) =>
    instanceRow({
      id: "tx-orig",
      status: "posted",
      origin: "import",
      schedule_id: null,
      payee: "Example Market",
      amount: "-42.1000",
      category_path: "expenses.groceries",
      transfer_account_path: null,
      is_transfer: false,
      ...over,
    });

  it("recategorizes without a confirm, then offers Undo on the corrected row", async () => {
    // The register lists the original until the correction lands, then its
    // replacement (a new id); after the undo, a second replacement.
    let rows = [posted()];
    const confirm = vi.spyOn(window, "confirm");
    mockApi({
      "GET /categories": ok(CATEGORIES),
      "GET /accounts": ok([]),
      "GET /accounts/{account_id}": ok(accountOut()),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /transactions": () => ok({ items: rows, total: rows.length, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "PATCH /transactions/{tx_id}": (init) => {
        const id = init.params?.path?.tx_id;
        const category = (init.body as { category: string }).category;
        const next = posted({ id: id === "tx-orig" ? "tx-fix" : "tx-undo", category_path: category });
        rows = [next];
        return ok(next);
      },
    });
    const { user } = renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/a-1" },
    );

    const picker = await screen.findByRole("combobox", { name: "Category for Example Market" });
    await within(picker).findByRole("option", { name: "Dining out" });
    await user.selectOptions(picker, "Dining out");

    expect(confirm).not.toHaveBeenCalled();
    expect(apiMock.PATCH).toHaveBeenCalledWith("/transactions/{tx_id}", {
      params: { path: { tx_id: "tx-orig" } },
      body: { category: "expenses.dining", account: "assets.checking" },
    });
    const undo = await screen.findByRole("button", { name: "Undo: back to Groceries" });
    expect(screen.getByText("Changed from Groceries")).toBeInTheDocument();

    await user.click(undo);
    expect(apiMock.PATCH).toHaveBeenLastCalledWith("/transactions/{tx_id}", {
      params: { path: { tx_id: "tx-fix" } },
      body: { category: "expenses.groceries", account: "assets.checking" },
    });
    await waitFor(() => expect(screen.queryByText(/Changed from/)).not.toBeInTheDocument());
    expect(
      await screen.findByRole("combobox", { name: "Category for Example Market" }),
    ).toHaveValue("expenses.groceries");
    expect(apiMock.PATCH).toHaveBeenCalledTimes(2);
    confirm.mockRestore();
  });

  it("offers no Undo after recategorizing a pending row, which is edited in place", async () => {
    let rows = [posted({ id: "tx-p", status: "pending" })];
    mockApi({
      "GET /categories": ok(CATEGORIES),
      "GET /accounts": ok([]),
      "GET /accounts/{account_id}": ok(accountOut()),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /transactions": () => ok({ items: rows, total: rows.length, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "PATCH /transactions/{tx_id}": (init) => {
        rows = [posted({ id: "tx-p", status: "pending", category_path: (init.body as { category: string }).category })];
        return ok(rows[0]);
      },
    });
    const { user } = renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/a-1" },
    );
    const picker = await screen.findByRole("combobox", { name: "Category for Example Market" });
    await within(picker).findByRole("option", { name: "Dining out" });
    await user.selectOptions(picker, "Dining out");
    await waitFor(() => expect(picker).toHaveValue("expenses.dining"));
    expect(screen.queryByRole("button", { name: /Undo/ })).not.toBeInTheDocument();
  });

  it("shows the server's refusal of an undo on the row", async () => {
    let rows = [posted()];
    mockApi({
      "GET /categories": ok(CATEGORIES),
      "GET /accounts": ok([]),
      "GET /accounts/{account_id}": ok(accountOut()),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /transactions": () => ok({ items: rows, total: rows.length, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "PATCH /transactions/{tx_id}": (init) => {
        if (init.params?.path?.tx_id === "tx-fix") return fail(422, "transaction is already corrected");
        rows = [posted({ id: "tx-fix", category_path: "expenses.dining" })];
        return ok(rows[0]);
      },
    });
    const { user } = renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/a-1" },
    );
    const picker = await screen.findByRole("combobox", { name: "Category for Example Market" });
    await within(picker).findByRole("option", { name: "Dining out" });
    await user.selectOptions(picker, "Dining out");
    await user.click(await screen.findByRole("button", { name: "Undo: back to Groceries" }));
    expect(await screen.findByText("transaction is already corrected")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Undo: back to Groceries" })).toBeInTheDocument();
  });
});

describe("Account register: securities trades on a brokerage account (#591)", () => {
  const CATEGORIES = [
    accountOut({ id: "c-1", name: "Groceries", path: "expenses.groceries", type: "category_expense", is_virtual: true }),
  ];
  const broker = accountOut({ id: "acct-b", type: "brokerage", path: "assets.broker", name: "Broker" });
  const buyRow = (over: Partial<TransactionOut> = {}) =>
    instanceRow({
      id: "tx-buy",
      status: "posted",
      origin: "import",
      schedule_id: null,
      payee: "Example Buy",
      description: "Bought shares of an example fund",
      amount: "-250.0000",
      account_path: "assets.broker",
      category_path: "expenses.uncategorized",
      transfer_account_path: null,
      is_transfer: false,
      ...over,
    });

  function renderRegister(rows: TransactionOut[], account = broker) {
    let current = rows;
    mockApi({
      "GET /categories": ok(CATEGORIES),
      "GET /accounts": ok([]),
      "GET /accounts/{account_id}": ok(account),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /transactions": () => ok({ items: current, total: current.length, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "PATCH /transactions/{tx_id}": () => {
        // A pending row is marked in place: same id.
        current = [
          buyRow({ status: "pending", category_path: "equity.securities", securities_trade: true }),
        ];
        return ok({ ...current[0], suggestion_id: "sg-1" });
      },
      "PATCH /accounts/{account_id}": ok({ ...account, balance_true_up: false }),
    });
    return renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: `/accounts/${account.id}` },
    );
  }

  it("offers Securities trade on a feed-holdings brokerage register and sends securities_trade", async () => {
    const { user } = renderRegister([buyRow({ status: "pending" })]);
    const picker = await screen.findByRole("combobox", { name: "Category for Example Buy" });
    const option = await within(picker).findByRole("option", { name: "Securities trade" });
    await user.selectOptions(picker, option);
    expect(apiMock.PATCH).toHaveBeenCalledWith("/transactions/{tx_id}", {
      params: { path: { tx_id: "tx-buy" } },
      body: { securities_trade: true },
    });
    expect(await screen.findByText(/A rule for rows like this one is waiting/)).toBeInTheDocument();
    // The marked row reads "Securities trade" and can be changed back.
    expect(
      await screen.findByRole("combobox", { name: "Category for Example Buy" }),
    ).toHaveValue(":securities_trade");
  });

  it("never offers it on a checking register", async () => {
    renderRegister([buyRow({ account_path: "assets.checking" })], accountOut({ id: "a-1" }));
    const picker = await screen.findByRole("combobox", { name: "Category for Example Buy" });
    await within(picker).findByRole("option", { name: "Groceries" });
    expect(within(picker).queryByRole("option", { name: "Securities trade" })).not.toBeInTheDocument();
  });

  it("labels a recorded trade's cash and a balance adjustment, with no picker", async () => {
    renderRegister([
      buyRow({ id: "tx-cash", payee: "Trade", securities_trade: true, securities_trade_locked: true }),
      buyRow({ id: "tx-adj", payee: "Balance adjustment", securities_trade: true, balance_adjustment: true }),
    ]);
    expect(await screen.findByText("Balance adjustment (invested cash)")).toBeInTheDocument();
    expect(screen.getByText("Securities trade")).toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "Category for Trade" })).not.toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "Category for Balance adjustment" })).not.toBeInTheDocument();
  });

  it("labels the starting balance from the bank, with no picker", async () => {
    renderRegister(
      [buyRow({ id: "tx-start", payee: "Starting balance", account_path: "assets.checking", starting_balance: true })],
      accountOut({ id: "a-1" }),
    );
    const label = await screen.findByText("Starting balance", { selector: "td span.text-sm" });
    // What it is, in an Explainer a keyboard opens too (#1114).
    act(() => label.focus());
    expect(await screen.findByText(/^What the account held before its first transaction/)).toHaveTextContent(
      /Purser lowers it by itself when older history is imported\.$/,
    );
    expect(
      screen.queryByRole("combobox", { name: "Category for Starting balance" }),
    ).not.toBeInTheDocument();
  });

  it("labels an opening balance a file import recorded, with no picker", async () => {
    renderRegister(
      [
        buyRow({
          id: "tx-open",
          payee: "Opening Balance",
          account_path: "assets.checking",
          origin: "import",
          starting_balance: true,
          opening_balance: true,
        }),
      ],
      accountOut({ id: "a-1" }),
    );
    expect(await screen.findByText("Opening balance", { selector: "span" })).toBeInTheDocument();
    expect(screen.queryByText("Starting balance", { selector: "span" })).not.toBeInTheDocument();
    expect(
      screen.queryByRole("combobox", { name: "Category for Opening Balance" }),
    ).not.toBeInTheDocument();
  });

  it("switches the balance true-up off from the account settings", async () => {
    const { user } = renderRegister([], { ...broker, balance_true_up: true });
    await chooseAccountOption(user, "Holdings…");
    const toggle = await screen.findByLabelText("Keep cash in step with the broker's balance");
    expect(toggle).toBeChecked();
    await user.click(toggle);
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
        params: { path: { account_id: "acct-b" } },
        body: { balance_true_up: false },
      }),
    );
  });

  it("shows no true-up switch on a brokerage account whose holdings are entered in Purser", async () => {
    renderRegister([], { ...broker, holdings_source: "manual" });
    await screen.findByText("No transactions match.");
    expect(screen.queryByLabelText("Keep cash in step with the broker's balance")).not.toBeInTheDocument();
  });
});

describe("Account register: sending a row to the AI (#776, #1046)", () => {
  const CATEGORIES = [
    accountOut({ id: "c-1", name: "Groceries", path: "expenses.groceries", type: "category_expense", is_virtual: true }),
    accountOut({ id: "c-2", name: "Dining out", path: "expenses.dining", type: "category_expense", is_virtual: true }),
  ];
  /** A row that has a category: it offers "Recategorize with AI" in its menu. */
  const flat = (over: Partial<TransactionOut> = {}) =>
    instanceRow({
      id: "tx-flat",
      status: "pending",
      origin: "import",
      schedule_id: null,
      payee: "Example Market",
      amount: "-42.1000",
      category_path: "expenses.dining",
      transfer_account_path: null,
      is_transfer: false,
      ...over,
    });
  /** A row with no category: it offers "Send to AI for categorization". */
  const bare = (over: Partial<TransactionOut> = {}) => flat({ category_path: null, ...over });
  const RESERVE = accountOut({ id: "a-2", name: "Reserve", path: "assets.savings" });
  const renderRow = (t: TransactionOut, aiConfigured = true) => {
    mockApi({ "GET /categories": ok(CATEGORIES), "GET /accounts": ok([RESERVE]) });
    return renderWithProviders(
      <table>
        <tbody>
          <RegisterRow
            t={t}
            accountPath="assets.checking"
            candidates={[]}
            proposed={[]}
            aiConfigured={aiConfigured}
          />
        </tbody>
      </table>,
    );
  };
  const answer = (result: Record<string, unknown>) =>
    ok({
      provider: "local",
      model: "example-model",
      dry_run: false,
      asked: 1,
      counts: {},
      results: [{ transaction_id: "tx-flat", ...result }],
    });
  const SEND = { name: "Send Example Market to AI for categorization" };
  const ANY_SEND = { name: /to AI for categorization/ };
  const RECATEGORIZE = "Recategorize with AI";
  const MORE = { name: "More actions for Example Market" };
  const recategorize = (user: User) => chooseRowAction(user, "Example Market", RECATEGORIZE);
  /** Whether the row's menu, if it has one, offers "Recategorize with AI". */
  const menuOffersAi = async (user: User, rowName = "Example Market") => {
    const more = screen.queryByRole("button", { name: `More actions for ${rowName}` });
    if (!more) return false;
    await user.click(more);
    await screen.findAllByRole("menuitem");
    const offered = screen.queryByRole("menuitem", { name: RECATEGORIZE }) !== null;
    await user.keyboard("{Escape}");
    return offered;
  };

  it("sends a row with no category and says what the model chose", async () => {
    const { user } = renderRow(bare());
    mockApi({
      "POST /categorize/ask": answer({
        outcome: "changed",
        old_category: null,
        new_category: "expenses.groceries",
        confidence: 0.91,
        current_id: "tx-flat",
      }),
    });
    await user.click(screen.getByRole("button", SEND));

    expect(apiMock.POST).toHaveBeenCalledWith("/categorize/ask", {
      body: { transaction_ids: ["tx-flat"], dry_run: false },
    });
    expect(await screen.findByRole("status")).toHaveTextContent("AI chose Groceries (91% sure). It was —.");
  });

  it("offers the button, not the menu item, on a row with no category", async () => {
    for (const row of [
      bare({ status: "posted" }),
      flat({ status: "posted", category_path: "expenses.uncategorized" }),
    ]) {
      const { user, unmount } = renderRow(row);
      expect(screen.getByRole("button", SEND)).toHaveTextContent("Send to AI for categorization");
      expect(await menuOffersAi(user)).toBe(false);
      unmount();
    }
  });

  it("offers the menu item, not the button, on a row that has a category", async () => {
    const { user } = renderRow(flat({ status: "posted" }));
    expect(screen.queryByRole("button", ANY_SEND)).not.toBeInTheDocument();
    expect(await menuOffersAi(user)).toBe(true);
  });

  it("recategorizes from the menu: says it is asking, then what the model chose", async () => {
    let reply: (r: ReturnType<typeof ok>) => void = () => {};
    mockApi({ "POST /categorize/ask": () => new Promise((resolve) => (reply = resolve)) });
    const { user } = renderRow(flat());
    await recategorize(user);

    expect(apiMock.POST).toHaveBeenCalledWith("/categorize/ask", {
      body: { transaction_ids: ["tx-flat"], dry_run: false },
    });
    expect(await screen.findByRole("status")).toHaveTextContent("Asking the AI…");
    reply(
      answer({
        outcome: "changed",
        old_category: "expenses.dining",
        new_category: "expenses.groceries",
        confidence: 0.91,
        current_id: "tx-flat",
      }),
    );
    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent("AI chose Groceries (91% sure). It was Dining out."),
    );
  });

  it.each([
    [
      { outcome: "unchanged", category: "expenses.dining", confidence: 0.8 },
      "AI agrees with Dining out (80% sure). Nothing changed.",
    ],
    [
      {
        outcome: "below_confidence",
        category: "expenses.dining",
        suggested_category: "expenses.groceries",
        confidence: 0.55,
        threshold: 0.7,
      },
      "AI suggested Groceries but was 55% sure and needs 70%. Nothing changed.",
    ],
    [{ outcome: "no_answer", category: "expenses.dining" }, "AI gave no usable answer. Nothing changed."],
    [
      {
        outcome: "refused",
        category: "expenses.dining",
        suggested_category: "expenses.groceries",
        confidence: 0.9,
        reason: "the answer's currency is not the transaction's currency",
      },
      "AI suggested Groceries, which this transaction cannot take: the answer's currency is not the transaction's currency. Nothing changed.",
    ],
    [{ outcome: "skipped", reason: "its account is closed" }, "Not sent to the AI: its account is closed."],
    [
      { outcome: "not_asked", reason: "the provider failed: provider returned HTTP 500" },
      "Not asked: the provider failed: provider returned HTTP 500.",
    ],
  ])("shows the outcome %#", async (result, text) => {
    const { user } = renderRow(flat());
    mockApi({ "POST /categorize/ask": answer(result) });
    await recategorize(user);
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(text));
  });

  it("words a transfer answer from the row's side", async () => {
    mockApi({
      "POST /categorize/ask": answer({
        outcome: "changed",
        old_category: "expenses.dining",
        new_category: "[assets.savings]",
        confidence: 0.93,
        current_id: "tx-flat",
      }),
    });
    const { user } = renderRow(flat());
    await recategorize(user);
    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent(
        "AI chose Transfer to Reserve (93% sure). It was Dining out.",
      ),
    );
  });

  it("shows the server's refusal when no provider answers the call", async () => {
    const { user } = renderRow(bare());
    mockApi({ "POST /categorize/ask": fail(422, "AI categorization is off: no provider is configured.") });
    await user.click(screen.getByRole("button", SEND));
    expect(await screen.findByText(/no provider is configured/)).toBeInTheDocument();
  });

  it("offers neither without a provider, nor on rows the model cannot categorize", async () => {
    for (const row of [bare({ status: "posted" }), flat({ status: "posted" })]) {
      const { user, unmount } = renderRow(row, false);
      expect(screen.queryByRole("button", ANY_SEND)).not.toBeInTheDocument();
      expect(await menuOffersAi(user)).toBe(false);
      unmount();
    }

    for (const row of [
      flat({ is_transfer: true, transfer_account_path: "assets.savings", category_path: null }),
      flat({ split_lines: 2, category_path: null, split_account_path: "assets.checking" }),
      flat({ securities_trade: true, category_path: "equity.securities" }),
      flat({ balance_adjustment: true, securities_trade: true }),
      flat({ starting_balance: true }),
      bare({ starting_balance: true }),
      flat({ value_change: true }),
      flat({ status: "expected", schedule_id: "s-1" }),
      bare({ status: "expected", schedule_id: "s-1" }),
      flat({ status: "void" }),
      bare({ status: "void" }),
    ]) {
      const { user, unmount } = renderRow(row);
      expect(screen.queryByRole("button", ANY_SEND)).not.toBeInTheDocument();
      expect(await menuOffersAi(user)).toBe(false);
      unmount();
    }
  });

  it("offers it on the register when a provider is configured, and Undo after a posted row changed", async () => {
    // The register lists the posted original until the model's answer lands,
    // then its replacement (a new id), which carries the answer and Undo.
    let rows = [flat({ id: "tx-orig", status: "posted" })];
    mockApi({
      "GET /categorize/status": ok({
        provider: "local",
        model: "example-model",
        configured: true,
        daily_limit: 200,
        asked_today: 0,
        remaining_today: 200,
        waiting: 0,
        unplaced: 0,
      }),
      "GET /categories": ok(CATEGORIES),
      "GET /accounts": ok([]),
      "GET /accounts/{account_id}": ok(accountOut()),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /transactions": () => ok({ items: rows, total: rows.length, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "POST /categorize/ask": () => {
        rows = [flat({ id: "tx-fix", status: "posted", category_path: "expenses.groceries" })];
        return ok({
          provider: "local",
          model: "example-model",
          dry_run: false,
          asked: 1,
          counts: { changed: 1 },
          results: [
            {
              transaction_id: "tx-orig",
              outcome: "changed",
              old_category: "expenses.dining",
              new_category: "expenses.groceries",
              confidence: 0.88,
              current_id: "tx-fix",
            },
          ],
        });
      },
      "PATCH /transactions/{tx_id}": ok(flat({ id: "tx-undo", status: "posted" })),
    });
    const { user } = renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/a-1" },
    );

    await screen.findByRole("button", MORE);
    await waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/categorize/status"));
    await recategorize(user);
    expect(apiMock.POST).toHaveBeenCalledWith("/categorize/ask", {
      body: { transaction_ids: ["tx-orig"], dry_run: false },
    });
    expect(await screen.findByText("AI chose Groceries (88% sure). It was Dining out.")).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Category for Example Market" })).toHaveValue(
        "expenses.groceries",
      ),
    );
    await user.click(await screen.findByRole("button", { name: "Undo: back to Dining out" }));
    expect(apiMock.PATCH).toHaveBeenCalledWith("/transactions/{tx_id}", {
      params: { path: { tx_id: "tx-fix" } },
      body: { category: "expenses.dining", account: "assets.checking" },
    });
  });

  it("offers nothing on the register while AI categorization is off", async () => {
    mockApi({
      "GET /categories": ok(CATEGORIES),
      "GET /accounts": ok([]),
      "GET /accounts/{account_id}": ok(accountOut()),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /transactions": ok({ items: [bare(), flat({ id: "tx-filed", payee: "Example Cafe" })], total: 2, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
    });
    const { user } = renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/a-1" },
    );
    await screen.findByRole("combobox", { name: "Category for Example Market" });
    await waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/categorize/status"));
    expect(screen.queryByRole("button", ANY_SEND)).not.toBeInTheDocument();
    expect(await menuOffersAi(user, "Example Cafe")).toBe(false);
  });
});

describe("Account register: adding a transaction by hand (#824)", () => {
  const CATEGORIES = [
    accountOut({ id: "c-1", name: "Groceries", path: "expenses.groceries", type: "category_expense", is_virtual: true }),
  ];
  const SAVINGS_FED = accountOut({ id: "a-2", name: "Savings", path: "assets.savings", type: "savings", connection_id: "conn-1" });
  const CASH = accountOut({ id: "a-3", name: "Wallet", path: "assets.wallet", type: "cash" });
  const handEntry = instanceRow({
    id: "tx-hand",
    payee: "Book Shop",
    description: null,
    status: "expected",
    origin: "human",
    schedule_id: null,
    amount: "-55.0000",
    balance: null,
    category_path: "expenses.groceries",
    transfer_account_path: null,
    is_transfer: false,
  });

  function register(account: ReturnType<typeof accountOut>, rows: TransactionOut[] = [], route?: string) {
    mockApi({
      "GET /categories": ok(CATEGORIES),
      "GET /accounts": ok([account, SAVINGS_FED, CASH]),
      "GET /accounts/{account_id}": ok(account),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /connections": ok([]),
      "GET /transactions": ok({ items: rows, total: rows.length, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "POST /transactions": ok(handEntry, 201),
      "POST /transactions/transfer": ok(handEntry, 201),
      // A fed account reads its waiting split entries (#1042): none here.
      "GET /merges": ok([]),
    });
    return renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: route ?? `/accounts/${account.id}` },
    );
  }

  async function fill(user: User, { payee, category, amount, direction = "Money out" }: Record<string, string>) {
    await user.click(await screen.findByRole("button", { name: "Add transaction" }));
    const form = screen.getByRole("form", { name: "Add transaction" });
    // The date starts at the ledger's today.
    expect(within(form).getByLabelText("Date")).toHaveValue("2026-11-17");
    if (payee) await user.type(within(form).getByLabelText(/^Payee/), payee);
    // The direction first: a transfer option reads from this account's side.
    await user.click(within(form).getByRole("button", { name: direction }));
    const picker = within(form).getByRole("combobox", { name: "Category or account" });
    await within(picker).findByRole("option", { name: category });
    await user.selectOptions(picker, category);
    await user.type(within(form).getByLabelText("Amount"), amount);
    return form;
  }

  it("saves an entry on a fed account as expected, to wait for the bank's row", async () => {
    const { user } = register(accountOut({ connection_id: "conn-9" }));
    const form = await fill(user, { payee: "Book Shop", category: "Groceries", amount: "55.00" });
    expect(form).toHaveTextContent(/waits for the bank/);
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions", {
        body: {
          account: "assets.checking",
          category: "expenses.groceries",
          amount: "-55.00",
          date: "2026-11-17",
          status: "expected",
          payee: "Book Shop",
        },
      }),
    );
    expect(await screen.findByRole("status")).toHaveTextContent(/Manual entry/);
    expect(screen.queryByRole("form", { name: "Add transaction" })).not.toBeInTheDocument();
  });

  it("posts an entry on an account with no feed", async () => {
    const { user } = register(accountOut({ id: "a-3", name: "Wallet", path: "assets.wallet", type: "cash" }));
    const form = await fill(user, { payee: "Refund", category: "Groceries", amount: "12.5", direction: "Money in" });
    expect(form).toHaveTextContent(/posted and counts in the balance now/);
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions", {
        body: {
          account: "assets.wallet",
          category: "expenses.groceries",
          amount: "12.5",
          date: "2026-11-17",
          status: "posted",
          payee: "Refund",
        },
      }),
    );
  });

  it("makes a transfer between two fed accounts through the transfer route, waiting for the banks", async () => {
    const { user } = register(accountOut({ connection_id: "conn-9" }));
    const form = await fill(user, {
      payee: "Monthly savings",
      category: "Transfer to Savings",
      amount: "200.00",
    });
    expect(form).toHaveTextContent(/Both accounts have a bank feed/);
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions/transfer", {
        body: {
          from_account: "assets.checking",
          to_account: "assets.savings",
          amount: "200.00",
          date: "2026-11-17",
          status: "expected",
          payee: "Monthly savings",
        },
      }),
    );
    expect(apiMock.POST).not.toHaveBeenCalledWith("/transactions", expect.anything());
  });

  it("posts a transfer between two accounts with no feed", async () => {
    const { user } = register(accountOut({ id: "a-4", name: "Cash box", path: "assets.cashbox", type: "cash" }));
    const form = await fill(user, { payee: "", category: "Transfer to Wallet", amount: "40.00" });
    expect(form).toHaveTextContent(/Neither account has a bank feed/);
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions/transfer", {
        body: {
          from_account: "assets.cashbox",
          to_account: "assets.wallet",
          amount: "40.00",
          date: "2026-11-17",
          status: "posted",
        },
      }),
    );
  });

  it("does not save a transfer with a bank feed on one side only, and says what to do", async () => {
    // Money in to the wallet (no feed) from Savings (fed).
    const { user } = register(accountOut({ id: "a-3", name: "Wallet", path: "assets.wallet", type: "cash" }));
    const form = await fill(user, {
      payee: "Cash top-up",
      category: "Transfer from Savings",
      amount: "200.00",
      direction: "Money in",
    });
    expect(within(form).getByRole("alert")).toHaveTextContent(
      "Only Savings has a bank feed, so this can't wait for the bank. When the bank's row arrives on Savings, choose “Transfer to Wallet” as its category.",
    );
    expect(within(form).getByRole("button", { name: "Save" })).toBeDisabled();
    await user.click(within(form).getByRole("button", { name: "Save" }));
    expect(apiMock.POST).not.toHaveBeenCalled();
  });

  it("names the fed side's category from this account's side too", async () => {
    // Money out of a fed checking account to the wallet (no feed).
    const { user } = register(accountOut({ connection_id: "conn-9" }));
    const form = await fill(user, { payee: "ATM", category: "Transfer to Wallet", amount: "60.00" });
    expect(within(form).getByRole("alert")).toHaveTextContent(
      "Only Checking has a bank feed, so this can't wait for the bank. When the bank's row arrives on Checking, choose “Transfer to Wallet” as its category.",
    );
  });

  it("requires the payee when the entry waits for the bank, and not when it is posted", async () => {
    const first = register(accountOut({ connection_id: "conn-9" }));
    const form = await fill(first.user, { payee: "", category: "Groceries", amount: "55.00" });
    const payee = within(form).getByLabelText("Payee (required)");
    expect(payee).toBeRequired();
    expect(within(form).getByRole("button", { name: "Save" })).toBeDisabled();
    await first.user.type(payee, "Book Shop");
    expect(within(form).getByRole("button", { name: "Save" })).toBeEnabled();
    first.unmount();

    const view = register(accountOut({ id: "a-3", name: "Wallet", path: "assets.wallet", type: "cash" }));
    const posted = await fill(view.user, { payee: "", category: "Groceries", amount: "5.00" });
    expect(within(posted).getByLabelText("Payee (optional)")).not.toBeRequired();
    expect(within(posted).getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("refreshes every cached read once saved, as a row action does", async () => {
    const view = register(accountOut({ connection_id: "conn-9" }));
    const invalidate = vi.spyOn(view.queryClient, "invalidateQueries");
    const form = await fill(view.user, { payee: "Book Shop", category: "Groceries", amount: "55.00" });
    await view.user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(invalidate).toHaveBeenCalledWith());
  });

  it("keeps Save off until the entry is complete, and refuses a signed amount", async () => {
    const { user } = register(accountOut());
    await user.click(await screen.findByRole("button", { name: "Add transaction" }));
    const form = screen.getByRole("form", { name: "Add transaction" });
    expect(within(form).getByRole("button", { name: "Save" })).toBeDisabled();
    await user.type(within(form).getByLabelText("Amount"), "-5");
    expect(form).toHaveTextContent(/without a sign/);
    expect(within(form).getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("offers no Add transaction on a closed account", async () => {
    register(accountOut({ closed_at: "2026-11-01T00:00:00Z" }));
    await screen.findByText("No transactions match.");
    expect(screen.queryByRole("button", { name: "Add transaction" })).not.toBeInTheDocument();
  });

  it("lists hand entries in the default view and filters to them alone", async () => {
    const { user } = register(accountOut({ connection_id: "conn-9" }), [handEntry]);
    expect(await screen.findByText("Manual entry")).toBeInTheDocument();
    expect(pageQueries()[0]).toMatchObject({ status: ["pending", "posted", "hand_entered"] });

    await user.selectOptions(screen.getByLabelText("Transaction status"), "Manual entry, not matched yet");
    await waitFor(() => expect(pageQueries().at(-1)).toMatchObject({ status: ["hand_entered"] }));
    // "Expected (upcoming)" keeps its meaning.
    await user.selectOptions(screen.getByLabelText("Transaction status"), "Expected (upcoming)");
    await waitFor(() => expect(pageQueries().at(-1)).toMatchObject({ status: ["expected"] }));
  });

  it("opens the hand-entry filter from a link", async () => {
    register(accountOut(), [handEntry], "/accounts/a-1?status=hand_entered");
    await screen.findByText("Book Shop");
    expect(screen.getByLabelText("Transaction status")).toHaveValue("hand");
    expect(pageQueries()[0]).toMatchObject({ status: ["hand_entered"] });
  });
});

describe("Void and restore (#637, decision 174)", () => {
  const bankRow = (over: Partial<TransactionOut> = {}): TransactionOut =>
    instanceRow({
      id: "tx-dup",
      date: "2026-11-05",
      payee: "Streamco",
      description: "STREAMCO 0423",
      status: "posted",
      origin: "import",
      amount: "-12.9900",
      category_path: "expenses.subscriptions",
      transfer_account_path: null,
      is_transfer: false,
      schedule_id: null,
      ...over,
    });
  const renderRow = (t: TransactionOut) =>
    renderWithProviders(
      <table>
        <tbody>
          <RegisterRow t={t} accountPath="assets.checking" candidates={[]} proposed={[]} />
        </tbody>
      </table>,
    );
  const voidedRow = (over: Partial<TransactionOut> = {}) =>
    bankRow({
      id: "tx-zero",
      amount: "0.0000",
      description: "STREAMCO 0423 (voided)",
      void: {
        void_id: "v-1",
        original_id: "tx-dup",
        reason: "duplicate",
        duplicate_of: "tx-first",
        note: null,
        amount: "-12.9900",
        prior_status: "posted",
        at: "2026-11-06T12:00:00Z",
        by: null,
      },
      ...over,
    });

  it("voids a duplicate naming the row it repeats", async () => {
    const original = bankRow({ id: "tx-first", date: "2026-11-04", description: "STREAMCO" });
    mockApi({
      "GET /categories": ok([]),
      "GET /accounts": ok([]),
      "GET /transactions": ok({
        items: [original, bankRow(), bankRow({ id: "tx-other", amount: "-13.9900" })],
        total: 3,
        limit: 50,
        offset: 0,
      }),
      "POST /transactions/{tx_id}/void": ok({}),
    });
    const { user } = renderRow(bankRow());
    await chooseRowAction(user, "Streamco", "Void…");
    const form = screen.getByRole("form", { name: "Void this transaction" });
    const submit = within(form).getByRole("button", { name: "Void" });
    expect(submit).toBeDisabled(); // a duplicate names its row first
    const picker = within(form).getByRole("combobox", { name: "The row it duplicates" });
    // Only the same amount, never the row itself.
    await waitFor(() => expect(within(picker).getAllByRole("option")).toHaveLength(2));
    await user.selectOptions(picker, "tx-first");
    await user.click(submit);
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/void", {
        params: { path: { tx_id: "tx-dup" } },
        body: { reason: "duplicate", dry_run: false, duplicate_of: "tx-first" },
      }),
    );
    const search = apiMock.GET.mock.calls.find(([path]) => path === "/transactions");
    expect(search?.[1]?.params?.query).toMatchObject({
      account: "assets.checking",
      start: "2026-10-29",
      end: "2026-11-12",
    });
  });

  it("offers Void… right after Split… in the row's menu", async () => {
    mockApi({ "GET /categories": ok([]), "GET /accounts": ok([]) });
    const { user } = renderRow(bankRow());
    await user.click(screen.getByRole("button", { name: "More actions for Streamco" }));
    const items = await screen.findAllByRole("menuitem");
    expect(items.map((i) => i.textContent)).toEqual(["Split…", "Void…"]);
  });

  it("needs a note for another reason, and shows the server's refusal", async () => {
    mockApi({
      "GET /categories": ok([]),
      "GET /accounts": ok([]),
      "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
      "POST /transactions/{tx_id}/void": fail(422, "this row settles expected e-1: reject proposal m-1 first, then void it"),
    });
    const { user } = renderRow(bankRow());
    await chooseRowAction(user, "Streamco", "Void…");
    const form = screen.getByRole("form", { name: "Void this transaction" });
    await user.selectOptions(within(form).getByRole("combobox", { name: "Why it should not count" }), "other");
    const submit = within(form).getByRole("button", { name: "Void" });
    expect(submit).toBeDisabled();
    await user.type(within(form).getByRole("textbox", { name: "Why (required)" }), "test charge");
    await user.click(submit);
    expect(await screen.findByText(/reject proposal m-1 first/)).toBeInTheDocument();
    expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/void", {
      params: { path: { tx_id: "tx-dup" } },
      body: { reason: "other", dry_run: false, note: "test charge" },
    });
  });

  it("offers no Void on a transfer, a split, Purser's own entries or an agent's pending row", async () => {
    mockApi({ "GET /categories": ok([]), "GET /accounts": ok([]) });
    for (const t of [
      bankRow({ id: "a", is_transfer: true, transfer_account_path: "assets.savings" }),
      bankRow({ id: "b", split_lines: 2, category_path: null }),
      bankRow({ id: "c", starting_balance: true }),
      bankRow({ id: "d", status: "expected" }),
      bankRow({ id: "e", status: "pending", origin: "agent" }),
    ]) {
      const view = renderRow(t);
      const menu = screen.queryByRole("button", { name: "More actions for Streamco" });
      if (menu) {
        await view.user.click(menu);
        expect(await screen.findAllByRole("menuitem")).not.toHaveLength(0);
        expect(screen.queryByRole("menuitem", { name: "Void…" })).not.toBeInTheDocument();
        await view.user.keyboard("{Escape}");
      }
      view.unmount();
    }
  });

  it("marks a voided row VOID under the payee with what it took out, and restores it", async () => {
    mockApi({
      "GET /categories": ok([]),
      "GET /accounts": ok([]),
      "POST /transactions/{tx_id}/restore": ok({}),
    });
    const { user } = renderRow(voidedRow());
    expect(screen.getByText("VOID")).toBeInTheDocument();
    expect(screen.getByText("Voided: duplicate")).toBeInTheDocument();
    expect(screen.getByText(/was/)).toHaveTextContent("12.99");
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument(); // no category to pick
    await user.click(screen.getByRole("button", { name: "More actions for Streamco" }));
    expect(screen.queryByRole("menuitem", { name: "Void…" })).not.toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Split…" })).not.toBeInTheDocument();
    await user.click(await screen.findByRole("menuitem", { name: "Restore" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/restore", {
      params: { path: { tx_id: "tx-zero" } },
    });
  });

  it("shows a voided row's note with its reason", () => {
    mockApi({ "GET /categories": ok([]), "GET /accounts": ok([]) });
    renderRow(
      voidedRow({
        void: { ...voidedRow().void!, reason: "other", duplicate_of: null, note: "test charge" },
      }),
    );
    expect(screen.getByText("Voided: test charge")).toBeInTheDocument();
  });

  it("offers Restore on a voided pending, which is a void row (#637 review)", async () => {
    mockApi({
      "GET /categories": ok([]),
      "GET /accounts": ok([]),
      "POST /transactions/{tx_id}/restore": ok({}),
    });
    const { user } = renderRow(
      bankRow({
        id: "tx-pend",
        status: "void",
        void: {
          void_id: "v-2",
          original_id: "tx-pend",
          reason: null,
          duplicate_of: null,
          note: null,
          amount: "-40.0000",
          prior_status: "pending",
          at: "2026-11-06T12:00:00Z",
          by: null,
        },
      }),
    );
    expect(screen.getByText("VOID")).toBeInTheDocument();
    await chooseRowAction(user, "Streamco", "Restore");
    expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/restore", {
      params: { path: { tx_id: "tx-pend" } },
    });
  });

  it("lists voided rows only when Show voided is on", async () => {
    mockApi({
      "GET /accounts/{account_id}": ok(accountOut({ id: "acct-1" })),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
    });
    const { user } = renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/acct-1" },
    );
    await waitFor(() => expect(pageQueries()).toHaveLength(1));
    expect(pageQueries()[0]).not.toHaveProperty("include_voided");
    const toggle = screen.getByRole("button", { name: "Show voided" });
    expect(toggle).toHaveAttribute("aria-pressed", "false");
    await user.click(toggle);
    await waitFor(() => expect(pageQueries()).toHaveLength(2));
    expect(pageQueries()[1]).toMatchObject({ include_voided: true });
    expect(toggle).toHaveAttribute("aria-pressed", "true");
  });
});

describe("AccountRegister Merge… (#1042)", () => {
  const entryRow = instanceRow({
    id: "tx-pay-1",
    description: "EXAMPLE PAYROLL",
    status: "posted",
    origin: "human",
    amount: "400.0000",
    is_transfer: false,
    transfer_account_path: null,
    schedule_id: null,
    split_lines: 2,
    split_account_path: "assets.checking",
    split_entry: "waiting",
  });
  const world = (items: TransactionOut[]) =>
    mockApi({
      "GET /accounts/{account_id}": ok(accountOut({ id: "acct-401k", path: "assets.retirement" })),
      "GET /accounts/{account_id}/balance/history": ok(balanceHistoryOut()),
      "GET /forecast": ok(flatForecast),
      "GET /accounts/{account_id}/holdings/summary": ok(holdingsSummaryOut()),
      "GET /transactions": ok({ items, total: items.length, limit: 50, offset: 0 }),
      "GET /matching/transfer-candidates": ok([]),
      "GET /matching/proposed": ok([]),
      "GET /categories": ok([]),
      "GET /accounts": ok([]),
    });
  const render = () =>
    renderWithProviders(
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>,
      { route: "/accounts/acct-401k" },
    );

  it("is offered while a split entry waits on the account, and merges through the preview", async () => {
    world([entryRow]);
    mockApi({
      "GET /merges": ok([splitEntriesOut()]),
      "POST /merges": (init) => ok(mergeOut({ dry_run: (init.body as { dry_run: boolean }).dry_run })),
    });
    const { user } = render();
    expect(await screen.findByText("waiting for its bank row")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Merge…" }));
    expect(await screen.findByRole("heading", { name: "Merge split entries on Example 401(k)" })).toBeInTheDocument();
    expect(apiMock.GET).toHaveBeenCalledWith("/merges", { params: { query: { account: "acct-401k" } } });
    for (const name of [/EXAMPLE PAYROLL/, /EXAMPLE BONUS/, /EXAMPLE PLAN CONTRIBUTION/])
      await user.click(screen.getByRole("checkbox", { name }));
    await user.click(screen.getByRole("button", { name: "Preview" }));
    await user.click(await screen.findByRole("button", { name: "Merge" }));
    expect(await screen.findByText("Merged. The bank row is now the record of 2 split entries.")).toBeInTheDocument();
    expect(apiMock.POST).toHaveBeenLastCalledWith("/merges", {
      body: expect.objectContaining({ dry_run: false, account: "acct-401k" }),
    });
  });

  it("is offered on a fed account whose waiting entries are on another page", async () => {
    world([instanceRow()]);
    mockApi({
      "GET /accounts/{account_id}": ok(
        accountOut({ id: "acct-401k", path: "assets.retirement", connection_id: "conn-1" }),
      ),
      "GET /connections": ok([]),
      "GET /merges": ok([splitEntriesOut()]),
    });
    render();
    expect(await screen.findByRole("button", { name: "Merge…" })).toBeInTheDocument();
  });

  it("is not offered when nothing on the page waits for a bank row", async () => {
    world([instanceRow()]);
    render();
    await screen.findByText("Card payment");
    expect(screen.queryByRole("button", { name: "Merge…" })).not.toBeInTheDocument();
  });
});
